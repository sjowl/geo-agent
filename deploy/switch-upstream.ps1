<#
deploy/switch-upstream.ps1
==========================
#生产化 路线图第 3 项：蓝绿零停机切流（前置 Nginx）。

用法（在 <project-root> 下）：
    .\deploy\switch-upstream.ps1 -Target blue    # 上游 -> 正式栈 api:8000
    .\deploy\switch-upstream.ps1 -Target green   # 上游 -> 候选栈 api_candidate:8000
    .\deploy\switch-upstream.ps1 -Status         # 查看当前指向

机制：
    1) 改写宿主机 docker\nginx\upstream.conf（容器可写挂载）；
    2) docker exec geo_agent_nginx nginx -t 语法检查；
    3) nginx -s reload —— 零停机：新 worker 用新上游，老 worker 排空在途请求后退出。
    前提：geo_agent_nginx 容器在跑（docker compose -f docker-compose.yml
          -f docker-compose.nginx.yml --profile nginx up -d nginx）。

红线：
    - reload 前必须 nginx -t，语法错误绝不 reload；
    - 切换后立即探活 /config/capabilities，失败自动回切上一个目标并再次 reload。

编码红线：
    - upstream.conf 必须无 BOM（nginx include 原样读字节，BOM 会变成 unknown directive），
      统一走 Write-Upstream（[System.IO.File]::WriteAllText + UTF8Encoding($false)）；
    - 本脚本自身必须带 BOM 的 UTF-8（Windows PowerShell 5.1 按 ANSI 读无 BOM 文件，
      中文注释会破坏语法）。
#>
param(
    [ValidateSet('blue', 'green')]
    [string]$Target,
    [switch]$Status
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$UpstreamFile = Join-Path $Root 'docker\nginx\upstream.conf'
$Nginx = 'geo_agent_nginx'
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Upstream([string]$ServerName) {
    $text = "# maintained by deploy/switch-upstream.ps1`r`nupstream geo_api_backend {`r`n    server ${ServerName}:8000;`r`n}`r`n"
    [System.IO.File]::WriteAllText($UpstreamFile, $text, $Utf8NoBom)
}

# PS 5.1 坑：$ErrorActionPreference=Stop 时，native 命令的 stderr 经 2>&1 会变成
# ErrorRecord 并按 Stop 抛出。nginx -t 恰好把成功信息也写 stderr，必须包一层。
function Invoke-NginxTest {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $null = (& docker exec $Nginx nginx -t) 2>&1; return $LASTEXITCODE }
    finally { $ErrorActionPreference = $prev }
}

function Invoke-NginxReload {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $null = (& docker exec $Nginx nginx -s reload) 2>&1; return $LASTEXITCODE }
    finally { $ErrorActionPreference = $prev }
}

function Get-CurrentTarget {
    $line = (Select-String -LiteralPath $UpstreamFile -Pattern 'server\s+(\S+):\d+' |
        Select-Object -First 1).Matches[0].Groups[1].Value
    return $line
}

if ($Status) {
    Write-Host ("当前上游：{0}" -f (Get-CurrentTarget))
    exit 0
}

if (-not $Target) {
    Write-Host "用法：-Target blue|green，或 -Status 查看当前指向" -ForegroundColor Yellow
    exit 1
}

$nginxRunning = (docker inspect -f '{{.State.Status}}' $Nginx 2>$null)
if ($nginxRunning -ne 'running') {
    Write-Host "geo_agent_nginx 未运行；先启动：" -ForegroundColor Red
    Write-Host "  docker compose -f docker-compose.yml -f docker-compose.nginx.yml --profile nginx up -d nginx"
    exit 1
}

$previousTarget = Get-CurrentTarget
$serverName = if ($Target -eq 'green') { 'api_candidate' } else { 'api' }

# 先探活目标，再切流（不让流量打到没起来的栈上）
Write-Host "探活目标 ${serverName}:8000 ..."
$probe = docker exec $Nginx sh -c "wget -q -O /dev/null --timeout=5 http://${serverName}:8000/config/capabilities && echo ok"
if ("$probe".Trim() -ne 'ok') {
    Write-Host "目标 ${serverName} 不可达，放弃切流（当前仍指向 ${previousTarget}）" -ForegroundColor Red
    exit 1
}

Write-Upstream $serverName

# 语法检查通过才 reload（红线）
if ((Invoke-NginxTest) -ne 0) {
    Write-Host "nginx -t 失败，回写旧上游 ${previousTarget}" -ForegroundColor Red
    Write-Upstream $previousTarget
    exit 1
}
$null = Invoke-NginxReload
Write-Host ("已切换：{0} -> {1}（reload 零停机，老 worker 排空）" -f $previousTarget, $serverName) -ForegroundColor Green

# 切换后自检，失败自动回切
Start-Sleep -Seconds 1
$check = docker exec $Nginx sh -c "wget -q -O /dev/null --timeout=5 http://127.0.0.1/config/capabilities && echo ok"
if ("$check".Trim() -ne 'ok') {
    Write-Host "切换后自检失败，自动回切 ${previousTarget}" -ForegroundColor Red
    Write-Upstream $previousTarget
    $null = Invoke-NginxTest
    $null = Invoke-NginxReload
    exit 1
}
Write-Host "自检通过（经 Nginx 的 /config/capabilities 200）" -ForegroundColor Green
