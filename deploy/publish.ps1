# ============================================================
# deploy/publish.ps1 —— #25 蓝绿式发布（候选栈验证通过后再切正式）
# ------------------------------------------------------------
# 流程（任何一步失败都不会动正式环境，除非已进入切换阶段且有自动回滚）：
#   1. 构建新镜像 yanji-geo-agent:<Tag>
#   2. 起「绿环境」候选栈（前端 8502，独立 state_candidate，不碰正式容器）
#   3. 候选栈健康门禁 + 冒烟（/docs、/config/capabilities、/metrics）
#   4. 通过后把 .env 的 IMAGE_TAG 指向新镜像，重建正式栈（8501）
#   5. 正式栈健康门禁 + 冒烟；失败自动回滚到旧 Tag 并重建
#   6. 结果写 deploy/.release-state.json，日志写 deploy/logs/
#
# 说明（口径诚实）：
#   - 这是「预发布验证 + 快速切换」，正式栈重建期间（约 15~30 秒）8501 会短暂不可用；
#     若要真·零停机，需要在前端前加反向代理（Nginx）做上游切换，本项目未内置。
#   - 候选栈与正式栈共用 chroma_db_final / model_cache / data（只读用途），
#     但状态库隔离到 state_candidate，避免 SQLite 双写。
#
# 常用：
#   .\deploy\publish.ps1                          # 构建+验证+切换（Tag 自动取时间戳）
#   .\deploy\publish.ps1 -SkipBuild -Tag latest   # 复用已有镜像，演练切换流程
#   .\deploy\publish.ps1 -SkipSwitch              # 只验证候选栈，不切正式
# ============================================================
[CmdletBinding()]
param(
    [string]$Tag = (Get-Date -Format 'yyyyMMdd-HHmm'),
    [switch]$SkipBuild,
    [switch]$SkipSwitch,
    [switch]$KeepCandidate,
    [int]$HealthTimeoutSec = 240
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$LogDir = Join-Path $Root 'deploy\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir ("publish-{0}.log" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))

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
        if ($status -eq 'unhealthy' -or $status -eq 'exited' -or $status -eq 'dead') {
            Log "  $container 状态异常：$status"
            return $false
        }
        Start-Sleep -Seconds 3
    }
    Log "  $container 等待健康超时（${timeoutSec}s）"
    return $false
}

function Test-CandidateSmoke {
    $ok = $true
    foreach ($item in @(
            @{ name = 'docs'; path = '/docs'; expect = '200' },
            @{ name = 'capabilities'; path = '/config/capabilities'; expect = '200' },
            @{ name = 'metrics'; path = '/metrics'; expect = '200' }
        )) {
        $code = & docker exec yanji_agent_api_candidate sh -c "curl -s -o /dev/null -w '%{http_code}' http://localhost:8000$($item.path)"
        $pass = ($code -eq $item.expect)
        if (-not $pass) { $ok = $false }
        Log ("  候选 API {0,-13} -> {1} {2}" -f $item.name, $code, $(if ($pass) { 'PASS' } else { 'FAIL' }))
    }
    try {
        $ui = (Invoke-WebRequest -Uri 'http://localhost:8502/_stcore/health' -UseBasicParsing -TimeoutSec 10).Content
        $pass = ($ui -match 'ok')
        if (-not $pass) { $ok = $false }
        Log ("  候选 UI  8502 health -> {0} {1}" -f $ui.Trim(), $(if ($pass) { 'PASS' } else { 'FAIL' }))
    } catch {
        $ok = $false
        Log "  候选 UI  8502 health -> 不可达 FAIL（$($_.Exception.Message)）"
    }
    return $ok
}

function Test-LiveSmoke {
    $ok = $true
    foreach ($item in @(
            @{ name = 'docs'; path = '/docs' },
            @{ name = 'capabilities'; path = '/config/capabilities' },
            @{ name = 'metrics'; path = '/metrics' }
        )) {
        $code = & docker exec yanji_agent_api sh -c "curl -s -o /dev/null -w '%{http_code}' http://localhost:8000$($item.path)"
        $pass = ($code -eq '200')
        if (-not $pass) { $ok = $false }
        Log ("  正式 API {0,-13} -> {1} {2}" -f $item.name, $code, $(if ($pass) { 'PASS' } else { 'FAIL' }))
    }
    try {
        $ui = (Invoke-WebRequest -Uri 'http://localhost:8501/_stcore/health' -UseBasicParsing -TimeoutSec 10).Content
        $pass = ($ui -match 'ok')
        if (-not $pass) { $ok = $false }
        Log ("  正式 UI  8501 health -> {0} {1}" -f $ui.Trim(), $(if ($pass) { 'PASS' } else { 'FAIL' }))
    } catch {
        $ok = $false
        Log "  正式 UI  8501 health -> 不可达 FAIL（$($_.Exception.Message)）"
    }
    return $ok
}

Log "===== 蓝绿式发布开始 ====="
Log "目标镜像：yanji-geo-agent:$Tag"

$previousTag = Get-EnvImageTag
Log "当前正式镜像 Tag：$previousTag"

if (-not $SkipBuild) {
    Log "步骤 1/6 构建镜像（日志见 $LogFile）"
    & docker build -t "yanji-geo-agent:$Tag" . 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
    if ($LASTEXITCODE -ne 0) { Log "构建失败，正式环境未改动"; exit 1 }
    Log "  构建完成"
} else {
    Log "步骤 1/6 跳过构建（-SkipBuild），要求本地已存在 yanji-geo-agent:$Tag"
    & docker image inspect "yanji-geo-agent:$Tag" *> $null
    if ($LASTEXITCODE -ne 0) { Log "本地无该镜像，终止"; exit 1 }
}

