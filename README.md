# 延吉文旅智能导游 Agent（geo-agent）

> 面向 Agent 开发与应用岗位的工程化项目：以 LangGraph 编排导游 Agent，FastAPI + SSE 提供流式后端，Streamlit 提供演示前端，Chroma 做本地向量检索，`memory.json` 做结构化记忆持久化，并配套评测脚本、演示脚本与 Docker Compose 部署。
>
> 本 README 为项目对外说明，2026-12-17 经 #19 口径统一收口：评测数字以 `eval/` 下 2026-12-17 最新 JSON（`eval_review_metrics.json` MD5 `33F2C8529DCE86EB2ABF2C66C32D8379`、`eval_coref_compare.json` MD5 `8006F3DF5C826C250865661BCF9FB700`、`eval_retrieval_compare.json` MD5 `B1B134EE3E90D456762BEA0AB2EE0BFE`）为准；①并发幂等、②全量回归、③路由误判修复均已真实落盘，详细证据见 `eval/评测报告.md` 与 `eval/regression_20261217-124544.md`。
>
> **2026-12-18 交付更新**：#23 冒烟全部补齐（SQLite 回归 / PG+Redis 实链路 / 鉴权 10 用例）、#11 中断恢复完成「重启后确认与取消」双分支验证、#25 新增 `/metrics` 可观测与 `deploy/` 发布回滚脚本。总验收结论与全部证据索引见 `docs/验收报告_20261218.md`，机器可读汇总见 `eval/verification_20261218.json`。

---

## 1. 项目简介

延吉文旅智能导游 Agent 是一个面向延吉本地文旅场景的问答与行程规划 Agent，核心能力包括：

- **RAG 文旅知识问答**：本地知识库（`data/` 下文旅文本与 POI CSV）经 BGE 向量模型编码后写入 Chroma，检索增强生成，降低幻觉。
- **Agent 状态机编排**：基于 LangGraph `StateGraph` 组织路由、检索、约束解析、工具调用、人工审核、回答生成、记忆抽取/过滤等节点与条件边。
- **工具调用**：高德 POI 地理编码/路线规划、和风天气、本地 POI 检索等，按问题自动决定是否调用。
- **两阶段人工审核**：长途自驾等高危/长耗时路线先返回审核卡片（`review_required` + `review_id`），用户确认或取消后第二阶段恢复执行；默认走 LangGraph `interrupt()` + SQLite 真中断（重启可恢复，2026-12-17 实测 `test_interrupt.py` run 9/9、重启恢复 4/4），内存 TTL 两阶段为降级兜底（见 5.3）。
- **多轮记忆闭环**：结构化用户画像（同行人、身体条件、饮食忌口、预算、偏好）写入 `memory.json`，每请求加载注入，支持一键重置。
- **多轮指代消解**：前端透传历史，后端改写查询（如「服务大楼的冷面在哪里？」→「那他的人均多少钱？」）。
- **评测体系**：`eval/` 下提供检索对比（65 条）、指代消解对比（16 条）、人工审核专项（24 条）脚本、数据集与 JSON 报告；`eval_rag.py` 预留可选 RAGAS ContextRecall 评判开关，但本次未跑出真实 RAGAS 结果（`eval/` 目录无 RAGAS 结果 JSON/日志），不计入已验证指标（见 5.2）。
- **容器化部署**：Docker Compose 编排 `api`（FastAPI）与 `geo-agent`（Streamlit）两个服务，模型缓存、向量库、记忆文件、源码均通过 volume/bind-mount 挂载，重建容器不丢数据。

### 技术栈（以容器实测版本为准，2026-12-17）

| 层 | 组件 | 实测版本 |
|---|---|---|
| Agent 编排 | langgraph / langgraph-core | 1.2.20 / 4.3.1（langgraph-checkpoint-sqlite 3.1.3 已装并接入 SqliteSaver，2026-12-17 重启恢复 4/4 验证） |
| LLM 框架 | langchain / langchain-core / langchain-openai / langchain-community / langchain-huggingface / langchain-classic | 1.4.9 / 1.7.6 / 1.7.4 / 0.4.2 / 1.2.3 / 1.0.8 |
| 向量检索 | chromadb / langchain-chroma / sentence-transformers | 1.5.9 / 1.1.0 / 2.7.0 |
| 后端 | fastapi / uvicorn / sse-starlette / python-multipart | 0.162.0 / 0.54.0 / 3.5.1 / 0.0.32 |
| 前端 | streamlit | 1.65.0 |
| 数据处理 | pandas / numpy | 2.3.3 / 2.2.6 |
| 运行时 | Python（容器内） | 3.10.22（基底 python:3.10-slim） |
| 部署 | Docker Desktop / Docker Compose | Docker 29.9.3、buildx 0.38.1（本机实测） |

> 外部服务：DeepSeek（LLM，`DEEPSEEK_API_KEY`）、高德地图（`AMAP_KEY`）、和风天气（`QWEATHER_KEY` / `QWEATHER_HOST`）。密钥只放 `.env`，不入库、不写进文档。

### Agent 工程能力对照

| 工程能力 | 本项目落点 |
|---|---|
| RAG | `core/rag.py`、`core/retriever.py`、`core/rag_txt.py`、`data/` 知识库、Chroma 持久化目录 |
| 状态机 | `core/agent.py`（`StateGraph` 节点/条件边）、`core/routing.py`、`core/rewrite.py` |
| 人工审核/中断恢复 | **默认优先**：`fastapi_server.py` interrupt 分支 + `core/agent.py` `interrupt()`/`SqliteSaver`（`checkpoints.db`）+ `core/store.py` 原子 claim，重启可 resume（2026-12-17 实测 run 9/9、重启恢复 4/4）；**降级兜底**：内存 `_PENDING_REVIEWS` + `review_id` 两阶段（TTL 600s，见 5.3） |
| 记忆与持久化 | `memory.json` 文件记忆（已实现）；LangGraph SQLite checkpoint（已启用并经重启恢复验证）；业务状态库 `core/store.py`（`geo_agent.db`，2026-12-17 回归 write 8/8、verify 9/9、memory 8/8、vision 4/4） |
| 可观测 | `GET /metrics`（Prometheus 文本）+ `GET /metrics/summary`（JSON 快照）、SSE 事件流（`review_required`/`heartbeat`/`[DONE]`）、容器健康检查、`docker logs`、`deploy/health.ps1` 一键体检 |
| 评测 | `eval/` 下检索/指代/审核/性能/指标冒烟脚本与 JSON 报告，汇总见 `eval/verification_20261218.json` |
| 容器化与发布 | `Dockerfile`、`docker-compose.yml`（镜像 Tag 支持 `IMAGE_TAG` 变量）、候选栈 `docker-compose.candidate.yml`、`deploy/publish.ps1` 蓝绿式发布、`deploy/rollback.ps1` 一键回滚，以及 #12 精简候选 `Dockerfile.optimized` / `.dockerignore.optimized` / `requirements.slim.txt` |

---

## 2. 目录结构

```
<project-root>\
├── docker-compose.yml          # 两服务编排：api(FastAPI:8000 内部) + geo-agent(Streamlit:8501)
├── docker-compose.candidate.yml # 【#25 新增】蓝绿「绿环境」候选栈（前端 8502、独立 state_candidate）
├── docker-compose.prod.yml     # 【生产化新增】多 worker override（gunicorn+uvloop -w 4、PROD_MODE、JSON 日志、trace 落盘、语义缓存）
├── Dockerfile                  # 原始多阶段镜像构建文件（未改动，红线文件）
├── .dockerignore                # 原始构建上下文忽略清单（未改动，红线文件）
├── requirements.txt            # 原始依赖锁定（未改动，红线文件）
├── Dockerfile.optimized        # 【#12 新增】CPU torch 精简候选 Dockerfile
├── .dockerignore.optimized     # 【#12 新增】精简候选忽略清单（不覆盖原文件）
├── requirements.slim.txt       # 【#12 新增】精简候选依赖清单（逐行注释）
├── 镜像精简报告.md              # 【#12 新增】10.6GB 构成实测、优化措施、构建记录与回滚
├── README.md                   # 本文件（#15 初稿）
├── .env.example                # 环境变量占位模板（8 个键：4 个业务 Key + STATE_DB + 3 个视觉键，不含真实密钥）
├── .env                        # 真实密钥（本地文件，不入库；勿提交、勿写进文档）
├── memory.json                 # 全局结构化记忆文件（api 服务挂载，每请求重读）
├── fastapi_server.py           # FastAPI 后端入口（SSE /chat、审核两阶段、健康检查）
├── web_ui.py                   # Streamlit 前端入口（8501）
├── api_server.py               # 历史后端入口（保留参考，当前 compose 使用 fastapi_server.py）
├── core/                       # Agent 核心代码（bind-mount 进容器，改后 restart 生效）
│   ├── agent.py                # LangGraph 图定义、节点与条件边、工具调用
│   ├── rag.py                  # RAG 链、检索器（base/final）、提示词与输出解析
│   ├── retriever.py            # Chroma + HuggingFaceEmbeddings 检索器封装
│   ├── rag_txt.py              # 文本知识库检索链路（备用）
│   ├── rewrite.py              # 查询改写（多轮指代消解，懒加载 ChatOpenAI）
│   ├── routing.py              # 规则路由（weather/chat/rag/tool_route 等）
│   ├── tools.py                # POI/路线/天气/记忆读写等工具函数
│   ├── store.py                # #10 状态持久化（标准库 sqlite3：会话/消息/待审/审计/记忆快照，geo_agent.db）
│   ├── vision.py              # #14 可选视觉后端（OpenAI 兼容多模态；未配置 VISION_MODEL 时关闭）
│   ├── metrics.py             # 【#25 新增】简易指标（零依赖进程内聚合，Prometheus 文本导出，GET /metrics）
│   ├── semcache.py            # 【生产化新增】高频问句语义缓存（Redis 向量近邻 0.95，降级进程内/精确匹配）+ 检索级 TTL 缓存
│   ├── safety.py              # 【生产化新增】内容安全双层审查（输入硬闸门 + 输出清洗）与边境城市表述白名单
│   ├── web_components/          # #14 前端自定义组件（voice_input 语音输入组件，以实际文件为准）
│   ├── chroma_db_final/        # 历史向量库副本（实测约 60.2MB，运行时使用根目录挂载的副本）
│   └── chroma_db/              # 历史向量库副本（约 0.4MB）
├── eval/                       # 评测脚本、数据集与报告（2026-12-17 已齐备，运行以实际文件为准）
│   ├── eval_rag.py             # 基础检索 RAG 评测（宿主 .venv 或容器内运行）
│   ├── eval_retrieval_compare.py  # #8 基础向量检索 vs MultiQuery+RRF（容器内 eval_bench 运行）
│   ├── eval_coref_compare.py   # #8 指代消解前后对比（core.rewrite，容器内运行）
│   ├── eval_review.py          # #9 人工审核专项批量评测（legacy_memory_two_phase / interrupt_checkpoint 两种后端模式）
│   ├── eval_dataset.json / coref_dataset.json / review_dataset.json  # 各脚本数据集
│   └── eval_report.json / eval_retrieval_compare.json / eval_coref_compare.json  # 已产出报告
├── demo/                       # 演示与测试脚本（compose 已挂载 ./demo:/app/demo，可直接容器内运行；不进运行镜像）
│   ├── 演示脚本.md              # 现场演示脚本（#15 已追加审核中断/记忆/语音/视觉四章）
│   ├── test_review.py          # 两阶段人工审核端到端测试
│   ├── test_coref.py           # 多轮指代消解测试
│   ├── test_interrupt.py       # #11 真中断恢复测试（run / keep-pending / resume；2026-12-18 重启恢复链路已验证）
│   ├── test_persistence.py     # #10/#13/#14 持久化/记忆/视觉自测（write/verify/memory/vision/all；2026-12-18 已验证）
│   ├── start-demo.ps1 / 启动演示.bat
│   ├── stop-demo.ps1 / 停止演示.bat
│   └── reset-memory.ps1 / 重置演示记忆.bat
├── deploy/                     # 【#25 新增】发布 / 回滚 / 体检 / 清理脚本（用法见 deploy/README.md）
│   ├── publish.ps1             # 蓝绿式发布：候选栈 8502 验证通过后再切 8501，失败自动回滚
│   ├── rollback.ps1            # 一键回滚到上一版镜像（读 .release-state.json）
│   ├── health.ps1              # 一键体检：容器 / 主链路 / 指标 / 审核队列 / 发布状态
│   ├── ensure-runtime-deps.ps1 # 运行容器依赖自愈（compose 重建容器后必跑，否则 interrupt 会降级）
│   ├── cleanup-state.ps1       # 状态库清理：过期待审置 expired、清测试会话
│   ├── cleanup_state.py        # 上面脚本的实际执行体（容器内 python 标准库）
│   └── .release-state.json     # 当前 / 上一版镜像 Tag（脚本自动维护，可手工回滚依据）
├── state_candidate/            # 【#25 新增】候选栈独立状态库（避免与正式 SQLite 双写）
├── data/                       # 知识库与 POI 数据（挂载进容器）
│   ├── poi_with_geo.csv        # 带坐标 POI 数据（core/tools.py、core/rag.py 读取）
│   ├── data/                   # 文旅文本知识（yanji_knowledge.txt、yanji_real_official.txt 等）与原始 CSV
│   └── chroma_db_csv/          # 本地 Chroma 段文件副本（运行时向量库走 ./chroma_db_final）
├── chroma_db_final/            # 运行时向量库（compose 挂载到 /app/chroma_db_final，宿主持久化）
├── model_cache/                # 嵌入模型缓存（compose 挂载到 /root/.cache，首次自动下载，实测约 92.3MB）
├── state/                      # #10/#11 状态持久化目录（compose 挂载 /app/state；实测含 geo_agent.db、checkpoints.db、interrupt_pending.json）
└── backup/                     # 只读备份快照（如 20261217-013154），仅用于回滚参考，不进镜像
```

