# ============================================================
# deploy/health.ps1 —— #25 一键体检（容器 / 主链路 / 指标 / 审核队列）
# ------------------------------------------------------------
# 只读脚本：不改配置、不重启容器，适合演示前检查与现场排障。
#   .\deploy\health.ps1
#   .\deploy\health.ps1 -Detailed    # 额外打印最近请求耗时 Top 与业务计数明细
# ============================================================
[CmdletBinding()]
param([switch]$Detailed)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "===== geo-agent 体检 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') =====" -ForegroundColor Cyan

Write-Host "`n[1] 容器状态" -ForegroundColor Yellow
$containers = @('yanji_agent_api', 'yanji_agent', 'geo-agent-postgres', 'geo-agent-redis')
foreach ($c in $containers) {
    $info = & docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' $c 2>$null
    if (-not $info) { Write-Host ("  {0,-22} 未运行" -f $c) -ForegroundColor DarkGray; continue }
    $color = if ($info -eq 'healthy') { 'Green' } elseif ($info -eq 'starting') { 'Yellow' } else { 'Red' }
    Write-Host ("  {0,-22} {1}" -f $c, $info) -ForegroundColor $color
}

Write-Host "`n[2] 主链路" -ForegroundColor Yellow
$apiOk = & docker exec yanji_agent_api sh -c "curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/docs" 2>$null
Write-Host ("  API  /docs              {0}" -f $(if ($apiOk -eq '200') { '200 OK' } else { "$apiOk FAIL" })) -ForegroundColor $(if ($apiOk -eq '200') { 'Green' } else { 'Red' })

$cap = & docker exec yanji_agent_api sh -c "curl -s http://localhost:8000/config/capabilities" 2>$null
Write-Host ("  能力探测              {0}" -f $cap)

try {
    $ui = (Invoke-WebRequest -Uri 'http://localhost:8501/_stcore/health' -UseBasicParsing -TimeoutSec 10).Content.Trim()
    Write-Host ("  前端 8501             {0}" -f $ui) -ForegroundColor 'Green'
} catch {
    Write-Host "  前端 8501             不可达" -ForegroundColor 'Red'
}

Write-Host "`n[3] 指标（进程级，重启清零）" -ForegroundColor Yellow
$summaryRaw = & docker exec yanji_agent_api sh -c "curl -s http://localhost:8000/metrics/summary" 2>$null
if ($summaryRaw) {
    try {
        $s = $summaryRaw | ConvertFrom-Json
        Write-Host ("  运行时长              {0} 秒" -f $s.uptime_seconds)
        if ($s.app_counters) {
            $s.app_counters.PSObject.Properties | ForEach-Object { Write-Host ("  {0,-34} {1}" -f $_.Name, $_.Value) }
        } else {
            Write-Host "  （暂无业务计数，先发一条对话再看）" -ForegroundColor DarkGray
        }
        if ($Detailed -and $s.recent) {
            Write-Host "  最近请求：" -ForegroundColor DarkGray
            $s.recent | ForEach-Object { Write-Host ("    {0,-34} {1} {2}s" -f $_.route, $_.status, $_.seconds) -ForegroundColor DarkGray }
        }
    } catch {
        Write-Host "  指标解析失败：$($_.Exception.Message)" -ForegroundColor Red
    }
} else {
    Write-Host "  /metrics/summary 不可达" -ForegroundColor Red
}

Write-Host "`n[4] 人工审核队列" -ForegroundColor Yellow
$pending = & docker exec yanji_agent_api sh -c "curl -s 'http://localhost:8000/reviews/pending'" 2>$null
if ($pending) {
    try {
        $p = $pending | ConvertFrom-Json
        Write-Host ("  待审数量              {0}" -f $p.count)
        if ($p.count -gt 0) {
            $p.pending | Select-Object -First 5 | ForEach-Object { Write-Host ("    {0}  {1} -> {2}" -f $_.review_id, $_.origin, $_.destination) -ForegroundColor DarkGray }
        }
    } catch {
        Write-Host "  待审队列解析失败" -ForegroundColor Red
    }
}

Write-Host "`n[5] 发布状态" -ForegroundColor Yellow
$stateFile = Join-Path $Root 'deploy\.release-state.json'
if (Test-Path $stateFile) {
    $st = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host ("  当前 Tag              {0}" -f $st.current)
    Write-Host ("  可回滚到              {0}" -f $st.previous)
    Write-Host ("  最近发布时间          {0}" -f $st.published_at)
} else {
    Write-Host "  尚无发布记录（deploy\.release-state.json 不存在）" -ForegroundColor DarkGray
}

Write-Host "`n体检完成。详细指标：docker exec yanji_agent_api curl -s http://localhost:8000/metrics" -ForegroundColor Cyan
