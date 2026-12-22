# ============================================================
# deploy/rollback.ps1 —— #25 一键回滚（回到上一次发布前的镜像）
# ------------------------------------------------------------
# 读取 deploy/.release-state.json 里的 previous，把 .env 的 IMAGE_TAG 指回去，
# 重建正式栈并做健康门禁。回滚后 state 里的 current/previous 互换，可反复执行。
#
# 用法：
#   .\deploy\rollback.ps1                 # 回滚到上一次镜像
#   .\deploy\rollback.ps1 -Tag 20261217-2200   # 指定任意本地已存在的 Tag
# ============================================================
[CmdletBinding()]
param(
    [string]$Tag = '',
    [int]$HealthTimeoutSec = 240
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$LogDir = Join-Path $Root 'deploy\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir ("rollback-{0}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))

function Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $msg
    Write-Host $line
    Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8
}

function Get-EnvImageTag {
    $envFile = Join-Path $Root '.env'
    if (Test-Path $envFile) {
        $m = Select-String -LiteralPath $envFile -Pattern '^\s*IMAGE_TAG\s*=\s*(.+)$' | Select-Object -First 1
        if ($m) { return $m.Matches[0].Groups[1].Value.Trim() }
    }
    return 'latest'
}

function Set-EnvImageTag([string]$value) {
    $envFile = Join-Path $Root '.env'
    $content = @()
    if (Test-Path $envFile) { $content = Get-Content -LiteralPath $envFile -Encoding UTF8 }
    $found = $false
    $out = foreach ($line in $content) {
        if ($line -match '^\s*IMAGE_TAG\s*=') { $found = $true; "IMAGE_TAG=$value" } else { $line }
    }
    if (-not $found) { $out = @($out) + "IMAGE_TAG=$value" }
    [System.IO.File]::WriteAllLines($envFile, $out, (New-Object System.Text.UTF8Encoding($false)))
}

function Wait-Healthy([string]$container, [int]$timeoutSec) {
    $deadline = (Get-Date).AddSeconds($timeoutSec)
    while ((Get-Date) -lt $deadline) {
        $status = (& docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' $container 2>$null)
        if ($status -eq 'healthy' -or $status -eq 'running') { return $true }
        if ($status -eq 'unhealthy' -or $status -eq 'exited' -or $status -eq 'dead') { return $false }
        Start-Sleep -Seconds 3
    }
    return $false
}

$stateFile = Join-Path $Root 'deploy\.release-state.json'
$current = Get-EnvImageTag
$target = $Tag

if (-not $target) {
    if (-not (Test-Path $stateFile)) {
        Log "找不到 $stateFile，且未用 -Tag 指定回滚目标，终止"
        exit 1
    }
    $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $target = $state.previous
    if (-not $target -or $target -eq '') {
        Log "state 中没有 previous 记录，终止；可用 -Tag 显式指定"
        exit 1
    }
}

Log "===== 回滚开始：$current -> $target ====="

& docker image inspect "yanji-geo-agent:$target" *> $null
if ($LASTEXITCODE -ne 0) {
    Log "本地不存在镜像 yanji-geo-agent:$target，终止（不自动拉取/构建，避免回滚成未知版本）"
    exit 1
}

Set-EnvImageTag $target
$env:IMAGE_TAG = $target
& docker compose -f (Join-Path $Root 'docker-compose.yml') up -d --no-build api geo-agent 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
# 重建容器会丢弃运行期手装的包，回滚后同样做依赖自愈（不做则 interrupt_enabled 会降级）
& (Join-Path $PSScriptRoot 'ensure-runtime-deps.ps1') -Quiet

$okApi = Wait-Healthy 'yanji_agent_api' $HealthTimeoutSec
$okUi = Wait-Healthy 'yanji_agent' $HealthTimeoutSec
$code = ''
if ($okApi) {
    $code = & docker exec yanji_agent_api sh -c "curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/docs"
}
$uiHealth = ''
try { $uiHealth = (Invoke-WebRequest -Uri 'http://localhost:8501/_stcore/health' -UseBasicParsing -TimeoutSec 10).Content.Trim() } catch { $uiHealth = 'unreachable' }

$ok = $okApi -and $okUi -and ($code -eq '200') -and ($uiHealth -match 'ok')
Log ("回滚自检：api={0} docs={1} ui={2} -> {3}" -f $okApi, $code, $uiHealth, $(if ($ok) { 'PASS' } else { 'FAIL' }))

$state = [ordered]@{
    current      = $target
    previous     = $current
    published_at = (Get-Date).ToString('o')
    image        = "yanji-geo-agent:$target"
    image_id     = (& docker images --format '{{.ID}}' "yanji-geo-agent:$target" | Select-Object -First 1)
    host         = 'http://localhost:8501'
    log          = $LogFile
}
$state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $stateFile -Encoding UTF8

if ($ok) {
    Log "===== 回滚成功：当前 $target ====="
    exit 0
} else {
    Log "===== 回滚后自检未通过，请查看日志：$LogFile ====="
    exit 1
}