> 说明：`core/chroma_db_final/`、`data/chroma_db_csv/` 为历史/本地副本，已在 `.dockerignore.optimized` 中排除；运行时向量库以根目录 `./chroma_db_final` 的挂载为准。

---

## 3. 环境要求与一键启动

### 3.1 前置条件

- Windows 11 + Docker Desktop（Linux 容器引擎），本机实测 Docker 29.9.3 / buildx 0.38.1。
- 项目根目录 `<project-root>`，已配置 `.env`（从 `.env.example` 复制并填入真实密钥）。
- 首次启动需联网：拉取 `python:3.10-slim` 基底、pip 依赖、BGE 嵌入模型（经 `HF_ENDPOINT=https://hf-mirror.com` 下载到 `./model_cache`）、调用 DeepSeek/高德/和风天气 API。

### 3.2 启动（PowerShell，在 `<project-root>` 下）

```powershell
# 1) 复制环境变量模板并填写密钥（仅首次）
Copy-Item .env.example .env
# 用编辑器打开 .env，填入 DEEPSEEK_API_KEY / AMAP_KEY / QWEATHER_KEY / QWEATHER_HOST
# STATE_DB、VISION_MODEL / VISION_API_KEY / VISION_BASE_URL 为可选键（见第 4 节），不填不影响主链路

# 2) 构建并后台启动两个服务（首次或改了 requirements.txt / Dockerfile 时需要 --build）
docker compose up -d --build

# 3) 查看状态与日志
docker compose ps
docker compose logs -f api
docker compose logs -f geo-agent
```

也可以直接双击 `demo\启动演示.bat`（内部调用 `demo\start-demo.ps1`），脚本会拉起容器并打开浏览器。

### 3.3 健康检查

| 服务 | 地址 | 说明 |
|---|---|---|
| Streamlit 前端 | http://localhost:8501/_stcore/health | 宿主可直接访问，返回 `ok` 即健康；页面入口 http://localhost:8501 |
| FastAPI 后端 | http://localhost:8000/docs | `api` 服务仅在 compose 网络内暴露 8000，**宿主未发布 8000 端口**；可在容器内访问，或用 `docker exec yanji_agent_api curl -f http://localhost:8000/docs` 验证 |

```powershell
# 后端健康检查（容器内）
docker exec yanji_agent_api curl -f http://localhost:8000/docs

# 前端健康检查（宿主）
curl http://localhost:8501/_stcore/health
```

### 3.4 代码/配置变更的生效方式（bind-mount 开发流）

| 改动内容 | 生效命令 | 说明 |
|---|---|---|
| `core/`、`web_ui.py`、`fastapi_server.py` | `docker compose restart api geo-agent`（或对应服务） | 源码已 bind-mount，无需重建镜像；api 无自动 reload，必须 restart |
| `.env` | `docker compose up -d` | `restart` 不会重新读取 `env_file`，需 `up -d` 重建容器环境 |
| `requirements.txt` / `Dockerfile` / `.dockerignore` | `docker compose up -d --build` | 依赖或构建文件变更才需要重新构建；网络不佳时 pip 下载可能超时 |
| `memory.json` | 无需重启 | 后端每请求重读；也可用 `demo\重置演示记忆.bat` 恢复默认值 |
| `state/`（geo_agent.db、checkpoints.db）、`demo/` | 无需重启 | compose 已 bind-mount；SQLite 库由服务读写，勿在运行中删除或手工改库；`demo/` 脚本在容器内 `/app/demo` 直接运行 |
| `chroma_db_final/`、`data/`、`model_cache/` | 无需重启 | 挂载目录直接生效；不要在运行中删除向量库目录 |

### 3.5 停止与回滚

```powershell
docker compose stop          # 停止容器，保留数据与卷
# 严禁在演示/开发现场执行：docker compose down -v
# -v 会删除命名卷与挂载数据（向量库、模型缓存、记忆），下次需重新下载/建库
```

**版本与镜像回滚（2026-12-18 起）**

```powershell
# 代码回滚：仓库已 git init，任意一次改动都可 diff / 回退
git log --oneline -10
git checkout -- core/store.py            # 撤销工作区改动
git reset --hard <commit>                # 回到某个提交（会丢未提交改动，慎用）

# 镜像回滚：12-18 打补丁前的旧镜像仍保留
docker tag yanji-geo-agent:pre-rebuild-20261218 yanji-geo-agent:latest
docker compose up -d
```

---

## 4. 环境变量

`.env.example` 当前包含以下占位键（2026-12-17 核对，共 8 个；真实值写入本地 `.env`，不要提交到仓库、不要写进文档/截图）：

| 键 | 占位值（模板） | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | `sk-填入你的DeepSeekKey` | DeepSeek 大模型 API Key，用于 Agent 推理与回答生成；缺失时 LLM 链路不可用 |
| `AMAP_KEY` | `填入你的高德Key` | 高德地图 Web 服务 Key，用于 POI 地理编码、路线规划与前端地图 marker |
| `QWEATHER_KEY` | `和风天气key` | 和风天气 API Key，用于实时天气工具 |
| `QWEATHER_HOST` | `和风天气地址` | 和风天气 API 主机地址（按服务商提供的专属域名填写） |
| `STATE_DB` | （留空） | #10 业务状态库 SQLite 路径；留空默认容器内 `/app/state/geo_agent.db`，相对路径按 `/app` 解析、本地无 `/app` 时回退 `./state`；LangGraph checkpoint 同目录 `checkpoints.db` |
| `VISION_MODEL` | （留空） | #14 可选视觉模型名（OpenAI 兼容接口，如 `gpt-4o-mini` / `qwen-vl-max` 等）；留空=不启用视觉，主链路保持纯文本 |
| `VISION_API_KEY` | （留空） | 视觉模型 API Key；留空时回退使用 `DEEPSEEK_API_KEY`（以 `core/vision.py` 实际读取逻辑为准） |
| `VISION_BASE_URL` | （留空） | 视觉接口基址，可选，默认 `https://api.openai.com/v1`（国内可填兼容中转地址） |

以下变量由 `docker-compose.yml` 的 `environment` 注入，**不在 `.env.example` 中**，一般无需手动设置：

| 键 | 注入位置 | 说明 |
|---|---|---|
| `API_BASE_URL=http://api:8000` | `geo-agent` 服务 | 前端经 compose 服务名访问后端 |
| `CHROMA_API_IMPL=chromadb.api.rust.RustBindingsAPI` | `api`、`geo-agent` | Linux 容器使用 Chroma 自带 Rust 后端；不设置时 `core/rag.py` 会尝试 SegmentAPI（需 hnswlib，容器内没有），可能导致后端启动失败 |

> 视觉为可选能力：`VISION_MODEL` 留空时，`fastapi_server.py` 推送 `vision_unavailable` 事件并继续纯文本流程，不阻断主链路；修改 `.env` 后需 `docker compose up -d` 重新读取 `env_file`（`restart` 不重读）。详见 5.6 与第 9 节。

> **#24 推理性能可选变量（默认全部关闭，详见 5.7）**：`MULTIQUERY_ENABLED`、`MULTIQUERY_MAX_PER_QUERY`、`EMBEDDING_BACKEND`、`EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY`、`EMBEDDING_MODEL`、`RERANKER_ENABLED`、`RERANKER_MODEL`、`RERANKER_CACHE_DIR`、`RERANKER_HTTP_URL`、`RERANKER_HTTP_MODEL`、`RERANKER_TIMEOUT`；完整注释与默认值见 `.env.example`。

---

## 5. 架构说明

### 5.1 总体链路

```
浏览器 (Streamlit :8501)
   │  SSE /chat（POST，流式 data: 帧）
   ▼
FastAPI 后端 (yanji_agent_api :8000，fastapi_server.py)
   │  加载 memory.json → core.rewrite 指代改写 → core.agent.graph 执行 LangGraph
   ▼
LangGraph 状态机 (core/agent.py)
   ├── 路由：router（weather / chat / rag / tool_route / tool_nearby / poi_location）
   ├── RAG 链：rag_search_node → constraint_parse → memory_filter → budget_check
   │           → timeline_plan → plan_validate → answer
   ├── 工具链：tool_node（POI/路线/天气）→ need_human_review? → human_review / answer
   ├── 审核链：human_review → review_after_node（review_resolved → answer；否则 review_pause → END）
   └── 记忆链：answer → memory_extract → END（memory_filter 在 RAG 链中注入画像）
   │
   ├── Chroma 向量库（./chroma_db_final 挂载）+ BGE 嵌入（./model_cache 挂载）
   ├── 高德 / 和风天气 / DeepSeek 外部 API
   └── memory.json（./memory.json 挂载，全局结构化记忆）
```

### 5.2 RAG 检索链路

1. **查询改写**：`core/rewrite.py` 在需要时懒加载 `langchain_openai.ChatOpenAI`，结合历史把指代/省略句改写为完整查询（如「那他的人均多少钱？」→「服务大楼的冷面人均多少钱？」）。
2. **向量检索**：`core/retriever.py` 用 `langchain_chroma.Chroma` + `langchain_huggingface.HuggingFaceEmbeddings`（BGE 模型经 `HF_HOME=/root/.cache/huggingface` 挂载缓存）；`core/rag.py` 同时提供基础检索器 `base_retriever` 与 MultiQuery + RRF 融合检索器 `final_retriever`（`EnsembleRetriever` / `MultiQueryRetriever`）。
3. **上下文组装与生成**：检索文档经 `langchain_text_splitters` 切分、`langchain_core.documents.Document` 承载，拼入提示词后由 DeepSeek 生成回答；`core/rag.py` 还会读取 `data/poi_with_geo.csv`（pandas）做 POI 信息补充与清洗。
4. **评测对照**：`eval/eval_rag.py` 复用同一套检索器，对比基础检索与 RRF 融合的本地实体 Recall@5，并可选 RAGAS ContextRecall。

