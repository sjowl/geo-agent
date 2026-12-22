# ============================================================
# deploy/cleanup-state.ps1 —— #25 状态库清理（演示前必跑）
# ------------------------------------------------------------
# 把过期的 pending_reviews 标记为 expired，并可删除测试会话，
# 避免 /reviews/pending 里堆着几十条早已过期的待审记录。
#
# 用法：
#   .\deploy\cleanup-state.ps1                 # 预演（只报数）
#   .\deploy\cleanup-state.ps1 -Apply          # 执行：过期记录置 expired
#   .\deploy\cleanup-state.ps1 -Apply -IncludeTest   # 再清掉测试前缀会话
# ============================================================
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$IncludeTest
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

docker cp (Join-Path $PSScriptRoot 'cleanup_state.py') yanji_agent_api:/tmp/cleanup_state.py | Out-Null

$argsList = @()
if ($Apply) { $argsList += '--apply' }
if ($IncludeTest) { $argsList += '--include-test' }

$cmd = 'python /tmp/cleanup_state.py ' + ($argsList -join ' ')
Write-Host "执行：docker exec yanji_agent_api $cmd" -ForegroundColor Cyan
& docker exec yanji_agent_api sh -c $cmd
