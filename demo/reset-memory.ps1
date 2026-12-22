# geo-agent 演示前重置记忆脚本
# 作用：把 <project-root>\memory.json 恢复为出厂默认值（清空彩排写入的同行人/节奏/忌口等测试记忆）
# 说明：
#   - 只重置记忆文件，不动向量库、模型缓存、容器和镜像
#   - 会先把旧文件备份为 memory.json.bak-时间戳，需要找回时改回名字即可
#   - 后端每次请求都会重新读取该文件，重置后无需重启容器
# 用法：双击「重置演示记忆.bat」；或 powershell -File reset-memory.ps1 [-NoPause]
param(
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
$ProjectDir = "<project-root>"
$MemPath = Join-Path $ProjectDir "memory.json"

if (-not (Test-Path $ProjectDir)) {
    Write-Host "找不到项目目录 $ProjectDir，请确认 geo-agent 在 D 盘。" -ForegroundColor Red
    if (-not $NoPause) { Read-Host "按回车退出" }
    exit 1
}

# 与 core/tools.py 中 DEFAULT_MEMORY 保持一致的干净默认值
$default = [ordered]@{
    physical = [ordered]@{
        can_climb = $true
        walk_level = "normal"
        motion_sickness = $false
    }
    preference = [ordered]@{
        like_poi_type = @("美食", "人文")
        dislike_poi_type = @()
        dislike_food = @()
        favor_style = @()
    }
    budget = [ordered]@{
        daily_max = $null
    }
    companion = "alone"
    history_note = ""
}
$defaultJson = $default | ConvertTo-Json -Depth 10

# 1. 备份旧记忆（如果存在；备份失败不阻断重置）
if (Test-Path $MemPath) {
    try {
        $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
        $bakPath = Join-Path $ProjectDir "memory.json.bak-$stamp"
        Copy-Item -LiteralPath $MemPath -Destination $bakPath -Force -ErrorAction Stop
        Write-Host "[OK] 旧记忆已备份：$bakPath" -ForegroundColor Green
    } catch {
        Write-Host "[WARN] 备份失败（不影响重置）：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# 2. 写入默认记忆（UTF-8 无 BOM，避免 Python json 解析 BOM 报错）
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($MemPath, $defaultJson, $utf8NoBom)
Write-Host "[OK] 记忆已重置为默认值：$MemPath" -ForegroundColor Green

# 3. 提示当前容器状态（不强制重启）
$dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
if ($dockerCmd) {
    try {
        $state = docker inspect -f "{{.State.Health.Status}}" yanji_agent_api 2>$null
        if ($state) {
            Write-Host "[i] 后端容器 yanji_agent_api 状态：$state（记忆按请求读取，无需重启）" -ForegroundColor Gray
        }
    } catch {}
}

Write-Host ""
Write-Host "现在可以打开 http://localhost:8501 开始干净演示。" -ForegroundColor Cyan
if (-not $NoPause) { Read-Host "`n按回车关闭本窗口" }