### 5.3 两阶段人工审核与中断恢复（现状与目标）

**当前已实现（内存态两阶段审核，live 代码可验证）：**

- 触发条件：`tool_node` 调用高德路线工具 `get_route_api`，当 `duration > 3.0` 小时（如延吉→长春自驾）时置 `need_human_review`，进入 `human_review` → `review_pause` 节点，图在 `review_pause` 后结束本轮。
- 第一阶段：`fastapi_server.py` 的 `/chat` 执行图后若 `result.review_pending`，通过 SSE 推送 `review_required`、`review_id`（`uuid4().hex`）与 `review` 卡片数据（原因 `long_drive`、起点/终点、时长、详情、建议）。
- 服务端暂存：`_PENDING_REVIEWS` 内存字典 + `_REVIEW_TTL_SECONDS=600`（10 分钟），保存本轮 query/history；`_create_review_record` / `_take_review_record` / `_cleanup_pending_reviews` 负责创建、取出（pop）与过期清理。
- 第二阶段：前端带 `review_id` 与 `approved=true/false` 再次 POST `/chat`；服务端取出暂存记录，先做查询改写，再以 `review_resolved=True`、`human_confirm=approved` 初始化状态恢复图执行：
  - `approved=true`：继续路线规划并给出回答；
  - `approved=false`：走取消/替代交通话术；
  - `review_id` 过期或不存在：返回 `review_invalid` 与「审核会话已过期或不存在，请重新提问。」
- 前端：`web_ui.py` 的 `_render_review_card` 渲染确认/取消按钮，点击后写入 `st.session_state.review_action`，二次请求携带 `review_id/approved`；SSE 解析 `review_required/review_id/review` 事件。
- 端到端测试：`demo/test_review.py`（见 6.2）。

**中断恢复（2026-12-18 已端到端验证，含容器重启）：**

- `core/agent.py` 已接入 LangGraph 原生 `interrupt()` + `langgraph-checkpoint-sqlite`（运行容器与 slim 候选镜像均为 3.1.3）+ `thread_id` 检查点：`review_pause` 节点在 `INTERRUPT_ENABLED` 时调用 `interrupt(review_info)` 挂起，resume 字典据此放行/取消；checkpoint 写入 `/app/state/checkpoints.db`（路径由 `STATE_DB` 推导，默认 `/app/state`）。
- 2026-12-17 只读核对：`docker-compose.yml` 已挂载 `./state:/app/state` 与 `./demo:/app/demo`；运行中 `yanji_agent_api` 容器内 `/app/state/` 可见 `checkpoints.db`（含 WAL 写入）、`geo_agent.db`、`interrupt_pending.json`，`/app/demo/test_interrupt.py` 已就位。
- **2026-12-18 实测证据**（`eval/interrupt_restart_chain_20261218.log`）：`keep-pending` 落盘 → `docker restart yanji_agent_api` → `resume ... true` 与 `resume ... false` 两个分支均为 **PASS=4 / FAIL=0**，`resume_source=interrupt`；重启后 `/reviews/pending` 仍能查到该待审记录（`pending_count=1, status=pending`），证明恢复走的是 checkpoint 而非内存。
- 注意：`langgraph-checkpoint-sqlite` 在 12-17 才写入 `requirements.txt`，旧镜像（`yanji-geo-agent:latest`，构建于 12-16）内部没有该包；**compose 重建容器后必须执行 `deploy\ensure-runtime-deps.ps1` 补装**，否则启动日志会打印「langgraph-checkpoint-sqlite 不可用」并自动降级为内存两阶段（`interrupt_enabled=false`）。`publish.ps1` / `rollback.ps1` 已内置这一步。
- 降级策略保留：checkpointer 初始化失败或 `langgraph-checkpoint-sqlite` 缺失时 `INTERRUPT_ENABLED=False`，自动回退上述内存 `review_id` 两阶段方案；内存方案重启丢暂存、TTL 600 秒，属已知限制。

### 5.4 SQLite 状态持久化（2026-12-18 已验证，含重启比对）

- **LangGraph checkpointer**：`core/agent.py` 用 `langgraph-checkpoint-sqlite==3.1.3`（运行容器与 slim 候选镜像均已安装，传递依赖 `aiosqlite`、`sqlite-vec` 自动带入）创建 `SqliteSaver`，按 `thread_id` 保存图状态，库文件 `/app/state/checkpoints.db`；初始化失败自动降级为无 checkpointer 编译。
- **业务状态库**：`core/store.py` 用标准库 `sqlite3`（不引入重型依赖）写入会话/消息/待审记录/审核审计/记忆快照，库文件 `/app/state/geo_agent.db`，路径由 `STATE_DB` 控制（留空默认 `/app/state/geo_agent.db`）。
- **挂载与证据**：`docker-compose.yml` 已挂载 `./state:/app/state`；2026-12-17 只读核对容器内两库文件均存在且有 WAL 活动。表结构与写入字段以 `core/store.py` 实际实现为准，本 README 不虚构表名。
- **测试**：`demo/test_persistence.py` 提供 `write / verify / memory / vision / all` 子命令（见 6.2）。2026-12-18 容器内实测：`write` 8/8、`verify` 9/9 全部 PASS，重启后消息数、user→assistant 顺序、pending 状态、审计 approved 与起终点/时长均保持一致（`eval/distributed_smoke_sqlite_20261218.json`）。
- **PG / Redis 分布式后端**：默认不启用；`STATE_BACKEND=postgres` + `STATE_LOCK_BACKEND=redis` 时才走 `PostgresStore` / `_RedisLockManager`，缺依赖或连不上自动回退 SQLite。2026-12-18 已用真实容器实跑（PG 建表/并发抢占/release 后重抢、Redis SET NX PX 加锁/错 token 释放失败/正确释放），结果 `all_pass=true`（`eval/_dist_pg_redis_live_result.json`）。

### 5.5 记忆闭环（已实现）

- **写入**：`answer` 节点后进入 `memory_extract`，从对话中抽取同行人（`companion`）、身体条件（`physical.can_climb/walk_level/motion_sickness`）、偏好（`preference.like_poi_type/dislike_poi_type/dislike_food/favor_style`）、预算（`budget.daily_max`）等结构化字段，写回 `<project-root>\memory.json`（容器内 `/app/memory.json`，由 compose 挂载）。
- **读取与注入**：`fastapi_server.py` 每请求调用 `core.tools.load_memory` 读取记忆；`memory_filter` 节点与 `answer` 节点把画像（如晕车、同行人、忌口、忌口 POI 类型、每日预算）注入提示词。
- **重置**：`demo/重置演示记忆.bat`（`demo/reset-memory.ps1`）先备份 `memory.json.bak-yyyyMMdd-HHmmss`，再恢复为默认值（UTF-8 无 BOM），不重启容器（后端每请求重读），并通过 `docker inspect` 检查 `yanji_agent_api` 健康状态。
- **边界**：`memory.json` 是全局单文件、不按会话隔离；「新建对话」只清前端会话，不清记忆。换演示人设前先重置。

### 5.6 语音输入/播报与可选视觉（组件已产出，浏览器/端到端待联调/待验证）

- **语音（浏览器 Web Speech API）**：`web_ui.py` 已声明自定义组件 `core/web_components/voice_input/index.html`，侧边栏提供「语音输入」总开关与 `fill`（填入输入框）/ `send`（直接发送）模式，识别结果经组件回传 `st.session_state.voice_text`；识别与合成在浏览器侧完成，Python 侧不新增重型依赖。**本代理未在浏览器中实测麦克风授权、识别准确率与播报效果，标注「待联调/待验证」；组件加载失败时前端降级为纯文字输入并给出提示。**
- **可选视觉模型**：`core/vision.py` 提供 OpenAI 兼容多模态调用；`fastapi_server.py` 在 `/chat` 前做图片预处理：配置 `VISION_MODEL` 时理解图片并随请求走文本 Agent，未配置或调用失败时推送 `vision_unavailable` SSE 事件（含 `vision_enabled` 标志）并继续纯文本流程，不阻断主链路。`web_ui.py` 提供图片上传/待发送图片状态，并通过 `GET /config/capabilities` 探测 `vision_enabled / voice_enabled / memory_enabled`。**视觉 Key、端点与多模态消息格式的端到端效果待联调/待验证。**

### 5.7 #24 推理性能可选能力（MultiQuery / Embedding 后端 / Reranker，默认全部关闭）

> 三项能力均由环境变量显式开启，默认配置与旧版行为完全一致；#16 本轮未重启现网容器，代码改动需用户授权 `docker restart yanji_agent_api` 后才在 uvicorn 进程生效（默认关闭，重启前后行为无变化）。

**① MultiQuery 改写检索（`MULTIQUERY_ENABLED`，默认 `false`）**

- 关闭：`core/rag.py` 的 `rag_search` 走 `base_retriever` 单查询路径，**零改写 LLM 调用**；开启：启用 `MultiQueryRetriever` + `EnsembleRetriever`（RRF 0.5/0.5，原算法与注释保留），子查询上限 `MULTIQUERY_MAX_PER_QUERY`（默认 3，仅非默认值时自定义 prompt 限制）。
- 请求级覆盖：`POST /chat` 请求体可带 `need_multiquery: true/false`，优先级 **请求字段 > 环境变量**；不传取 `MULTIQUERY_ENABLED`。覆盖经 ContextVar 透传到图内 `rag_search_node`，线程池复用后自动复位，不污染其他请求。
- 成本（真实评测对照，非本轮结果）：#22 `eval/eval_generalization_compare.json` 的 synonym 子集（50 条）basic 均耗 0.0255s vs MQ+RRF 0.7398s ≈ **29.0 倍**；#8 全量 65 条 `eval/eval_retrieval_compare.json` rrf 均耗 0.7283s vs basic 0.0233s ≈ 31.3 倍（rrf 含改写 LLM 生成与双路检索 + RRF）。开启前请评估 DeepSeek 调用量与延迟。

**② Embedding 后端（`EMBEDDING_BACKEND=local|http|onnx`，默认 `local`）**

- `local`：保持 `BAAI/bge-small-zh-v1.5` SentenceTransformer 路径、模型/缓存目录与归一化参数不变，65 条基线检索结果不变。
- `http`：OpenAI 兼容 `/v1/embeddings`（兼容 TEI），读 `EMBEDDING_BASE_URL / EMBEDDING_API_KEY / EMBEDDING_MODEL`，用主清单已有的 `requests` 批量 embed；校验返回条数与向量维度，连接失败 / 401 / 403 / 模型不匹配均抛出带明确提示的 RuntimeError。
- `onnx`：预留分支；未安装 `onnxruntime` 时抛出明确 RuntimeError（含 `pip install 'onnxruntime>=1.18,<2'` 提示，见 `requirements.optional.txt` 组 5），不静默伪装成 local。
- **维度对齐与重建**：http 后端初始化时比对输出维度与现有 `chroma_db_final` 集合维度（bge-small-zh 为 512 维）；不一致只告警/报错，**禁止自动删库或重建**。切换后端需先备份 `chroma_db_final`，再用新嵌入重新嵌入/重建向量库，否则检索结果不可用。

**③ Reranker 重排（`RERANKER_ENABLED`，默认 `false`）**

- 开启后在基础/MQ 检索召回后追加后置重排：本地 `sentence-transformers.CrossEncoder`（`RERANKER_MODEL` / `RERANKER_CACHE_DIR`，主镜像已含 sentence-transformers 2.7.0），或 HTTP 后端（`RERANKER_HTTP_URL` / `RERANKER_HTTP_MODEL`，最小请求/响应映射见 `core/reranker.py`）。
- **优雅降级**：模型下载/加载失败、HTTP 不可达/鉴权失败/响应异常时，自动返回原检索顺序并在检索元数据标记 `reranker_degraded=true`（`core.rag.get_last_retrieval_meta()` 可读），请求不失败。
- 依赖：仅 `onnxruntime` 为新增可选包（`requirements.optional.txt` 组 5）；本地 reranker 复用主镜像 sentence-transformers，HTTP rerank 复用主清单 requests，均不重复 pin；默认镜像构建不安装重依赖，`requirements.txt` 未改动。

