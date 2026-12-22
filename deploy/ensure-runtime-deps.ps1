# ============================================================
# deploy/ensure-runtime-deps.ps1 —— #25 运行容器依赖自愈（应急兜底）
# ------------------------------------------------------------
# 【2026-12-18 状态变更】镜像已用 Dockerfile.depfix 把 langgraph-checkpoint-sqlite
# 烘进镜像（新 ID 024e41a296cb），容器重建/重启后 interrupt_enabled 直接为 true，
# 正常情况下本脚本已不再必需；保留它只为“换了基础镜像、或临时手工装过包”的场景兜底。
#
# 背景：旧镜像 yanji-geo-agent:latest 构建于 12-17 之前，缺少后来加进
# requirements.txt 的 langgraph-checkpoint-sqlite（以及可选的 pg/redis/jwt）。
# 容器被 compose 重建后，运行期手装过的包会丢，表现为：
#   /config/capabilities 里 interrupt_enabled 变成 false（降级内存两阶段）。
# 本脚本做幂等检查：缺什么装什么，装完重启 api 并复验能力位。
#
# 用法：
#   .\deploy\ensure-runtime-deps.ps1
#   .\deploy\ensure-runtime-deps.ps1 -Quiet      # 供 publish/rollback 内部调用
#   .\deploy\ensure-runtime-deps.ps1 -NoRestart  # 只装包不重启
# ============================================================
[CmdletBinding()]
param(
    [switch]$Quiet,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Container = 'yanji_agent_api'

function Say([string]$msg, [string]$color = 'Gray') {
    if (-not $Quiet) { Write-Host $msg -ForegroundColor $color }
}

# 读取 .env 里的键（缺失返回默认值）
function Get-EnvValue([string]$key, [string]$default = '') {
    $envFile = Join-Path $Root '.env'
    if (Test-Path $envFile) {
        $m = Select-String -LiteralPath $envFile -Pattern ("^\s*{0}\s*=\s*(.*)$" -f [regex]::Escape($key)) | Select-Object -First 1
        if ($m) { return $m.Matches[0].Groups[1].Value.Trim() }
    }
    return $default
}

function Test-Import([string]$module) {
    & docker exec $Container python -c "import $module" *> $null
    return ($LASTEXITCODE -eq 0)
}

function Install-Pkg([string]$spec) {
    Say "  安装 $spec ..." 'Yellow'
    & docker exec $Container pip install -q --disable-pip-version-check $spec 2>&1 | Out-Null
    return ($LASTEXITCODE -eq 0)
}

# 兼容 Windows PowerShell 5.1：原写法 if (-not (& docker inspect ... ; $LASTEXITCODE -eq 0))
# 依赖 pwsh 7 的语句列表表达式，在 5.1 下会解析失败，改为两步判断。
& docker inspect $Container *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "$Container 未运行，无法检查依赖" -ForegroundColor Red
    exit 1
}

Say "===== 运行容器依赖检查（$Container）=====" 'Cyan'
$changed = $false

# 1) 必装：LangGraph 检查点（对应 requirements.txt）
if (Test-Import 'langgraph.checkpoint.sqlite') {
    Say "  langgraph-checkpoint-sqlite  OK"
} else {
    if (Install-Pkg 'langgraph-checkpoint-sqlite==3.1.3') { $changed = $true; Say "  langgraph-checkpoint-sqlite  已补装" 'Green' }
    else { Say "  langgraph-checkpoint-sqlite  安装失败（检查网络/pypi 源）" 'Red' }
}

# 2) 按环境变量决定的可选依赖
$stateBackend = (Get-EnvValue 'STATE_BACKEND' 'sqlite').ToLower()
$lockBackend = (Get-EnvValue 'STATE_LOCK_BACKEND' '').ToLower()
$authEnabled = (Get-EnvValue 'AUTH_ENABLED' 'false').ToLower()

if ($stateBackend -eq 'postgres') {
    if (Test-Import 'psycopg') { Say "  psycopg                       OK" }
    elseif (Install-Pkg "'psycopg[binary]>=3.2,<4'") { $changed = $true; Say "  psycopg                       已补装" 'Green' }
}

if ($lockBackend -eq 'redis') {
    if (Test-Import 'redis') { Say "  redis                         OK" }
    elseif (Install-Pkg 'redis') { $changed = $true; Say "  redis                         已补装" 'Green' }
}

if ($authEnabled -in @('1', 'true', 'yes', 'on')) {
    if (Test-Import 'jwt') { Say "  PyJWT                         OK" }
    elseif (Install-Pkg 'PyJWT') { $changed = $true; Say "  PyJWT                         已补装" 'Green' }
}

if (-not $changed) {
    Say "  依赖齐全，无需重启" 'Green'
    exit 0
}

if ($NoRestart) {
    Say "  已补装依赖，-NoRestart 跳过重启；请手动 docker restart $Container" 'Yellow'
    exit 0
}

Say "  重启 $Container 让新包生效 ..." 'Yellow'
& docker compose -f (Join-Path $Root 'docker-compose.yml') restart api 2>&1 | Out-Null

$deadline = (Get-Date).AddSeconds(180)
while ((Get-Date) -lt $deadline) {
    $st = & docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' $Container 2>$null
    if ($st -eq 'healthy') { break }
    Start-Sleep -Seconds 3
}

$cap = & docker exec $Container sh -c "curl -s http://localhost:8000/config/capabilities" 2>$null
Say "  能力复验：$cap"
if ($stateBackend -ne 'postgres' -and $cap -match '"interrupt_enabled":true') {
    Say "===== 依赖自愈完成，中断恢复已启用 =====" 'Green'
    exit 0
} elseif ($stateBackend -eq 'postgres') {
    Say "===== 依赖自愈完成（postgres 模式，中断位以实际后端为准）=====" 'Green'
    exit 0
} else {
    Say "===== 依赖已装但 interrupt_enabled 仍为 false，请查 docker logs =====" 'Red'
    exit 1
}