Log "步骤 2/6 启动候选栈（8502，独立 state_candidate）"
New-Item -ItemType Directory -Force -Path (Join-Path $Root 'state_candidate') | Out-Null
$env:IMAGE_TAG = $Tag
& docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate up -d --no-build api_candidate geo-agent_candidate 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
if ($LASTEXITCODE -ne 0) { Log "候选栈启动失败，正式环境未改动"; exit 1 }

Log "步骤 3/6 候选栈健康门禁"
$okApi = Wait-Healthy 'yanji_agent_api_candidate' $HealthTimeoutSec
$okUi = Wait-Healthy 'yanji_agent_candidate' $HealthTimeoutSec
if (-not ($okApi -and $okUi)) {
    Log "候选栈不健康，输出日志尾部供排查："
    & docker logs --tail 40 yanji_agent_api_candidate 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
    & docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate down 2>&1 | Out-Null
    Log "已清理候选栈；正式环境未改动"
    exit 1
}
Log "  候选栈容器健康"

Log "步骤 4/6 候选栈冒烟"
$smokeOk = Test-CandidateSmoke
if (-not $smokeOk) {
    & docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate down 2>&1 | Out-Null
    Log "候选冒烟失败，已清理候选栈；正式环境未改动"
    exit 1
}

if ($SkipSwitch) {
    Log "-SkipSwitch：仅验证候选栈，不切换正式环境"
    if (-not $KeepCandidate) {
        & docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate down 2>&1 | Out-Null
        Log "候选栈已停止"
    }
    Log "===== 候选验证通过（未切换）====="
    exit 0
}

Log "步骤 5/6 切换正式栈到 yanji-geo-agent:$Tag"
Set-EnvImageTag $Tag
$env:IMAGE_TAG = $Tag
& docker compose -f (Join-Path $Root 'docker-compose.yml') up -d --no-build api geo-agent 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
# 重建容器会丢弃运行期手装的包（langgraph-checkpoint-sqlite 等），先做依赖自愈
& (Join-Path $PSScriptRoot 'ensure-runtime-deps.ps1') -Quiet
$okApi = Wait-Healthy 'yanji_agent_api' $HealthTimeoutSec
$okUi = Wait-Healthy 'yanji_agent' $HealthTimeoutSec

$liveOk = $false
if ($okApi -and $okUi) { $liveOk = Test-LiveSmoke }

if (-not $liveOk) {
    Log "正式栈切换后自检失败，自动回滚到 $previousTag"
    Set-EnvImageTag $previousTag
    $env:IMAGE_TAG = $previousTag
    & docker compose -f (Join-Path $Root 'docker-compose.yml') up -d --no-build api geo-agent 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
    $rb = (Wait-Healthy 'yanji_agent_api' $HealthTimeoutSec) -and (Wait-Healthy 'yanji_agent' $HealthTimeoutSec)
    Log ("  回滚结果：{0}" -f $(if ($rb) { '已恢复到旧镜像并健康' } else { '回滚后仍不健康，需要人工介入' }))
    if (-not $KeepCandidate) {
        & docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate down 2>&1 | Out-Null
    }
    exit 1
}

Log "步骤 6/6 记录发布状态"
$state = [ordered]@{
    current     = $Tag
    previous    = $previousTag
    published_at = (Get-Date).ToString('o')
    image       = "yanji-geo-agent:$Tag"
    image_id    = (& docker images --format '{{.ID}}' "yanji-geo-agent:$Tag" | Select-Object -First 1)
    host        = 'http://localhost:8501'
    log         = $LogFile
}
$state | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $Root 'deploy\.release-state.json') -Encoding UTF8

# #生产化（路线图第 9 项）：版本化 manifest——每次发布留一份可追溯产物清单。
# deploy/releases/<tag>.manifest.json：tag/镜像ID/代码SHA/能力开关/发布时间/回滚目标。
try {
    $relDir = Join-Path $Root 'deploy\releases'
    if (-not (Test-Path $relDir)) { New-Item -ItemType Directory -Path $relDir | Out-Null }
    $gitSha = ''
    try { $gitSha = (& git -C $Root rev-parse HEAD).Trim() } catch { $gitSha = '' }
    $caps = ''
    try { $caps = (& docker exec yanji_agent_api curl -s --max-time 5 http://localhost:8000/config/capabilities) } catch { $caps = '' }
    $manifest = [ordered]@{
        tag          = $Tag
        image        = "yanji-geo-agent:$Tag"
        image_id     = $state.image_id
        git_sha      = $gitSha
        published_at = $state.published_at
        previous_tag = $previousTag
        capabilities = $caps
    }
    ($manifest | ConvertTo-Json -Depth 4) |
        Set-Content -LiteralPath (Join-Path $relDir "$Tag.manifest.json") -Encoding UTF8
    Log "manifest 已写入 deploy\releases\$Tag.manifest.json"
} catch {
    Log ("⚠️ manifest 写入失败（不影响发布结果）：{0}" -f $_.Exception.Message)
}

if (-not $KeepCandidate) {
    & docker compose -f (Join-Path $Root 'docker-compose.yml') -f (Join-Path $Root 'docker-compose.candidate.yml') --profile candidate down 2>&1 | Out-Null
    Log "候选栈已停止（如需保留观察加 -KeepCandidate）"
}

Log "===== 发布成功：$Tag（原 $previousTag 可随时 rollback）====="
exit 0