### 5.8 简易指标与可观测（#25，默认开启、只读）

- **实现**：`core/metrics.py` 纯标准库、进程内聚合、线程安全；`fastapi_server.py` 加了一个 HTTP 中间件做旁路统计（不改变任何路由行为），并暴露两个只读端点：
  - `GET /metrics`：Prometheus 文本格式，可 `curl` 直读；
  - `GET /metrics/summary`：结构化 JSON 快照（uptime、HTTP 计数、业务计数、最近 20 条请求）。
- **指标口径**：`http_requests_total{route,status}`（route 用**路由模板**，如 `/sessions/{session_id}/messages`，不会把会话 id 写进标签）、`http_request_duration_seconds_{sum,count}{route}`、`app_chat_requests_total`、`app_review_created_total`、`app_review_resume_total{result="approved|cancelled"}`、`app_answer_total`、`app_uptime_seconds`、`app_info{version,state_backend,auth_enabled,interrupt}`。
- **边界**：进程级、重启清零；`/chat` 是流式接口，耗时只统计到「响应头已返回」，真实生成长度看 `app_answer_total` 与日志；`/metrics` 自身不计数；api 未发布到宿主机，指标仅容器网络内可见（宿主查看：`docker exec yanji_agent_api curl -s http://localhost:8000/metrics`）。
- **冒烟**：`eval/metrics_smoke.py` 覆盖 6 个断言（200、HELP/uptime、计数递增、路由模板无高基数、summary JSON、自身不计数），2026-12-18 实测 `all_pass=true`（`eval/metrics_smoke.json`）。

### 5.9 发布 / 回滚 / 体检 / 清理（#25，`deploy/`）

| 脚本 | 作用 | 关键约束 |
|---|---|---|
| `deploy/publish.ps1` | 蓝绿式发布：构建新镜像 → 起候选栈（8502，独立 `state_candidate`）→ 健康门禁 + 冒烟 → 切正式栈（8501）→ 复检 → 写 `.release-state.json` → 停候选 | 候选不健康/冒烟失败时**不动正式环境**；切换后自检失败自动回滚旧 Tag |
| `deploy/rollback.ps1` | 一键回滚到 `previous`（或 `-Tag` 指定）并自检 | 目标镜像必须本地已存在，不自动拉取/构建，避免回滚成未知版本 |
| `deploy/health.ps1` | 一键体检：容器健康、`/docs`、能力位、指标、审核队列、发布状态 | 只读，不重启、不改配置 |
| `deploy/ensure-runtime-deps.ps1` | 运行容器依赖自愈（checkpoint / psycopg / redis / PyJWT，按 `.env` 判断） | **2026-12-18 起镜像已自带 checkpoint 包，本脚本降级为应急兜底**（换了基础镜像或临时手工装包时再用）；`publish`/`rollback` 仍内置调用 |
| `deploy/cleanup-state.ps1` | 状态库清理：过期待审置 `expired`，可选清测试前缀会话 | 默认 dry-run，加 `-Apply` 才写库 |

- **停机口径（如实）**：这是「候选验证 + 快速切换」，正式栈重建期间 8501 约 15–35 秒不可用；真·零停机需要在前端前置 Nginx 做上游切换，本项目未内置。
- **实测**：2026-12-18 `publish -SkipBuild -Tag rc-20261218` 全流程 PASS（候选 4 项冒烟全过，切换 35 秒），`rollback` 回到 `latest` PASS（32 秒，`docs=200 / ui=ok`），状态文件见 `deploy/.release-state.json`。
- **镜像 Tag 变量**：`docker-compose.yml` 的 `image` 已改为 `yanji-geo-agent:${IMAGE_TAG:-latest}`，不设 `IMAGE_TAG` 时行为与旧版一致（仍用 `latest`）。

### 5.10 待审过期语义与镜像自包含（2026-12-18 补充）

**① 待审过期在查询层过滤（`core/store.py`）**

- 之前的问题：`list_pending_reviews()` 只按 `status='pending'` 取数，超过 TTL（600s）的记录仍会出现在 `/reviews/pending`，只能靠 `deploy/cleanup-state.ps1` 事后清扫。
- 现在的做法：SQLite 与 Postgres 两条链路都在查询层加 `(expires_at IS NULL OR expires_at = '' OR expires_at > now)`，过期记录直接不返回；`expires_at` 为空视为不过期（兼容历史数据）。
- 职责边界：**读过滤不改写数据**（物理行仍是 `pending`），彻底清库仍由 `cleanup_state.py` 负责；两条路互不依赖，不会出现"脚本没跑就漏出过期单"。
- 实测：库中同时写入一条过期、一条有效待审，`/reviews/pending` 只返回有效那条（`count=1`），而库里过期的仍是 `pending`——证明是查询层过滤而非数据被改。

**② 镜像自包含 checkpoint 包（`Dockerfile.depfix`）**

- 之前的问题：`latest` 镜像构建早于 `requirements.txt` 的 12-17 更新，镜像内缺 `langgraph-checkpoint-sqlite`，容器一重建 `interrupt_enabled` 就静默变 `false`，只能靠 `ensure-runtime-deps.ps1` 在运行中 `pip install`。
- 现在的做法：`Dockerfile.depfix`（`FROM yanji-geo-agent:latest` + 一行 `pip install`）把包烘进镜像，新镜像 `024e41a296cb` 内 `langgraph-checkpoint-sqlite==3.1.3` 自带于 `/root/.local/...`；`docker compose up -d` 重建容器后立即 `interrupt_enabled=true`，全程未执行任何补装。
- **为什么不整包重建**：2026-12-18 实测本机到 pypi.org 只有 5–9 kB/s（清华源缺 12-17 这批新 pin，pip 自动回落到 pypi.org），整包重下 torch 等约 2GB 预计数小时，故采用"继承 + 补一层"的确定性做法。网络恢复后仍建议执行一次干净重建：`docker build -t yanji-geo-agent:latest .`。旧镜像已留 Tag `pre-rebuild-20261218`（ID `a02061135bba`）可随时回退。

### 5.11 RAG 引用（#P1，来源 / 相似度 / 前端"依据"）

- **链路**：`core/rag.py` 的 `retrieve_documents()` 在返回 docs 的同时，用 `build_citations()` 把每篇文档转成结构化引用：`rank / source / file / name / snippet / distance / cosine_sim`。
- **相似度口径如实**：Chroma 返回 L2 距离（bge 向量已归一化），换算式为 `cosine_sim = 1 - distance/2`，取不到分数时为 `null`，不编造数值；前端注明"仅作相对参考"。
- **贯通方式**：`rag_search_node` 把引用写进 state 的 `citations` 字段 → `run_graph_sync` 带出 → `/chat` 的 SSE 先推一帧 `{"citations": [...]}`（不带 content，旧前端自动忽略）→ `web_ui.py` 在助手消息下方折叠展示"📚 依据（N 条知识片段）"，历史消息同样保留。
- **调试端点**：`GET /rag/preview?q=...&k=5`，只跑检索、不调大模型（约 0.3 秒），返回引用 + 检索元数据 + 上下文片段，演示时可现场点开看"命中了哪些知识块"。
- **冒烟**：`eval/citations_smoke.py` 7 项断言全 PASS（preview 有引用/含来源片段/含相似度/元数据完整、chat SSE 收到 citations 帧、正文完整、收到 [DONE]），结果见 `eval/citations_smoke.json`。

### 5.12 真流式输出（#T2，token 级 SSE）

- **之前**：`graph.invoke()` 跑完整轮，再把整段答案按 8 字 / 0.04s 切片往外推，本质是"假装流式"，首字延迟 = 整轮生成时间。
- **现在**：`answer` 节点直接消费 `llm_answer.stream()`，每拿到一个 chunk 经 `core/streaming.py` 的 ContextVar sink 写进线程安全队列，事件循环侧立刻写成 `{"content": "..."}` 帧。首字延迟≈首个 token 时间（实测 2.9s / 总 4.1s，其中约 2.4s 花在生成前的路由、RAG、过滤节点上）。
- **引用帧提前**：`rag_search_node` 检索完成即推 `{"citations":[...]}`，比正文更早到前端，界面"依据"先出现、正文随后逐字增长。
- **降级不破坏旧行为**：规则直回（`direct_reply`）、地点查询（答案被工具文本覆盖）、流式异常回退这三种情况没有 token，SSE 侧自动退回 8 字分片，`streaming` 字段标为 `chunked`，前端无需改动。
- **帧合并**：模型常一个字一个 chunk，逐字推会让 Streamlit 每秒重绘几十次。`stream_generator` 把 token 攒进缓冲，**满 12 字或距上次输出 ≥60ms** 才发一帧；事件帧（citations/vision）前先 flush，流结束再 flush 尾字。实测正文 111 字 → 11 帧（均 10.1 字/帧），观感仍是逐字增长，前端重绘次数降一个量级。
- **可观测**：done 帧带 `streaming`（token/chunked）与 `first_token_ms`；`/metrics` 新增 `app_first_token_seconds_sum/count{kind="token"}`；界面每条回答下方有一行 `🧭 trace ... · 真流式 · 首字 xxms`。
- **冒烟**：`eval/stream_smoke.py` 12 项断言全 PASS（非空正文、多帧增量且每帧均字 3–40、首字早于结束、citations 先于正文、done 帧字段、/trace 阶段、/memory/profile、指标），结果见 `eval/stream_smoke.json`。

### 5.13 trace_id 全链路追踪（#T1）

- **生成与透传**：HTTP 中间件优先读请求头 `X-Trace-ID`（便于前端/网关串联），否则生成 `tr_xxxxxxxxxxxxxxxx`；响应头回写 `X-Trace-ID`，同时挂 `request.state.trace_id` 供流式生成器使用（流式响应体在中间件 context 复位后才执行，拿不到 ContextVar）。
- **贯穿方式**：`run_graph_sync(trace_id=...)` 在线程池线程里显式 `set_trace_id()`，图内所有节点都被 `obs.traced_node()` 包了一层，自动记录 `node:xxx` 耗时；`answer` 节点额外记 `llm:answer`（含 streamed/chars），SSE 侧记 `stream:first_token` 与 `stream:total`。
- **查询**：`GET /trace/{id}` 返回本次请求的阶段拆解（节点耗时、LLM 耗时、首字延迟、总耗时、是否完成）；`GET /traces/recent?limit=20` 看最近若干条。只保留进程内最近 100 条，重启清零（不落库，避免写放大）。
- **价值**：面试/排障时可以直接说"这条请求 router 320ms、rag 480ms、answer 2.4s、首字 2.9s"，而不是"感觉有点慢"。

### 5.14 跨会话偏好记忆（#T3，MEMORY 节点）

- **为什么需要**：原来只有 `memory.json` 单文件 + 会话快照，偏好与进程/文件绑死，换会话、换机器就丢；而且整份画像会被塞进 prompt，噪声大。
- **现在**：`core/memory.py` + `memory_profile` 表（SQLite/PG 各一份，`profile_id='default'` 单行）保存跨会话画像；`memory_recall` 作为图入口节点，把"请求自带偏好 > store 画像 > memory.json"合并后，按当前问题做**规则召回**（8 类字段 × 关键词），只把相关条目注入 prompt，并输出命中理由。
- **写回**：`memory_extract` 节点在原有抽取后同步写 store 画像（带 `updated_at`、`source_session`），同时保持 `memory.json` 兼容。
- **接口**：`GET /memory/profile?q=...`（画像 + 相关召回 hits）、`POST /memory/profile/reset`（清空画像）、`GET /memory`（原有：全局/会话/合并视图）。
- **实测**：会话 A 说"我不吃香菜，还带着老人" → store 画像写入 `dislike_food=["香菜"]`、`companion="elderly"`（`source_session=mem_e2e_a`）；换会话问"带家人吃点啥"，`/memory/profile?q=...` 召回这两条并给出理由。验证后已重置画像为空，避免带着测试偏好演示。

