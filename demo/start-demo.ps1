# geo-agent 现场演示一键启动脚本（PowerShell 5.1 / 7 均可）
# 作用：启动 Docker Desktop（如未运行）-> 启动容器 -> 等待健康 -> 打开浏览器
$ErrorActionPreference = "Stop"

$ProjectDir = "<project-root>"
$ComposeFile = Join-Path $ProjectDir "docker-compose.yml"
$Url = "http://localhost:8501"

function Write-Step($m) { Write-Host ""; Write-Host "[*] $m" -ForegroundColor Cyan }
function Write-Ok($m)   { Write-Host "[OK] $m" -ForegroundColor Green }
function Write-Warn2($m){ Write-Host "[!] $m" -ForegroundColor Yellow }

if (-not (Test-Path $ComposeFile)) {
    Write-Host "找不到 $ComposeFile，请确认 geo-agent 项目在 <project-root>。" -ForegroundColor Red
    Read-Host "按回车退出"; exit 1
}

$dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
if (-not $dockerCmd) {
    Write-Host "未找到 docker 命令，请先安装 Docker Desktop。" -ForegroundColor Red
    Read-Host "按回车退出"; exit 1
}

# 1. 检查 Docker 引擎
$daemonOk = $false
try {
    docker info *> $null
    if ($LASTEXITCODE -eq 0) { $daemonOk = $true }
} catch { $daemonOk = $false }

if (-not $daemonOk) {
    Write-Step "Docker 引擎未运行，正在启动 Docker Desktop（首次启动约 1-2 分钟，请等待）..."
    $ddCandidates = @(
        "~\AppData\Local\Programs\DockerDesktop\Docker Desktop.exe",
        "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    )
    $dd = $ddCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $dd) {
        Write-Host "找不到 Docker Desktop.exe，请手动启动 Docker Desktop 后重新运行本脚本。" -ForegroundColor Red
        Read-Host "按回车退出"; exit 1
    }
    Start-Process $dd
    for ($i = 0; $i -lt 72; $i++) {
        Start-Sleep -Seconds 5
        try {
            docker info *> $null
            if ($LASTEXITCODE -eq 0) { $daemonOk = $true; break }
        } catch {}
        Write-Host "  等待 Docker 引擎启动... ($($i * 5)s)"
    }
    if (-not $daemonOk) {
        Write-Host "Docker 引擎启动超时。请确认 Docker Desktop 窗口显示绿色 running 后再重试。" -ForegroundColor Red
        Read-Host "按回车退出"; exit 1
    }
}
Write-Ok "Docker 引擎已就绪"

# 2. 启动容器
Write-Step "启动 geo-agent 容器（docker compose up -d）..."
Push-Location $ProjectDir
try {
    docker compose -f $ComposeFile up -d
    if ($LASTEXITCODE -ne 0) {
        Write-Host "容器启动失败，请把上面的红色报错截图。" -ForegroundColor Red
        Pop-Location
        Read-Host "按回车退出"; exit 1
    }
} finally {
    Pop-Location
}

# 3. 等待前端健康检查
Write-Step "等待 Web 服务就绪（最多约 3 分钟）..."
$ready = $false
for ($i = 0; $i -lt 36; $i++) {
    Start-Sleep -Seconds 5
    try {
        $r = Invoke-WebRequest -Uri "$Url/_stcore/health" -UseBasicParsing -TimeoutSec 5
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch {}
    Write-Host "  等待 Web 服务... ($($i * 5)s)"
}
if ($ready) {
    Write-Ok "Web 服务已就绪：$Url"
} else {
    Write-Warn2 "Web 服务暂未通过健康检查，容器可能还在初始化，可稍等 1 分钟后手动访问 $Url"
    Write-Warn2 "排查命令：docker compose -f <project-root>\docker-compose.yml logs --tail 50"
}

# 4. 查看后端容器状态
Start-Sleep -Seconds 5
try {
    $apiState = docker inspect -f "{{.State.Health.Status}}" yanji_agent_api 2>$null
    if ($apiState) { Write-Host "后端 API 容器健康状态：$apiState" -ForegroundColor Gray }
} catch {}

# 5. 打开浏览器
Start-Process $Url
Write-Host ""
Write-Host "==================================================" -ForegroundColor Green
Write-Host " 演示地址：$Url" -ForegroundColor Green
Write-Host " 停止演示：双击 停止演示.bat（容器保留，下次启动更快）" -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor Green
Read-Host "`n按回车关闭本窗口（容器会在后台继续运行）"
