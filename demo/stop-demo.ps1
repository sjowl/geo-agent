# geo-agent 演示停止脚本：只 stop 容器，不删容器、镜像和数据
$ErrorActionPreference = "Stop"

$ProjectDir = "<project-root>"
$ComposeFile = Join-Path $ProjectDir "docker-compose.yml"

if (-not (Test-Path $ComposeFile)) {
    Write-Host "找不到 $ComposeFile，请确认 geo-agent 项目在 <project-root>。" -ForegroundColor Red
    Read-Host "按回车退出"; exit 1
}

Write-Host "[*] 停止 geo-agent 容器（保留容器、镜像、向量库和模型缓存，下次启动更快）..." -ForegroundColor Cyan
Push-Location $ProjectDir
try {
    docker compose -f $ComposeFile stop
    if ($LASTEXITCODE -ne 0) {
        Write-Host "停止过程出现报错，请把上面的信息截图。" -ForegroundColor Red
    } else {
        Write-Host "[OK] 容器已停止。" -ForegroundColor Green
    }
} finally {
    Pop-Location
}
Read-Host "按回车退出"