---

### 5.15 多用户与多实例（#P1，生产化第一步）

**问题**：原来有两处"只能一个人用"的假设——①画像表 `memory_profile` 只有一行 `profile_id='default'`，全站共用；②中断 checkpoint 用 `SqliteSaver`，单进程单文件，起第二个实例读不到断点。演示没问题，一上多用户/多副本就串味、就断链。

**改动**：

| 层 | 改动 | 效果 |
|---|---|---|
| 画像存储 | 新表 `user_profile(user_id, profile_id)` 为主键（SQLite/PG/`01_init.sql` 三处同步），旧表保留只读 | 每个用户一份画像，互不可见 |
| 用户识别 | `_resolve_user_id`：JWT `sub` > `X-User-ID` 请求头 > `default`；只保留字母数字下划线短横线、最长 64 | 既能接鉴权体系，也能让脚本按用户打点 |
| 记忆读写 | `memory.recall/save_profile/reset_profile` 全部带 `user_id`；`memory.json` 只代表 default 用户，其他用户不再继承 | 彻底堵住"A 的忌口漏给 B" |
| 中断状态 | `CHECKPOINTER_BACKEND=postgres` + `psycopg` **ConnectionPool**（`langgraph-checkpoint-postgres`） | 多进程/多副本共享同一份断点；PG 不可用自动回退 SQLite，启动不阻断 |
| 依赖 | 新增 `requirements.prod.txt` + Dockerfile 末尾独立层 + `docker/Dockerfile.p1-deps`（在现有镜像上加一层） | 不触发主依赖层重装（pypi 不通时也能出镜像） |

**实测**：

| 用例 | 结果 |
|---|---|
| 单元：用户隔离/清空互不影响/归一化（`tests/test_profile_user_unit.py`） | 6/6，全库 31/31 |
| `demo/test_profile_users.py`（真实 HTTP，alice/bob/default 三用户） | 5/5 PASS |
| `demo/test_multi_instance.py`（A 实例触发审核 → B 实例续跑） | 3/3 PASS，`resume_source=interrupt` |
| 中断回归 `demo/test_interrupt.py`（checkpoint 已在 PG） | 9/9 PASS |
| 集成 8/8、流式冒烟 12/12 | 通过 |

**怎么开**（默认仍走 SQLite，不改变演示路径）：

```powershell
# 1) 构建带 PG 依赖的镜像（只加一层，秒级）
docker build -f docker/Dockerfile.p1-deps -t yanji-geo-agent:p1 .

# 2) .env 里加三行（见 .env.example）
#    IMAGE_TAG=p1
#    CHECKPOINTER_BACKEND=postgres
#    DATABASE_URL=postgresql://geoagent:change_me_db_password@postgres:5432/geoagent

docker compose --profile distributed up -d
docker logs yanji_agent_api | Select-String "PostgresSaver"

# 3) 起第二个实例验证跨实例续跑
docker run -d --name yanji_agent_api_b --network geo-agent_default --network-alias api_b `
  --env-file .env -e CHROMA_API_IMPL=chromadb.api.rust.RustBindingsAPI `
  -v "<project-root>\core:/app/core" -v "<project-root>\fastapi_server.py:/app/fastapi_server.py" `
  -v "<project-root>\state:/app/state" -v "<project-root>\demo:/app/demo" `
  -v "<project-root>\chroma_db_final:/app/chroma_db_final" -v "<project-root>\data:/app/data" `
  -v "<project-root>\model_cache:/root/.cache" -v "<project-root>\memory.json:/app/memory.json" `
  yanji-geo-agent:p1 uvicorn fastapi_server:app --host 0.0.0.0 --port 8000
docker exec yanji_agent_api python /app/demo/test_multi_instance.py run --a http://api:8000 --b http://api_b:8000
```

**边界（诚实）**：本轮只解决"画像 + 断点"两处，业务库（会话/消息/待审/审计）仍在 SQLite，多副本并发写同一文件只适合单机；跨主机要靠 5.16 的 `STATE_BACKEND=postgres`。

---

### 5.16 业务状态库共享（#P2-1，`STATE_BACKEND=postgres`）

**问题**：会话、消息、待审、审计、记忆快照都在 `state/geo_agent.db`。第二个副本读不到第一个副本刚写的消息，A 实例创建的待审单在 B 实例里"不存在"——多副本形同虚设。

**改动**：

| 层 | 改动 | 说明 |
|---|---|---|
| 迁移 | 新增 `demo/migrate_state_to_pg.py` | SQLite → PG 原样搬迁，`ON CONFLICT DO NOTHING` 幂等；显式 id 导入后 `setval` 推进 `messages/review_audit` 序列，避免自增撞主键 |
| 读路径 | `PostgresStore` 新增 `_query_all/_query_one`（在 `with` 内固化列名） | 修掉"游标离开 `with` 后 `description` 为空"导致的 `list_messages/list_audit/get_session/get_pending_review/get_memory_snapshot` 全部返回空 |
| 画像 | 模块级 `upsert/get/delete/list_memory_profile` 检测到 PG 后端时转发 | `core/memory.py` 老调用方不走 `get_store()`，否则画像会一半在 PG 一半在 SQLite |
| 锁 | `STATE_LOCK_BACKEND=postgres`（`pg_advisory_lock`） | 跨实例互斥增强，最终裁决仍是条件 UPDATE |

**实测**：

| 用例 | 结果 |
|---|---|
| 迁移 6 张表 | sessions 192 / messages 475 / pending 95 / audit 40 / snapshot 135 / profile 1，行数全对齐 |
| `demo/test_state_pg.py`（A 写 → B 读同一 session） | 2 条消息两边一致，"共享成功" |
| `demo/test_multi_instance.py`（A 触发审核 → B 续跑 + 审计可见） | 3/3 PASS |
| 集成 8/8、中断 9/9、画像 5/5、流式 12/12、单元 31/31 | 全绿 |
| 写入落点核对 | 对话后 PG +1 session/+2 messages，SQLite 行数不变 |

**怎么开 / 怎么回滚**：

```powershell
docker exec yanji_agent_api python /app/demo/migrate_state_to_pg.py run   # 幂等，可重复跑
# .env: STATE_BACKEND=postgres / STATE_LOCK_BACKEND=postgres
docker compose up -d api            # 注意：restart 不会重读 env_file，必须 up -d 重建
# 回滚：STATE_BACKEND=sqlite 再来一次 up -d api（SQLite 里旧数据仍在，未删）
```

---

### 5.17 限流 / 日配额 / 成本核算（#P2-2）

**问题**：公网入口 + 多副本后，一个用户循环刷接口就能同时打爆 LLM 账单和检索并发；也没有任何地方能看到"这个用户今天花了多少钱"。

**改动**：新增 `core/quota.py`（约 290 行，零重型依赖）

| 能力 | 实现 | 默认 |
|---|---|---|
| 每分钟限速 | 自然分钟窗口计数（key 带分钟桶），超限返回 429 + `Retry-After`（距下一分钟秒数） | 20 rpm |
| 每日提问数 | 日 key + TTL 2 天，超限 429（`retry_after`=距 0 点秒数） | 200 次 |
| 每日 token 预算 | 生成前看已用量，超预算直接拒 | 200k |
| 成本核算 | 生成后按 `字符数/1.5` 估 token，分别按输入/输出单价累计 ¥ | 0.001 / 0.002 元每 1k |
| 计数后端 | Redis 优先（多副本共享），无 Redis/连不上自动降级进程内字典并告警 | `REDIS_URL` |
| 可观测 | `GET /quota/status`、`GET /quota/usage?user_id=`；`app_quota_rejected_total{reason}` 指标；SSE done 帧带 `usage` | — |

**实测**：

| 用例 | 结果 |
|---|---|
| `tests/test_quota_unit.py`（8 条：限速/日次数/token 预算/用户隔离/费用公式/重置） | 8/8，全库 39/39 |
| `demo/test_quota.py`（真实 HTTP，Redis 后端） | 首问 `tokens=166, cost=¥0.000326`，`/quota/usage` 一致 |
| 临时 `QUOTA_RPM=1` 连打两问 | 第二次 `HTTP 429`，`Retry-After=48` |
| UI | 429 时显示"⏳ 请求过于频繁…（约 N 秒后可重试）"，不再空白；正常回答脚注多一段 `166 tok · ¥0.0003` |

**边界（诚实）**：token 是字符估算，不是真实 usage；限速是自然分钟粗粒度，不是滑动窗口；配额计数在 Redis，Redis 挂了会降级成"每个副本各算各的"，属于可用性优先的取舍。

---

### 5.18 生成前节点瘦身（#P2-3，首字 2.9s → 1.1s）

**问题（trace 实测，不是猜）**：一次"延吉冷面是什么样的"的事实题，阶段耗时是

```
memory_recall 7ms → router 418ms → rag_search 287ms
→ constraint_parse 0ms → memory_filter 2685ms → budget_check 0 → timeline_plan 0 → plan_validate 0
→ 首字 3708ms
```

`memory_filter` 对任何 RAG 问题都无脑调一次 LLM 重写检索上下文，一条占掉 2.6~3.2s；而它后面的预算/时序/校验对事实题全是 0s 的空转。

**改动**（`core/agent.py`，纯规则判断，零额外延迟）：

| 改动 | 说明 |
|---|---|
| 条件边 `constraint_parse → memory_filter / answer` | 只有命中规划词（行程/安排/一日游/预算/自驾/住宿…）才走 `记忆过滤→预算→时序→校验` 重链路，否则直接进 `answer` |
| `memory_filter` 快速通道 | 即使进入该节点，只要"不是推荐/规划类问题"或"画像里没有硬约束（忌口/不能爬山/晕车/低步行强度）"，就原样透传，不调 LLM |
| 指标 | `app_memory_filter_skipped_total{reason=not_reco|no_constraint}`，可看省掉了多少次 |

**实测**（`demo/bench_first_token.py`，真实 HTTP + SSE done 帧）：

| 类型 | 样本 | 首字延迟 |
|---|---|---|
| 事实题（冷面/延边大学/地名由来） | 3 条 | 894 / 1097 / 1381 ms，**中位数 1097ms**（改造前 2900~3700ms） |
| 规划题（延吉一日游怎么安排） | 1 条 | 3744ms，链路完整保留 `memory_filter→budget→timeline→validate` |

事实题 trace 现在是 `memory_recall 6ms → router 416ms → rag_search 285ms → constraint_parse 0 → answer`，`memory_filter` 已不在链上。

**回归**：单元 39/39、集成 8/8、中断 9/9、流式冒烟 12/12、`eval/_check_graph.py` 通过（顺带修了它对 `run_graph_sync` 返回值的旧假设）。

**边界（诚实）**：省掉的是"无意义的前置 LLM 调用"，不是检索/生成本身；规划题仍要 3.7s 首字（其中 3.1s 是记忆过滤，属于业务需要）。下一个可优化点是**回答后的 `memory_extract`（0.6~1.9s）**：它在 `[DONE]` 之前跑，拖慢"回答完成"的观感，可改成异步/按需触发。

### 5.19 记忆过滤去 LLM 化 + 抽取按需触发 + Router 规则前置（#P2-4，首字 1.1s → 0.6s）

5.18 之后 trace 里剩下的可压缩项有三个，都在"生成之前"或"回答收尾"，本轮一并处理：

