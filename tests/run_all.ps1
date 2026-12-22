<#
tests/run_all.ps1
=================
一条命令跑完 geo-agent 的全部自动化回归。

用法（在 <project-root> 下）：
    powershell -ExecutionPolicy Bypass -File .\tests\run_all.ps1

两个阶段：
    1) 单元测试：宿主机 .venv 的 python 跑 tests\test_*_unit.py
       —— 纯 Python，不需要 Docker、不连数据库、不调大模型
    2) 在线集成：把 tests 拷进 api 容器，在容器内跑 tests\test_api_live.py
       —— 依赖 yanji_agent_api 处于 healthy；API 不可达时用例自动 skip

退出码：0 = 全部通过；1 = 有失败（可直接用于 CI / 发布前卡点）
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$failed = @()

# ---------- 阶段 1：单元测试（宿主机） ----------
Write-Host "`n=== [1/2] 单元测试（宿主机 .venv） ===" -ForegroundColor Cyan
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $py)) {
    Write-Host "找不到 $py；改用系统 python" -ForegroundColor Yellow
    $py = 'python'
}
& $py -m unittest discover -s tests -p 'test_*_unit.py' -t . -v
if ($LASTEXITCODE -ne 0) { $failed += 'unit' }

# ---------- 阶段 2：在线集成（容器内） ----------
Write-Host "`n=== [2/2] 在线集成冒烟（容器 yanji_agent_api 内） ===" -ForegroundColor Cyan
$apiRunning = (docker inspect -f '{{.State.Status}}' yanji_agent_api 2>$null)
if ($apiRunning -ne 'running') {
    Write-Host "yanji_agent_api 未运行，跳过在线冒烟（先 docker compose up -d）" -ForegroundColor Yellow
} else {
    # 容器里已有 /app/tests（镜像 COPY . . 带入）；只补拷单个文件，避免目录嵌套
    docker exec yanji_agent_api mkdir -p /app/tests | Out-Null
    docker cp "$root\tests\test_api_live.py" yanji_agent_api:/app/tests/test_api_live.py | Out-Null
    docker cp "$root\tests\__init__.py" yanji_agent_api:/app/tests/__init__.py | Out-Null
    docker exec -w /app yanji_agent_api python -m unittest tests.test_api_live -v
    if ($LASTEXITCODE -ne 0) { $failed += 'live' }
}

# ---------- 汇总 ----------
Write-Host "`n=== 结果 ===" -ForegroundColor Cyan
if ($failed.Count -eq 0) {
    Write-Host "PASS：全部用例通过" -ForegroundColor Green
    exit 0
} else {
    Write-Host ("FAIL：失败阶段 = " + ($failed -join ', ')) -ForegroundColor Red
    exit 1
}
