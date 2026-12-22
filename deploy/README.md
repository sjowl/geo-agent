# deploy/ 使用说明（#25 交付运维脚本）

所有脚本在**宿主机 PowerShell**、工作目录 `<project-root>` 下执行；容器名固定 `yanji_agent_api` / `yanji_agent`（候选栈为 `*_candidate`）。

## 一、脚本一览

| 脚本 | 用途 | 会不会动正式环境 |
|---|---|---|
| `health.ps1` | 一键体检：容器、`/docs`、能力位、`/metrics/summary`、审核队列、发布状态 | 只读 |
| `ensure-runtime-deps.ps1` | 运行容器依赖自愈（checkpoint / psycopg / redis / PyJWT） | 可能重启 api |
| `publish.ps1` | 蓝绿式发布：候选栈 8502 验证 → 切正式 8501，失败自动回滚 | 会（只在候选通过后） |
| `rollback.ps1` | 回滚到上一版镜像，自检后写状态 | 会 |
| `cleanup-state.ps1` | 过期待审置 `expired`；可选清测试会话 | 只写状态库 |
| `cleanup_state.py` | 上面脚本的执行体（容器内 python 标准库，无第三方依赖） | 同上 |

## 二、典型用法

```powershell
# 1) 演示前体检 + 清理
.\deploy\health.ps1
.\deploy\cleanup-state.ps1 -Apply -IncludeTest

# 2) 改了代码，想发一个新版本（会真的 docker build，10.6GB 基础镜像较慢）
.\deploy\publish.ps1 -Tag 20261218-1

# 3) 只想验证候选栈、不切正式
.\deploy\publish.ps1 -SkipBuild -Tag latest -SkipSwitch

# 4) 出了问题回滚
.\deploy\rollback.ps1

# 5) compose 重建过容器（up/down/publish），补回运行期依赖
.\deploy\ensure-runtime-deps.ps1
```

## 三、发布流程细节

1. `docker build -t yanji-geo-agent:<Tag> .`（`-SkipBuild` 时跳过，但要求本地已有该 Tag）。
2. 用 `docker-compose.yml + docker-compose.candidate.yml --profile candidate` 起候选栈：
   - `yanji_agent_api_candidate`（内部 8000）、`yanji_agent_candidate`（宿主 **8502**）；
   - 状态库挂 `./state_candidate`，**不与正式 SQLite 双写**；向量库/模型缓存/data 只读复用。
3. 健康门禁：两容器 `healthy`（最多 `-HealthTimeoutSec` 秒）。
4. 候选冒烟：`/docs`、`/config/capabilities`、`/metrics` 均 200，8502 前端 `_stcore/health` = ok。
5. 通过后把 `.env` 的 `IMAGE_TAG` 改成新 Tag，`docker compose up -d --no-build api geo-agent` 重建正式栈（8501），再跑一遍同样的冒烟；失败自动把 `IMAGE_TAG` 改回旧值并重建。
6. 写 `deploy/.release-state.json`（`current` / `previous` / 时间 / 镜像 ID），停候选栈（`-KeepCandidate` 可保留观察）。

## 四、红线

- **不要 `docker compose down -v`**：会删命名卷与挂载数据（向量库、模型缓存、记忆、状态库）。
- `rollback.ps1` 只回滚到**本地已存在**的镜像，不自动 `pull` / `build`，避免回滚成未知版本。
- 候选栈的 `state_candidate` 只给候选用，不要手工把正式 `state/` 指过去。
- 发布/回滚期间 8501 会短暂不可用（15–35 秒），不要在演示进行中执行。