| 问题（trace 实测） | 改动 | 落点 |
|---|---|---|
| 规划题 `memory_filter` 仍调 LLM 重写上下文（2.6~3.2s） | 把过滤规则抽成独立模块，默认纯规则执行；需要时可 `MEMORY_FILTER_MODE=llm` 回退旧 prompt 分支 | `core/memfilter.py`（新）、`core/agent.py: memory_filter_node` |
| 事实题 `memory_extract` 在 `[DONE]` 前空跑 0.6~1.9s | 加信号词闸门：本轮没出现偏好相关词（忌口/不吃/我不能/喜欢/住哪/预算…）直接跳过，不调 LLM | `core/agent.py: memory_extract_node` |
| 事实题 Router 仍走 LLM 分类（0.3~1.3s，抖动大） | 在交通/定位/详情规则之后、LLM 兜底之前，加"知识问答/攻略"信号词规则，命中直接判 `rag` | `core/agent.py: router_node` + `_RAG_HINT_WORDS` |

**`core/memfilter.py` 的规则口径**（不依赖 LLM，全部可被单测覆盖）：

- `can_climb=False` → 剔除含山地/登山语义的行（帽儿山、琵岩山、长白山、登山、爬山…）；
- `dislike_poi_type` → 剔除命中该类型的行；
- 忌口 / 晕车 / 步行强度 / 预算 / 同行人 → 拼成 `【用户偏好约束（系统自动附加，请遵守）】` 追加到检索上下文尾部，让生成侧"看得见硬约束"；
- 返回 `(text, dropped, notes)`，`notes` 进日志与 trace，便于解释"为什么过滤掉了某行"。

**实测**（`demo/bench_first_token.py`，真实 HTTP + SSE done 帧，同一台机器、同一模型）：

| 类型 | 样本 | 改造前 | 5.18 后 | 本轮后 |
|---|---|---|---|---|
| 事实题 | 冷面 / 延边大学 / 地名由来 | 2900~3700ms | 中位 1097ms | **中位 647ms**（647 / 1092 / 326） |
| 规划题 | 延吉一日游怎么安排 | 3744ms | 3744ms | **427ms** |

规划题 trace 现在是 `memory_recall → router（规则命中也 0ms）→ rag_search ~0.3s → constraint_parse 0 → memory_filter 0.0s → budget/timeline/validate ~0 → answer 2.47s/437 字`，`memory_extract 0.0007s`。其中"延边大学在延吉哪个位置"那条仍是 1092ms，因为它走 `poi_location` 工具链调高德接口，属于工具耗时而非 LLM 空转，不在本轮优化范围。

**质量抽查（规则过滤是否真的守住约束）**：以"延吉一日游怎么安排？我腿不好，爬不了山"提问，正文 632 字，输出主动写了"您腿不好、爬不了山，那就避开琵岩山、长白山这些需要爬的点位"，全程未推荐帽儿山，且行程改为打车为主、少走路——约束被执行到了答案里，而不只是被过滤掉。

**回归**（最新代码全跑一遍）：单元 **47/47**（原 39 + 新增 `tests/test_memfilter_unit.py` 8 条）、`tests.test_api_live` 8/8、`eval/stream_smoke.py` 12/12、`demo/test_interrupt.py` 9/9、`demo/test_profile_users.py` 5/5（含 `test_quota.py` 配额分支）、`eval/_check_graph.py` 通过。

**回滚**：`MEMORY_FILTER_MODE=llm` 即回到 5.18 的过滤行为；Router 规则前置与 `memory_extract` 闸门都是"命中才走快路"，不命中自动落回原 LLM 路径，改回只需删掉对应 if 分支。

### 5.20 跨主机就绪性与 CI（#P3）

**跨主机**：代码里没有任何地方假设"PG/Redis 和 API 在同一个 compose 网络"，连接串只来自 `DATABASE_URL` / `REDIS_URL`。为了验证这一点，本轮在 API 容器内**改用容器 IP 直连**（`172.18.0.4:5432` / `172.18.0.5:6379`，完全绕开 compose 的 `postgres` / `geo-agent-redis` 这类 DNS 名）：

```
PG_MSGS 566          # messages 表可读，说明业务库读路径不依赖 DNS
REDIS_PING True      # 配额计数后端可连
REDIS_KEYS 27        # geo:quota:* 键存在，说明限流键也在同一个外部 Redis 上
```

迁到真实多机时只需要三步，代码零改动：

1. 远端起 PG/Redis（PG 需 `pgvector` 不必要，普通 15+ 即可；Redis 建议开 `maxmemory-policy=noeviction`，否则配额键会被淘汰导致限流失效）；
2. `.env` 里把 `DATABASE_URL` / `REDIS_URL` 换成远端地址（含密码、端口），`CHECKPOINTER_BACKEND=postgres`、`STATE_BACKEND=postgres`、`STATE_LOCK_BACKEND=postgres` 保持不变；
3. 放通端口与防火墙白名单，多个 API 副本共用同一组 URL 即可横向扩。

**未做（诚实）**：手上只有一台 Windows 主机，没有第二台机器，所以"两台物理机 + 远端 PG"的联调没做，上面的 IP 直连是等价性最强的本地证据；`docker-compose.yml` 里 PG/Redis 仍绑 `127.0.0.1`（单机演示更安全），跨主机时要改发布地址或走 host 网络。

**CI**：新增 `.github/workflows/ci.yml`，push / PR 都触发，只做两件事——`compileall` 语法编译全仓、跑 `tests.test_memfilter_unit` + `tests.test_quota_unit`。这两个用例是纯规则与纯内存计数，**零第三方依赖**：用一个空 venv（没装 torch / chromadb / langgraph）实测 `Ran 16 tests in 0.002s OK`，`compileall` 也通过，所以 CI 不需要缓存模型、不会因为 pypi 慢而红。

**为什么要单独挑这两个文件跑**：其余单元测试 import 了 `core.rag` / `core.agent`，会连带加载 `sentence-transformers`、`torch`，在 GitHub runner 上装一次要几分钟且不稳；把"可离线的逻辑"与"要模型的重活"分开，CI 才能稳定当门禁。要模型的那部分仍在本地 Docker 里跑完整回归（第 6 节命令）。

---

## 6. 评测与测试命令
> 约定：以下 `docker cp` / `docker exec` 命令在宿主机 PowerShell、`<project-root>` 下执行；容器名以 `docker compose ps` 为准（当前为 `yanji_agent_api`、`yanji_agent`）。脚本若由并行代理产出，文件名与参数以 `eval/`、`demo/` 实际文件为准。

### 6.1 评测脚本（`eval/`）

| 脚本 | 状态 | 运行方式 |
|---|---|---|
| `eval/eval_rag.py` | 已存在 | 宿主 `.venv` 或容器内运行（见下） |
| `eval/eval_retrieval_compare.py` | 已存在（B 产出） | 容器内 `eval_bench/` 运行，对比基础检索 vs MultiQuery+RRF |
| `eval/eval_coref_compare.py` | 已存在（B 产出） | 容器内 `eval_bench/` 运行，对比指代消解前后 |
| `eval/eval_review.py` | 已存在（B 产出） | 容器内运行，`--backend-mode legacy_memory_two_phase` 或 `interrupt_checkpoint` |
| `eval/metrics_smoke.py` | 【#25 新增】已跑通 | 容器内运行，校验 `/metrics` 与 `/metrics/summary`（6 个断言） |
| `eval/citations_smoke.py` | 【#P1 新增】已跑通 | 容器内运行，校验 `/rag/preview` 引用结构 + `/chat` SSE 的 citations 帧（7 个断言，`eval/citations_smoke.json`） |
| `eval/stream_smoke.py` | 【#T1/#T2/#T3 新增】已跑通 | 容器内运行，一次 `/chat` 校验真流式（多帧增量+帧合并区间/首字/引用先到）、`/trace/{id}` 阶段、`/memory/profile` 召回、`/metrics` 首字指标（12 个断言，`eval/stream_smoke.json`） |
| `demo/test_profile_users.py` | 【#P1 新增】已跑通 | 容器内经 HTTP 验证 alice/bob/default 三用户画像隔离与重置（5 个断言） |
| `demo/test_multi_instance.py` | 【#P1 新增】已跑通 | 容器内验证 A 实例中断 → B 实例续跑（3 个断言，依赖 PG checkpoint 与双实例） |
| `eval/verification_20261218.json` | 【#25 新增】验收汇总 | 汇总 #23/#24/#25 全部证据与代码指纹，配套 `docs/验收报告_20261218.md` |

`eval_rag.py` 宿主运行（推荐，脚本默认复用宿主 `.venv` 与本地数据）：

```powershell
# 全量评测 + 可选 RAGAS（需要 LLM 评判额度）
.\.venv\Scripts\python.exe eval\eval_rag.py

# 只测前 10 条（调试）
.\.venv\Scripts\python.exe eval\eval_rag.py --limit 10

# 只跑本地实体 Recall@5，不调用 LLM 评判
.\.venv\Scripts\python.exe eval\eval_rag.py --skip-ragas
```

在容器内复现（需注意：脚本内 `os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")`，而 compose 注入的是 `RustBindingsAPI`；且容器内模型缓存与向量库已挂载，建议先 `docker cp` 脚本与数据集再执行，结果以实际环境为准）：

```powershell
docker cp eval\eval_rag.py yanji_agent_api:/tmp/eval_rag.py
docker cp eval\eval_dataset.json yanji_agent_api:/tmp/eval_dataset.json
docker exec -w /app yanji_agent_api python /tmp/eval_rag.py --skip-ragas
```

> 版本口径备注（如实记录，不替脚本下结论）：`eval_rag.py` 注释称本机 `chromadb` 1.5.9 的 Rust 绑定段错误、已降到 1.4.1（SegmentAPI）；而 `docker-compose.yml` 在容器内固定 `CHROMA_API_IMPL=chromadb.api.rust.RustBindingsAPI`（镜像内 chromadb 1.5.9）。两套环境的后端与版本差异在复现评测时需分别确认。

**检索对比 / 指代消解对比 / 审核批量评测（脚本由评测代理 B 产出，2026-12-17 已在 `eval/` 目录；`eval/` 未挂载进容器，按脚本头部说明 `docker cp` 到 `/app/eval_bench` 后运行）：**

```powershell
# 1) 把整个 eval 目录拷入容器（脚本默认在 /app/eval_bench 下找数据集与输出）
docker cp <project-root>\eval yanji_agent_api:/app/eval_bench

# 2) 检索对比（直接 import core.rag 复用生产检索器，不经 HTTP /chat）
docker exec -w /app yanji_agent_api python eval_bench/eval_retrieval_compare.py

# 3) 指代消解对比（core.rewrite.rewrite_query；可选 --chat-limit N 走 /chat 辅助指标）
docker exec -w /app yanji_agent_api python eval_bench/eval_coref_compare.py

# 4) 人工审核专项批量评测（旧内存两阶段模式；interrupt 接线后换 --backend-mode interrupt_checkpoint）
docker exec -w /app yanji_agent_api python eval_bench/eval_review.py --base-url http://localhost:8000 --timeout 240 --backend-mode legacy_memory_two_phase

# 5) 结果 JSON 拷回宿主（脚本输出路径以其 argparse 默认值为准）
docker cp yanji_agent_api:/app/eval_bench/eval_retrieval_compare.json <project-root>\eval\eval_retrieval_compare.json
docker cp yanji_agent_api:/app/eval_bench/eval_coref_compare.json <project-root>\eval\eval_coref_compare.json
```

> 说明：`eval_review.py` 头部文档标注数据集路径为 `eval_bench/review_dataset.json`、结果写 `eval_bench/eval_review_metrics.json`；若实际运行报路径缺失，按脚本 `argparse` 参数与 `eval/` 实际文件名调整 `docker cp` 与命令参数。本代理未执行上述 B 脚本，运行结果以实际输出为准（待联调/待验证）。`eval/` 目录已有的 `eval_retrieval_compare.json`（9:47）、`eval_coref_compare.json`（10:10）为并行代理产出的历史报告，可直接查阅。

### 6.2 端到端测试（`demo/`，compose 已挂载 `/app/demo`）

> `docker-compose.yml` 已挂载 `./demo:/app/demo`，脚本可直接 `docker exec -w /app yanji_agent_api python /app/demo/<脚本>` 运行；下列 `docker cp` 写法作为未挂载时的备选。本代理未执行本节测试脚本，断言与通过情况以实际运行为准（待联调/待验证）。

**人工审核两阶段测试（`demo/test_review.py`，已存在）：**

```powershell
# 方式一（推荐，已挂载）
docker exec -w /app yanji_agent_api python /app/demo/test_review.py "帮我规划从延吉到长春的自驾路线"
# 方式二（未挂载时备选）
docker cp <project-root>\demo\test_review.py yanji_agent_api:/tmp/test_review.py
docker exec -w /app yanji_agent_api python /tmp/test_review.py "帮我规划从延吉到长春的自驾路线"
```

预期：第一阶段命中长途自驾审核，打印 `review_id` 与 review 卡片；第二阶段 `approved=True` 输出路线回答；随后重新触发审核并以 `approved=False` 输出取消/替代交通话术。脚本超时 240 秒，消费 SSE `data:` 帧并跳过 `heartbeat`。

**多轮指代消解测试（`demo/test_coref.py`，已存在）：**

```powershell
# 方式一（推荐，已挂载）
docker exec -w /app yanji_agent_api python /app/demo/test_coref.py
# 方式二（未挂载时备选）
docker cp <project-root>\demo\test_coref.py yanji_agent_api:/tmp/test_coref.py
docker exec yanji_agent_api python /tmp/test_coref.py
```

预期：第 1 轮「服务大楼的冷面在哪里？」返回地点与地图；第 2 轮「那他的人均多少钱？」携带第 1 轮 history，后端把「他」改写为「服务大楼的冷面」并返回人均相关回答（超时 180 秒）。

**真中断恢复测试（`demo/test_interrupt.py`，A 产出；compose 已挂载 `./demo:/app/demo`，可直接运行）：**

```powershell
# 完整 a/b/c：a 自驾>3h 触发 review 事件；b approved=true 断点续跑；c approved=false 取消
docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py run

# 仅第一阶段并把待审信息落盘（用于“重启后恢复”证据链，写入 /app/state/interrupt_pending.json）
docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py keep-pending

# 宿主 docker restart yanji_agent_api 之后，用持久化 pending review 断点续跑
# 参数：resume <review_id> <session_id> <approved:true|false>
docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py resume <review_id> <session_id> approved:true
```

> 脚本逐步打印 `[PASS]/[FAIL]`，结尾汇总，任一 FAIL 退出码 1；`resume_source` 取值 `interrupt`（真中断恢复）/ `memory_ttl`（旧内存降级）/ `memory_fallback_miss`（两条路径均未命中，应判 FAIL 排查）。本代理未执行该脚本，断言结果待联调/待验证。

**状态持久化 / 记忆 / 视觉自测（`demo/test_persistence.py`，A 产出）：**

```powershell
# 1) 写入会话/消息/待审/审计，打印重启前证据
docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py write
# 2) 宿主执行 docker restart yanji_agent_api 后，重启后比对（脚本不自行 restart）
docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py verify
# 3) #13 多轮偏好 + /memory 接口 + 重置清理
docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py memory
# 4) #14 能力探测 + vision_unavailable 事件
docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py vision
# 5) 顺序执行 write -> 提示重启 -> verify
docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py all
```

> 脚本直连容器内 `http://localhost:8000`，并 `from core import store` 直连真实 SQLite 库；`write` 与 `verify` 之间需要人工 `docker restart yanji_agent_api`。本代理未执行，结果待联调/待验证。

### 6.3 后端接口快速自检

```powershell
# 容器内健康检查
docker exec yanji_agent_api curl -f http://localhost:8000/docs

# 容器内直接发一次 SSE 对话（示例，PowerShell 下注意引号转义）
docker exec yanji_agent_api python -c "import requests,json; r=requests.post('http://127.0.0.1:8000/chat',json={'session_id':'smoke','query':'延吉在哪？','user_memory':{},'history':[]},stream=True,timeout=120); [print(l.decode('utf-8')) for l in r.iter_lines() if l.startswith(b'data: ')]"

# 能力探测 / 记忆 / 审核队列与审计（容器内只读 GET）
docker exec yanji_agent_api curl -s http://localhost:8000/config/capabilities
docker exec yanji_agent_api curl -s http://localhost:8000/memory
docker exec yanji_agent_api curl -s http://localhost:8000/reviews/pending
docker exec yanji_agent_api curl -s http://localhost:8000/reviews/audit
```

> 后端路由（2026-12-18 核对 `fastapi_server.py`）：`POST /chat`、`GET /config/capabilities`、`GET /sessions/{session_id}/messages`、`GET /reviews/pending`、`GET /reviews/audit`、`GET /memory`、`POST /memory/reset`、`GET /rag/preview`、`GET /trace/{trace_id}`、`GET /traces/recent`、`GET /memory/profile`、`POST /memory/profile/reset`、`GET /metrics`、`GET /metrics/summary`。

```powershell
# 看某次请求的阶段拆解（trace_id 从 /chat 的 done 帧或响应头 X-Trace-ID 拿）
docker exec yanji_agent_api curl -s http://localhost:8000/trace/tr_xxxxxxxxxxxxxxxx
docker exec yanji_agent_api curl -s "http://localhost:8000/traces/recent?limit=5"

# 跨会话画像 + 按问题召回（q 可选）
docker exec yanji_agent_api curl -s "http://localhost:8000/memory/profile?q=%E5%BB%B6%E5%90%89%E7%BE%8E%E9%A3%9F"
```

### 6.4 自动化回归（`tests/`，一条命令）

散落的冒烟脚本已收进 `tests/`，用标准库 `unittest` 写（pytest 也能直接跑，无需额外装包）：

| 文件 | 类型 | 覆盖点 |
|---|---|---|
| `tests/test_metrics_unit.py` | 单元 | 业务计数累加、HTTP 观测、recent 上限、Prometheus 文本格式 |
| `tests/test_store_expiry_unit.py` | 单元 | 待审过期过滤（过期待审不出现在列表）、会话过滤、已决不再返回、读过滤不改写库 |
| `tests/test_obs_unit.py` | 单元 | trace_id 生成/登记/阶段记录/结束、`traced_node` 计时、未知 id 返回 None、recent 倒序 |
| `tests/test_memory_unit.py` | 单元 | 相关偏好召回（吃/景点/预算/同行人）、无约束值不注入、空输入、画像 store 往返（临时库） |
| `tests/test_streaming_unit.py` | 单元 | 无 sink 时静默降级、token/event 投递、sink 异常不外抛、空 token 不发 |
| `tests/test_profile_user_unit.py` | 单元 | 【#P1 新增】user_id 归一化、两用户画像隔离、清空互不影响、list_memory_users、非 default 用户不回退 memory.json |
| `tests/test_api_live.py` | 集成 | 能力位、`/metrics`、`/metrics/summary`、`/reviews/pending` 无过期泄漏、`/reviews/audit`、`/rag/preview` 引用结构、`/memory/profile` 结构、**`/chat` 真流式 + `/trace` 阶段** |
| `tests/run_all.ps1` | 编排 | 阶段一宿主单元 + 阶段二容器内集成，退出码 0/1 可直接当发布卡点 |

```powershell
# 一次跑完（推荐）
powershell -ExecutionPolicy Bypass -File .\tests\run_all.ps1

# 只跑单元（不需要 Docker、不连库、不调模型，约 0.2s）
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*_unit.py" -t . -v

# 只跑在线集成（api 容器内）
docker exec -w /app yanji_agent_api python -m unittest tests.test_api_live -v
```

> 在线集成组在 API 不可达时整体 `skip`（不算失败），所以 `run_all.ps1` 在没有启动容器时也不会误报红灯。

---

## 7. 现场演示流程（8501 页面）

> 完整逐字脚本见 `demo/演示脚本.md`（含开场话术、检查清单、备用问题库、故障速查与彩排记录）。以下为流程索引。

1. **启动与检查**：双击 `demo\启动演示.bat` 或 `docker compose up -d`；确认 `http://localhost:8501/_stcore/health` 返回 `ok`，`docker compose ps` 两服务均 healthy；开场前双击 `demo\重置演示记忆.bat` 清空记忆。
2. **地点定位 + 地图**：问「延边大学在哪？」，预期回答地址并在右侧地图打点、附高德链接。
3. **RAG 美食问答**：问「延吉有什么必吃美食？」，预期基于 Chroma 知识库回答冷面、烤肉、石锅拌饭、米肠等。
4. **行程规划 + 工具**：问「帮我规划一个延吉 2 天 1 晚行程，预算 1000 元左右，带老人，不要太赶」，预期分天行程并把同行人/节奏/预算写入 `memory.json`。
5. **天气 + 多轮记忆**：问天气与穿搭，再追问「我不吃辣，刚才的行程里有什么要调整的？」，预期记忆注入与忌口调整。
6. **人工审核确认/取消闭环（已实现）**：在页面或 `demo/test_review.py` 中发起「帮我规划从延吉到长春的自驾路线」，预期出现审核卡片（时长 >3 小时）；点「确认继续」走路线回答，点「取消」走替代交通话术。审核暂存 TTL 600 秒，过期需重新提问。
7. **记忆查看与重置**：打开 `<project-root>\memory.json` 查看 `companion`、`physical`、`preference`、`budget`；演示后双击 `demo\重置演示记忆.bat` 恢复默认（自动备份）。
8. **浏览器语音输入与播报（组件已产出，待联调/待验证）**：`web_ui.py` 已接入 `core/web_components/voice_input` 自定义组件，侧边栏开启语音开关后可麦克风输入（`fill` 填入 / `send` 直接发送两种模式）；浏览器麦克风授权与播报效果未实测，按 `demo/演示脚本.md` 第十一章步骤验证。
9. **可选视觉模型配置（代码已产出，待联调/待验证）**：`.env.example` 已提供 `VISION_MODEL` / `VISION_API_KEY` / `VISION_BASE_URL` 占位键，前端支持图片上传，后端 `core/vision.py` 走 OpenAI 兼容多模态；配置与端到端效果未实测，按 `demo/演示脚本.md` 第十二章验证。

---

## 8. 常见问题与回滚

### 8.1 常见问题

| 现象 | 排查/处理 |
|---|---|
| 浏览器打不开 8501 | 等 `docker compose ps` 中 `yanji_agent` 为 healthy；刷新页面；查 `docker compose logs --tail 80 geo-agent` |
| 后端反复重启 | `docker compose logs --tail 80 api`；常见为 `.env` 密钥失效、Chroma 后端配置问题（compose 已固定 `RustBindingsAPI`）、模型缓存未挂载 |
| 回答一直转圈 | 先查网络与 DeepSeek 额度；再看 api 日志是否超时；外部 API 波动时切换提前截图/录屏兜底 |
| 地图空白 | 点回答中的高德链接兜底；检查 `AMAP_KEY` 与网络；地图组件需联网 |
| 记忆不生效 | 确认开场前执行过 `demo\重置演示记忆.bat`；查看 `memory.json` 字段；「新建对话」不清记忆；问题中明确说出偏好 |
| 审核卡片过期 | 旧内存路径 TTL 600 秒、容器重启即丢失，重新发起提问获取新 `review_id`；`core/agent.py` 已接入 interrupt + SqliteSaver 断点（`/app/state/checkpoints.db`），重启恢复以 `demo/test_interrupt.py` 联调结果为准（待验证） |
| 改了代码不生效 | `core/`、`web_ui.py`、`fastapi_server.py` 改动需 `docker compose restart`；改 `.env` 需 `docker compose up -d`；改依赖/构建文件才需 `--build` |
| 镜像体积过大 | 见 `镜像精简报告.md` 与 `Dockerfile.optimized` / `requirements.slim.txt`（#12 候选，未替换原镜像） |

### 8.2 回滚路径

- **代码与配置**：原始文件均未被精简代理改动；`backup\20261217-013154\` 为只读完整快照，可按需对照恢复（恢复前先备份当前文件）。
- **镜像**：原镜像 `yanji-geo-agent:latest`（实测 DISK 10.6GB / CONTENT 3.51GB）保留且仍被运行容器使用；slim 候选 `yanji-geo-agent:slim-candidate`（ID `ca07b57c7b61`）已构建成功，实测 DISK 3GB / CONTENT 641MB（`image inspect` 字节口径约为现状 28.2%），但未替换运行容器。切换需用户明确决策后改 compose `image:` 或重新 `docker compose build` 并 `up -d`，当前未执行。
- **容器与数据**：`docker compose stop` 仅停止容器；任何时候不要执行 `docker compose down -v`（会删除挂载数据）。`model_cache/`、`chroma_db_final/`、`data/`、`memory.json` 均为宿主目录/文件，删除前务必先备份。
- **记忆**：`demo\重置演示记忆.bat` 会先把当前 `memory.json` 备份为 `memory.json.bak-时间戳`，可从备份恢复。

---

## 9. 已知局限与待办

> **2026-12-18 生产化路线图已落地**：多 worker（gunicorn+uvloop）、PROD_MODE 强制鉴权+admin 分级、Redis 语义缓存、trace 落 JSONL+JSON 日志+OTel 可选导出、发布 manifest、内容安全+边境表述白名单——逐项状态与边界见 `docs/本轮改动_20261218_生产化路线图落地.md`；生产启动用 `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d api`。

1. **外部 API 依赖**：DeepSeek、高德、和风天气均需联网与有效 Key；断网时 RAG/天气/地图/路线能力降级，需准备截图/录屏兜底。
2. **审核双路径并存（主路径已验证）**：旧内存 `_PENDING_REVIEWS`（TTL 600 秒、重启丢失）作为降级路径保留；`interrupt()` + `SqliteSaver` 真中断路径已于 2026-12-18 完成「落盘 → 重启 → 确认/取消续跑」全链路验证（两分支各 4/4 PASS，`resume_source=interrupt`）。
3. **镜像缺包风险（2026-12-18 已闭环）**：`latest` 镜像已通过 `Dockerfile.depfix` 把 `langgraph-checkpoint-sqlite==3.1.3` 烘进镜像（新 ID `024e41a296cb`），容器重建/重启后 `interrupt_enabled` 直接为 `true`，无需再跑补装脚本；`ensure-runtime-deps.ps1` 降级为应急兜底。整包干净重建 2026-12-18 第二轮已启动（`yanji-geo-agent:clean-rebuild`，网络实测 ~4.8MB/s）。
4. **记忆并发写（2026-12-18 已修复文件级风险）**：`memory.json` 读写已加进程内线程锁 + 临时文件原子替换（`core/tools.py`），并发请求下不再出现半份 JSON / 写坏文件（单测 `tests/test_memory_io_unit.py` 4 条，宿主回归 51/51）。仍保留的两个已知口径：① 跨会话画像落 store 后仍是"整份覆盖写"，多浏览器/多 persona 同时演示会互相覆盖，演示前建议 `POST /memory/profile/reset` 或只开一个窗口；② 锁是进程内的，多进程部署（`uvicorn --workers N`）需外部文件锁，当前单进程部署不受影响。
5. **过期待审（2026-12-18 已改为查询层过滤）**：`/reviews/pending` 不再返回 `expires_at <= now` 的记录，`store.list_pending_reviews()` 已在 SQLite / Postgres 两条链路加过滤；物理行仍是 `pending`，清库仍由 `deploy\cleanup-state.ps1 -Apply` 负责（读过滤与清扫互不依赖）。
6. **Chroma 版本/后端口径差异**：容器内 chromadb 1.5.9 + `RustBindingsAPI`；`eval/eval_rag.py` 注释记录宿主环境曾因 Rust 绑定段错误降级 1.4.1 + SegmentAPI；复现评测时需分别核对。
7. **slim 候选镜像已构建成功，但仅完成冒烟级验证**：#12 共三次构建——① buildx activity 目录写权限被拒（`Access is denied`，用 `$env:BUILDX_CONFIG="$env:TEMP\geo-slim-buildx"` 绕过）；② runtime apt 清华源 403（改用阿里云源）；③ 成功（exit 0），产出 `yanji-geo-agent:slim-candidate`，实测 DISK 10.6GB→3GB、CONTENT 3.51GB→641MB，候选容器 `/root/.local` 6.5G→2.0G、`torch 2.14.1+cpu`（`cuda=False`）、无 nvidia/triton 目录，`import fastapi,streamlit,langgraph,chromadb,sentence_transformers` 与 `langgraph.checkpoint.sqlite` 冒烟通过、5 个运行时 py 文件编译通过。**未做端到端回归**（未启动服务、未挂载真实 `chroma_db_final`/`model_cache` 跑 RAG 与 SSE 审核），切换前需灰度；完整命令输出与偏差说明见 `镜像精简报告.md` 第 7、8 节。
8. **语音与视觉代码已产出、端到端待验证**：语音组件 `core/web_components/voice_input` 与前端开关已在 `web_ui.py` 落地，视觉 `core/vision.py` + `VISION_*` 环境键 + `vision_unavailable` 降级事件已在 `fastapi_server.py` 落地；浏览器麦克风/播报、多模态问答与 Key 配置效果均未实测，仍标「待联调/待验证」。
9. **蓝绿发布不是零停机**：候选栈验证后需重建正式容器，8501 有 15–35 秒不可用（实测 35s / 回滚 32s）；真零停机需前置 Nginx 做上游切换。
10. **Docker 数据仍在 C 盘**：`~\AppData\Local\Docker\wsl\disk\docker_data.vhdx` 约 30.2GB，尚未迁到 D 盘；迁移需在 Docker Desktop 设置里改 Disk image location（会停容器，建议避开演示时段）。
11. **模型首次下载**：`./model_cache` 为空时首次启动经 hf-mirror 下载 BGE 模型，耗时取决于网络；下载完成后离线可用。
12. **首字延迟（2026-12-18 已压到 0.6s，结论更新）**：5.18 瘦身（条件边 + `memory_filter` 快速通道）后事实题中位 1.1s；本轮再叠加「记忆过滤去 LLM 化 + `memory_extract` 按需触发 + Router 知识问答规则前置」后，事实题中位 **647ms**、规划题 **427ms**（`demo/bench_first_token.py` 实测）。剩下的耗时主要在生成本身（`llm:answer` ~2.5s/400+ 字）与 `poi_location` 工具链（~1s 高德往返），不属于空转。
13. **trace 只留内存最近 100 条**：`/trace/{id}` 重启即失效、跨实例不共享；要长期留存需把 trace 落库（当前刻意不做，避免写放大）。

---

## 10. 附：#12 镜像精简候选（快速索引）

| 文件 | 作用 |
|---|---|
| `镜像精简报告.md` | 10.6GB 构成实测（`docker history`/`du`/`pip list`/`docker system df`）、import 审计、优化措施、三次构建记录（第三次成功）、实测体积对比（10.6GB→3GB / 3.51GB→641MB）、风险与回滚、待决策项 |
| `Dockerfile.optimized` | 多阶段保留；关键为 CPU 版 `torch==2.14.1+cpu`（CPU index + 阿里云回退）、builder `--no-cache-dir/--timeout`、runtime 仅装 `libgomp1 curl`、保留 `--user` 拷贝模式；逐处注释优化与回滚 |
| `.dockerignore.optimized` | 在原排除基础上增加 `backup/`、`state/`、`eval/`、`demo/`、`core/chroma_db*`、`data/chroma_db_csv` 等；不排除运行时 `core/*.py`、`web_ui.py`、`fastapi_server.py`、`memory.json` |
| `requirements.slim.txt` | 逐行注释保留/移除理由；保留全部运行必需包，torch 固定 CPU 策略，传递依赖不重复声明，新增 `langgraph-checkpoint-sqlite` |

> 红线声明：本次精简未修改原始 `Dockerfile`、`.dockerignore`、`requirements.txt`、`docker-compose.yml`，未停止或替换运行中的 `yanji_agent` / `yanji_agent_api`，未执行 `docker compose down -v`，未修改 `.env`。

---

# 🎙️ 语音输入 + 🖼️ 图片识图（2026-12-22 新增）

## 图片识图（默认 Qwen3-VL-32B-Instruct，硅基流动）

- `.env` 三要素：`VISION_MODEL` / `VISION_API_KEY` / `VISION_BASE_URL`（配置即启用，重启 api 生效）；
- 前端侧边栏出现「🖼️ 图片提问」上传区（PNG/JPG/JPEG/WebP），图片随问题一起发给 `/chat`；
- 后端 `core/vision.py` 调远端视觉模型提取图片要点（景点/菜单/标识/价格/营业时间），结论并入用户 query 后走 LangGraph 主流程；未配置时自动降级纯文本并 SSE 推送 `vision_unavailable` 友好提示。

## 语音输入（两种识别方式可切换）

- **浏览器原生**（默认）：`core/web_components/voice_input/` 组件，走浏览器 Web Speech API，**Edge 稳定**；Chrome 在大陆基本不可用；
- **服务端识别**（新增，任意浏览器可用）：侧边栏「识别方式」选「服务端识别」，前端 `st.audio_input` 录音 → `POST /asr/transcribe` → 硅基流动 `FunAudioLLM/SenseVoiceSmall`（免费）转写；配置 `ASR_API_KEY`（留空自动复用 `VISION_API_KEY`）即启用；
- 识别结果按「填入输入框 / 直接发送」策略消费，与原生方式一致。

## 配置示例（硅基流动，一个 key 同时点亮两项）

```env
VISION_MODEL=Qwen/Qwen3-VL-32B-Instruct
VISION_BASE_URL=https://api.siliconflow.cn/v1
VISION_API_KEY=pk-xxxxxxxx
ASR_MODEL=FunAudioLLM/SenseVoiceSmall
ASR_BASE_URL=https://api.siliconflow.cn/v1
# 留空则复用 VISION_API_KEY
ASR_API_KEY=
```

> 注意：`docker-compose.yml` 已把 `.env` 挂载进容器（`:ro`），改配置后 `docker compose restart api geo-agent` 即生效，无需重建镜像。

## 🌐 豆包风格 Web 前端（2026-12-22 新增，http://localhost:8000）

- 传统前端（原生 HTML/CSS/JS，无框架），由 FastAPI 静态托管，**与 API 同端口同源**，浏览器打开 `http://localhost:8000` 即用；
- 顶部功能胶囊：💬 对话 / 🖼️ 图片识图 / 🎙️ 录音转写 / 🍜 美食 / 🗓️ 行程 / ☀️ 天气 快捷入口；
- 底部输入条（豆包交互）：📷 拍照识图（客户端压缩到 1280px JPEG）｜**按住说话**（MediaRecorder 录音 → 浏览器端统一转 16kHz WAV → `POST /asr/transcribe`，松手自动识别发送，上滑取消）｜⌨️ 语音/键盘一键切换｜＋ 更多菜单（上传图片/新对话/清空）；
- 完整兼容后端 SSE 协议：token 流式渲染、引用（依据可展开）、人工审核卡（长途自驾 确认/换方案）、地图链接 chip、trace/首字延迟/用量角标、429 配额提示、vision 异常 toast 降级；
- 会话持久化到 localStorage，刷新不丢对话；移动端/桌面端自适应（max-width 760px 居中）；
- 原 Streamlit 前端（:8501）保留，两套并存。
