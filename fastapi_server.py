import os
import json
import asyncio
import time
import uuid
import copy
import shutil
import hmac
from datetime import datetime
from fastapi import FastAPI, Query, Request, Depends, HTTPException, File, UploadFile
from fastapi.responses import StreamingResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel
from pathlib import Path
from dotenv import load_dotenv
from typing import AsyncGenerator, Optional

# 加载环境变量
BASE_DIR = Path(__file__).parent
env_path = BASE_DIR / ".env"
load_dotenv(dotenv_path=env_path, override=True)

# #11：graph 与 checkpointer 能力标志（INTERRUPT_ENABLED 由 core.agent 按依赖/初始化结果给出）
from core.agent import graph, get_graph_config, INTERRUPT_ENABLED
from core.tools import load_memory, save_memory, MEMORY_PATH, DEFAULT_MEMORY
# 新增：多轮指代消解/问题改写（core/rewrite.py），进图前把“那他的人均多少钱”补全为独立问题
from core.rewrite import rewrite_query
# #10 状态持久化（纯 stdlib sqlite3；DB 不可用时内部降级内存，绝不阻断主链路）
# #23 存储分布式化：经工厂 get_store() 取后端实例并绑定到本模块的 store 名字，
# 下方所有 store.xxx(...) 调用点无需改动。默认 STATE_BACKEND=sqlite 返回 SQLiteStore
# （方法委托 core.store 模块级函数，行为与旧版逐字节一致）；STATE_BACKEND=postgres 且
# psycopg/连接就绪时返回 PostgresStore，缺依赖/连不上时工厂自动回退 sqlite（不阻断启动）。
from core import store as _store_module
store = _store_module.get_store()
# #14 视觉可选后端（零重型依赖；未配置 VISION_MODEL 时 vision_enabled=False）
from core import vision
# #14-voice 服务端语音识别可选后端（未配置 ASR_API_KEY 时 asr_enabled=False，
# 前端仍可用浏览器原生 Web Speech API；配置后 Chrome 等任意浏览器均可语音提问）
from core import asr
# #25 简易指标/可观测（纯标准库，进程内聚合，GET /metrics 导出 Prometheus 文本格式）
from core import metrics
# #T1 trace / #T2 流式 / #T3 跨会话记忆
from core import obs
from core import streaming
from core import memory as memory_mod
# #P2 限流/日配额/成本核算（Redis 优先，缺 Redis 自动降级进程内）
from core import quota
# #生产化：语义缓存（路线图第 6 项）与内容安全审查（第 10 项）
from core import semcache
from core import safety
import queue

app = FastAPI(title="延吉文旅Agent后端")


# ======================================================================
# #25 可观测：HTTP 中间件（旁路统计，不改任何路由行为）
# ----------------------------------------------------------------------
# route 取路由模板（如 /sessions/{session_id}/messages），避免把 session_id
# 这类高基数值写进标签；/metrics 自身不计数，避免抓取动作制造噪声。
# 流式接口（/chat）只统计到“响应头已返回”的耗时，不含 SSE 输出时长，
# 真实生成耗时看在 app_chat_requests_total 与日志里的图执行时间。
# ======================================================================
@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    # #T1 trace_id：前端可透传 X-Trace-ID（便于端到端串联），否则服务端生成；
    # 通过 ContextVar 绑定到当前请求上下文，响应头回写，SSE done 帧也会带一份。
    incoming = (request.headers.get("x-trace-id") or "").strip()
    trace_id = incoming if 0 < len(incoming) <= 64 else obs.new_trace_id()
    token = obs.set_trace_id(trace_id)
    # 挂在 request.state 上：流式响应体是在中间件 context 复位之后才执行的，
    # 生成器里拿不到 ContextVar，只能从 endpoint 显式把 id 传进去。
    try:
        request.state.trace_id = trace_id
    except Exception:  # noqa: BLE001
        pass
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        try:
            response.headers["X-Trace-ID"] = trace_id
        except Exception:  # noqa: BLE001  流式响应已开始发送时可能无法改头，忽略
            pass
        return response
    finally:
        try:
            path = request.url.path
            if path != "/metrics":
                route_obj = request.scope.get("route")
                route = getattr(route_obj, "path", None) or path
                metrics.observe_http(route, status_code, time.perf_counter() - start)
        except Exception:  # noqa: BLE001  统计失败绝不影响请求
            pass
        finally:
            obs.reset_trace_id(token)


# ======================================================================
# #23 可选鉴权（默认关闭：AUTH_ENABLED=false 时 _protected_deps() 返回空列表，
# 路由不挂载任何依赖，请求处理与旧版逐字节一致，不新增任何拦截）
# ----------------------------------------------------------------------
# 启用方式（.env，只改模板 .env.example，不改 .env）：
#   AUTH_ENABLED=true
#   静态单用户 token：AUTH_TOKEN=<长随机串>（Bearer 校验，单用户可审全部 review_id）
#   或 JWT 模式：AUTH_JWT_SECRET=<长随机串>（HS256；claims 需含 sub 与 scopes 列表，
#               scopes 支持 "*" / "reviews:all" / 具体 review_id；/chat 续跑/确认时
#               校验 review_id 是否在该用户可审集合内，防止拿到 review_id 越权确认）
# 401（缺失/无效/过期 token）与 403（review_id 越权）均返回结构化 JSON：
#   {"detail": {"code": "...", "message": "..."}}
# 保护范围（路由级依赖，仅在 AUTH_ENABLED=true 时挂载）：
#   POST /chat（interrupt/resume 与审核确认的唯一载体）、GET /reviews/pending、
#   GET /reviews/audit、GET /memory、GET /sessions/{id}/messages、POST /memory/reset。
# /docs、/openapi.json、/config/capabilities 保持公开（前端探测/健康检查需要）。
# ======================================================================
AUTH_ENABLED = os.getenv("AUTH_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
AUTH_TOKEN = os.getenv("AUTH_TOKEN", "").strip()
AUTH_JWT_SECRET = os.getenv("AUTH_JWT_SECRET", "").strip()
AUTH_JWT_ALGORITHM = (os.getenv("AUTH_JWT_ALGORITHM", "HS256") or "HS256").strip()

# #生产化（路线图第 4 项）：PROD_MODE=true 时鉴权强制开启 + 凭据必填，fail-closed。
# 演示环境不设 PROD_MODE，行为与旧版完全一致（AUTH_ENABLED 默认 false）。
PROD_MODE = os.getenv("PROD_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
if PROD_MODE:
    AUTH_ENABLED = True  # 生产模式鉴权不可关闭
    if not (AUTH_TOKEN or AUTH_JWT_SECRET):
        # 启动即失败，避免"以为有鉴权其实在裸奔"的假安全状态
        raise RuntimeError(
            "[PROD_MODE] 生产模式要求 AUTH_TOKEN 或 AUTH_JWT_SECRET 至少配置一个，"
            "否则拒绝启动（fail-closed）。演示环境请勿设置 PROD_MODE=true。")

# 分级权限（路线图"审批评级"）：管理端点（清空画像/全局记忆）要求 admin scope。
# JWT scopes 含 "admin:*" 或 "*" 才放行；静态 token 模式 scopes=["*"]（单管理员模式）。
ADMIN_SCOPES = ("admin:*", "*")


async def _admin_dependency(request: Request):
    """管理端点依赖：先复用常规鉴权（401 语义不变），再做 admin 级 scope 分级（403）。"""
    auth = await _auth_dependency(request)
    scopes = set(auth.get("scopes") or [])
    if not (scopes & set(ADMIN_SCOPES)):
        raise _auth_http_error(403, "admin_forbidden",
                               "该操作需要 admin:* 权限（审批评级：管理员级）")
    return auth


def _admin_deps():
    """管理端点依赖列表：AUTH_ENABLED=false 时不拦截（保持演示兼容）。"""
    return [Depends(_admin_dependency)] if AUTH_ENABLED else []


def _auth_http_error(status_code: int, code: str, message: str) -> HTTPException:
    """结构化鉴权错误：FastAPI 会序列化为 {"detail": {"code":..., "message":...}}。"""
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def _resolve_user_id(request: Request) -> str:
    """#P1 多用户：解析本次请求归属的 user_id（画像隔离用）。

    优先级：JWT 的 sub（鉴权开启且为 JWT 模式）> X-User-ID 请求头 > default。
    只保留字母数字下划线短横线、最长 64 字符；解析失败一律回 default，绝不 500。
    """
    raw = ""
    try:
        auth_header = request.headers.get("authorization", "") or ""
        if AUTH_ENABLED and AUTH_JWT_SECRET and auth_header.startswith("Bearer "):
            import jwt as _jwt  # 可选依赖
            claims = _jwt.decode(
                auth_header[len("Bearer "):].strip(), AUTH_JWT_SECRET,
                algorithms=[AUTH_JWT_ALGORITHM],
                options={"require": ["exp"], "verify_sub": False},
            )
            raw = str(claims.get("sub") or "")
        if not raw:
            raw = request.headers.get("x-user-id", "") or ""
    except Exception:  # noqa: BLE001 - 解析失败不影响问答
        raw = request.headers.get("x-user-id", "") or ""
    try:
        return store.normalize_user_id(raw)
    except Exception:  # noqa: BLE001
        return "default"


async def _auth_dependency(request: Request):
    """路由级鉴权依赖（仅 AUTH_ENABLED=true 时被挂载）。

    流程：Bearer 提取 → JWT（配置 AUTH_JWT_SECRET 时优先）或静态 token 校验 →
    /chat 携带 review_id 时做 JWT scope 绑定（静态 token 为单用户全量可审）。
    """
    # 双保险：未启用直接放行（正常情况下路由根本不会挂载本依赖）
    if not AUTH_ENABLED:
        return None
    auth_header = request.headers.get("authorization", "") or ""
    if not auth_header.startswith("Bearer "):
        raise _auth_http_error(401, "auth_missing", "缺少 Authorization: Bearer <token>")
    token = auth_header[len("Bearer "):].strip()
    if not token:
        raise _auth_http_error(401, "auth_missing", "Bearer token 为空")

    # ---- JWT 模式（配置了 AUTH_JWT_SECRET 即优先；需要可选依赖 PyJWT）----
    if AUTH_JWT_SECRET:
        try:
            import jwt as _jwt  # 可选依赖（requirements.optional.txt）
        except Exception as e:  # noqa: BLE001 - 缺包属于配置错误，fail-closed
            raise _auth_http_error(500, "auth_config_error",
                                   f"JWT 鉴权已启用但 PyJWT 未安装（pip install PyJWT）：{e}")
        try:
            claims = _jwt.decode(
                token, AUTH_JWT_SECRET, algorithms=[AUTH_JWT_ALGORITHM],
                options={"require": ["exp", "sub"]},
            )
        except _jwt.ExpiredSignatureError:
            raise _auth_http_error(401, "token_expired", "JWT 已过期，请重新获取")
        except _jwt.InvalidTokenError as e:
            raise _auth_http_error(401, "token_invalid", f"JWT 无效：{e}")
        sub = str(claims.get("sub") or "")
        scopes = claims.get("scopes")
        if scopes is None:
            scopes = claims.get("scope") or []
        if isinstance(scopes, str):
            scopes = scopes.split()
        scopes = [str(s) for s in scopes]
        # review_id 越权绑定：仅 POST /chat 的审核续跑/确认请求携带 review_id 时校验。
        # 注意：await request.body() 会缓存请求体，后续 Pydantic 解析仍可正常读取。
        if request.url.path == "/chat" and request.method == "POST":
            try:
                raw = await request.body()
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001 - 非 JSON 或空体交给后续模型校验
                payload = {}
            rid = str(payload.get("review_id") or "")
            if rid:
                allowed = ("*" in scopes) or ("reviews:all" in scopes) or (rid in scopes)
                if not allowed:
                    raise _auth_http_error(
                        403, "review_forbidden",
                        f"JWT 主体 {sub!r} 的可审范围不含该 review_id，禁止越权确认",
                    )
        return {"sub": sub, "scopes": scopes, "mode": "jwt"}

    # ---- 静态 token 模式（单用户；常量时间比较防时序侧信道）----
    if not AUTH_TOKEN:
        raise _auth_http_error(500, "auth_config_error",
                               "AUTH_ENABLED=true 但未配置 AUTH_TOKEN 或 AUTH_JWT_SECRET")
    if not hmac.compare_digest(token, AUTH_TOKEN):
        raise _auth_http_error(401, "token_invalid", "静态 token 校验失败")
    # 静态 token 即单用户全量可审集合（不做 review_id 级绑定；多用户细粒度授权请用 JWT）
    return {"sub": "static-token", "scopes": ["*"], "mode": "static"}


def _protected_deps():
    """AUTH_ENABLED=false 返回空依赖列表 → 路由行为与旧版完全一致（零拦截）。"""
    return [Depends(_auth_dependency)] if AUTH_ENABLED else []


@app.on_event("startup")
def _startup_init_store():
    """#10 启动时幂等初始化状态库（会话/消息/待审/审计/记忆快照五表）；失败不阻断启动。"""
    try:
        store.init_db()
        print("✅ [#10] 状态持久化 store 初始化完成")
    except Exception as e:  # noqa: BLE001 - 启动容错，运行时 store 内部还有内存降级
        print(f"⚠️ [#10] store 初始化失败（不阻断启动，运行时降级内存）：{e}")


# ===== 设置面板：清空云端画像记忆 =====
class MemoryResetRequest(BaseModel):
    user_id: str = "default"
    profile_id: str = "default"


@app.post("/memory/reset")
def memory_reset(req: MemoryResetRequest):
    """清空指定用户+档位的跨会话画像（store 画像 + default 档连 memory.json 一起清）。"""
    try:
        ok = memory_mod.reset_profile(user_id=(req.user_id or "default").strip() or "default",
                                      profile_id=(req.profile_id or "default").strip() or "default")
        return {"ok": bool(ok)}
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"ok": False, "detail": str(e)})


# 请求体模型
class ChatRequest(BaseModel):
    session_id: str
    query: str
    user_memory: dict = {}
    # 新增：前端传入的最近对话历史 [{"role":"user"/"assistant","content":"..."}]，
    # 用于指代消解；旧前端不传时默认空列表，行为与原来完全一致
    history: list = []
    # 人工审核两阶段：前端点【确认继续/取消换方案】后回传 review_id 与 approved
    review_id: str = ""
    approved: bool = False
    # #14 视觉可选：base64 编码图片（可带 data:image/...;base64, 前缀）；
    # 仅当服务端配置 VISION_MODEL 时才会调用视觉模型理解，未配置则推 vision_unavailable 事件
    image_base64: str = ""
    # #24 推理性能：单次请求覆盖 MultiQuery 开关。
    # true=本次开启 MQ+RRF 改写检索（会调用改写 LLM，耗时/成本约 29-30 倍，见 .env.example/README）；
    # false=本次强制单查询基础检索（零改写 LLM 调用）；不传=None 时取服务端环境变量 MULTIQUERY_ENABLED（默认 false）。
    need_multiquery: Optional[bool] = None
    # #生产化（路线图第 3 项）：一人多档画像档位 id（如 family/solo/accessibility），
    # 画像主键 (user_id, profile_id)；缺省 default，行为与旧版一致
    profile_id: str = "default"


# ===== 人工审核待确认会话（内存态；后端单 worker，TTL 10 分钟）=====
# 第一阶段命中审核点时，把原始问题/历史暂存并返回 review_id；
# 第二阶段前端带 review_id + approved 回来，据此恢复并放行/取消。
_PENDING_REVIEWS: dict = {}
_REVIEW_TTL_SECONDS = 600


def _cleanup_pending_reviews():
    now = time.time()
    expired = [k for k, v in _PENDING_REVIEWS.items() if now - v.get("created", 0) > _REVIEW_TTL_SECONDS]
    for k in expired:
        _PENDING_REVIEWS.pop(k, None)


def _create_review_record(query: str, history: list) -> str:
    _cleanup_pending_reviews()
    rid = uuid.uuid4().hex
    _PENDING_REVIEWS[rid] = {"query": query, "history": history or [], "created": time.time()}
    return rid


def _take_review_record(review_id: str):
    _cleanup_pending_reviews()
    return _PENDING_REVIEWS.pop(review_id, None)


def _extract_answer_text(result: dict) -> str:
    """从 graph.invoke 返回值提取最终回答（兼容 answer 键与 messages 两种结构）。"""
    answer_text = ""
    if isinstance(result, dict):
        if result.get("answer"):
            answer_text = result["answer"]
        messages = result.get("messages") or []
        for msg in reversed(messages):
            mtype = getattr(msg, "type", None)
            content = getattr(msg, "content", None)
            if isinstance(msg, dict):
                mtype = msg.get("type")
                content = msg.get("content")
            if mtype in ("ai", "AIMessage") and content:
                answer_text = content
                break
    return answer_text


def _citations_of(result: dict) -> list:
    """#P1 从 graph 返回值取引用列表；结构异常一律返回空列表，绝不阻断回答。"""
    if not isinstance(result, dict):
        return []
    cits = result.get("citations")
    if not isinstance(cits, list):
        return []
    return [c for c in cits if isinstance(c, dict)]


def _deep_merge(base: dict, extra: dict) -> dict:
    """#13 深合并：extra 同名键覆盖 base；dict 递归合并，其余类型直接覆盖。"""
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _extract_interrupt_payload(result: dict) -> dict:
    """#11 从 LangGraph invoke 返回值提取 interrupt() 携带的 review_info。
    探针实测：中断时 result 含 __interrupt__（list[Interrupt]），Interrupt.value 即入参。"""
    if not isinstance(result, dict):
        return {}
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return {}
    try:
        first = interrupts[0]
        value = getattr(first, "value", None)
        if value is None and isinstance(first, dict):
            value = first.get("value")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _persist_user_turn(session_id: str, query: str):
    """#10 用户消息落库（失败不阻断）。"""
    if not session_id:
        return
    try:
        store.upsert_session(session_id, title=(query or "")[:20])
        store.append_message(session_id, "user", query or "")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#10] 用户消息落库失败（不阻断）：{e}")


def _persist_assistant_turn(session_id: str, answer: str):
    """#10 助手最终回答落库（失败不阻断）。"""
    if not session_id or not answer:
        return
    try:
        store.upsert_session(session_id, title="")
        store.append_message(session_id, "assistant", answer)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#10] 助手消息落库失败（不阻断）：{e}")


def _persist_memory_snapshot(session_id: str, user_memory: dict):
    """#13 会话记忆快照 best-effort 写入（失败不阻断）。"""
    if not session_id or not isinstance(user_memory, dict) or not user_memory:
        return
    try:
        store.upsert_memory_snapshot(session_id, user_memory)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#13] 会话记忆快照写入失败（不阻断）：{e}")


def _vision_preprocess(image_base64: str, user_query: str):
    """#14 可选视觉理解：配置 VISION_MODEL 时把图片理解结果并入 query；
    未配置/失败时返回 (原 query, vision_event 或 None)，绝不抛异常阻断纯文本流程。"""
    if not image_base64:
        return user_query, None
    try:
        vres = vision.describe_image(image_base64)
    except Exception as e:  # noqa: BLE001
        vres = {"ok": False, "code": "vision_error", "message": f"视觉调用异常：{e}"}
    if vres.get("ok"):
        text = vres.get("text", "") or ""
        print("🖼️ [#14] 视觉理解成功，结果已并入用户问题")
        return f"{user_query}\n\n【图片理解结果】{text}", None
    event = {
        "event": "vision_unavailable",
        "data": {
            "code": vres.get("code", "vision_error"),
            "message": vres.get("message", "视觉能力暂不可用，已按纯文本处理。"),
            "vision_enabled": bool(vision.vision_enabled()),
            "hint": "如需图片理解，请在 .env 配置 VISION_MODEL / VISION_API_KEY（可选 VISION_BASE_URL）后重启 api 服务。",
        },
    }
    print(f"⚠️ [#14] 视觉不可用，推送 vision_unavailable 事件并继续纯文本：{vres.get('code')}")
    return user_query, event


def run_graph_sync(user_query: str, user_memory: dict, history: list = None,
                   review_id: str = "", approved: bool = False,
                   session_id: str = "", image_base64: str = "",
                   need_multiquery: Optional[bool] = None,
                   trace_id: str = "", user_id: str = "default",
                   profile_id: str = "default"):
    """#24 线程入口包装：在图执行前把请求级 MQ 覆盖写入 ContextVar，供 core.rag.rag_search
    读取（优先级：显式参数 > 本 ContextVar > 环境变量 MULTIQUERY_ENABLED）；
    结束后复位 token，避免 ThreadPoolExecutor 线程复用时串扰到下一个请求。

    #T1：trace_id 由调用方显式传入并在本线程绑定（run_in_executor 不复制 contextvars），
    这样图内所有节点日志/阶段耗时都挂到同一个 trace 上。
    """
    from core.rag import set_mq_override, reset_mq_override
    _mq_token = set_mq_override(need_multiquery)
    _trace_token = obs.set_trace_id(trace_id) if trace_id else None
    t0 = time.perf_counter()
    if trace_id:
        obs.trace_start(trace_id, route="/chat", session_id=session_id)
    try:
        return _run_graph_sync_impl(
            user_query, user_memory, history, review_id, approved, session_id, image_base64,
            user_id=user_id, profile_id=profile_id,
        )
    finally:
        if trace_id:
            obs.trace_finish(time.perf_counter() - t0)
        if _trace_token is not None:
            obs.reset_trace_id(_trace_token)
        reset_mq_override(_mq_token)


def _run_graph_sync_impl(user_query: str, user_memory: dict, history: list = None,
                         review_id: str = "", approved: bool = False,
                         session_id: str = "", image_base64: str = "",
                         user_id: str = "default", profile_id: str = "default"):
    # 原始用户问题（用于消息落库/审计）；视觉增强后的 query 只用于进图
    raw_query = user_query or ""

    # #14 可选视觉理解（未配置时返回 vision_unavailable 事件，不报错）
    graph_query, vision_event = _vision_preprocess(image_base64, user_query)

    # #13 记忆闭环：始终以全局 memory.json 为底，请求携带的 user_memory 深合并覆盖，
    # 保证多轮对话/外部调用都能读到历史偏好；请求为空时等价于只取全局记忆。
    # 覆盖关系：请求 user_memory > 全局 memory.json；会话快照仅用于 GET /memory 展示，
    # 不在 /chat 自动并入，避免 scope=global 重置后旧会话快照把偏好“复活”。
    # #P1 多用户：memory.json 是"本机默认用户"的单机文件，非 default 用户不继承它
    # （否则 A 的偏好会无声漏给 B）；非 default 用户的画像由 memory_recall 节点从 store 读。
    if user_id == "default":
        try:
            global_mem = load_memory() or {}
        except Exception as e:
            print(f"⚠️ 载入持久化记忆失败，按空记忆处理：{e}")
            global_mem = {}
    else:
        global_mem = {}
    user_memory = _deep_merge(global_mem, user_memory or {})

    # #10 用户消息落库（失败不阻断主链路）
    _persist_user_turn(session_id, raw_query)

    # ===== 人工审核第二阶段：前端带回 review_id + approved，恢复并续跑 =====
    if review_id:
        # ---- #11 优先路径：LangGraph interrupt + SqliteSaver 断点恢复 ----
        # #16 并发幂等：先原子 claim（条件 UPDATE ... WHERE status='pending'，rowcount==1 判赢家），
        # 赢家才允许 Command(resume) 并恰好写一条 review_audit；输家直接返回重复/无效响应，
        # 禁止二次 resume、禁止重复审计。
        # 旧实现（先 get_pending_review 查 pending 再 resolve_pending_review 标记，TOCTOU 竞态）注释保留：
        #   pr = store.get_pending_review(review_id)
        #   if pr and pr.get("status") == "pending" and (not pr.get("session_id") or pr.get("session_id") == session_id):
        #       result = graph.invoke(Command(resume={"approved": bool(approved)}), config=cfg)
        #       store.resolve_pending_review(review_id, approved=bool(approved), source="resolved")
        #       store.insert_audit(..., source="interrupt")
        if INTERRUPT_ENABLED and session_id:
            try:
                claim = store.claim_pending_review(
                    review_id, session_id=session_id, approved=bool(approved), source="interrupt",
                )
                if claim.get("claimed"):
                    pr = claim.get("row") or {}
                    from langgraph.types import Command
                    cfg = get_graph_config(session_id)
                    try:
                        result = graph.invoke(Command(resume={"approved": bool(approved)}), config=cfg)
                    except Exception as resume_err:
                        # resume 失败：把 claim 回滚为 pending，允许客户端重试；本次不写审计
                        print(f"⚠️ [#16] interrupt resume 失败，回滚 claim 为 pending：{resume_err}")
                        try:
                            store.release_claim(review_id)
                        except Exception as rb_err:  # noqa: BLE001
                            print(f"⚠️ [#16] claim 回滚失败（不阻断）：{rb_err}")
                        raise
                    answer_text = _extract_answer_text(result)
                    map_url = result.get("map_url", "") if isinstance(result, dict) else ""
                    # #10 赢家恰好一条决策审计（source=interrupt）；claim 已把待审置为 resolved，无需再 resolve
                    try:
                        store.insert_audit(
                            review_id=review_id, session_id=session_id,
                            query=pr.get("query", ""), origin=pr.get("origin", ""),
                            destination=pr.get("destination", ""),
                            duration_hours=pr.get("duration_hours"),
                            approved=bool(approved), source="interrupt",
                        )
                    except Exception as e:  # noqa: BLE001
                        print(f"⚠️ [#10] interrupt 路径审核决策审计落库失败（不阻断）：{e}")
                    # 同步清理旧内存字典中的同 id 暂存（best-effort）
                    _take_review_record(review_id)
                    _persist_assistant_turn(session_id, answer_text)
                    _persist_memory_snapshot(session_id, result.get("user_memory") if isinstance(result, dict) else None)
                    return {"answer": answer_text, "map_url": map_url or "",
                            "review_required": False, "resume_source": "interrupt",
                            "claim_winner": True, "vision_event": vision_event,
                            "citations": _citations_of(result)}
                # 抢占失败分类：already_consumed/expired 等终态直接拒绝（不 resume、不审计）；
                # not_found/db_unavailable/session_mismatch 回退旧内存两阶段兜底。
                claim_reason = claim.get("reason") or "not_pending"
                if claim_reason in ("already_consumed", "expired", "claimed", "not_pending"):
                    print(f"ℹ️ [#16] 审核 {review_id} 原子抢占失败 reason={claim_reason}，"
                          f"返回重复/无效响应（不 resume、不写审计）")
                    return {
                        "answer": "该审核已被处理或重复提交，审核会话已过期或不存在，请勿重复操作。",
                        "map_url": "",
                        "review_required": False,
                        "review_invalid": True,
                        "duplicate": claim_reason == "already_consumed",
                        "claim_reason": claim_reason,
                        "resume_source": "interrupt_claim_rejected",
                        "vision_event": vision_event,
                    }
                print(f"ℹ️ [#11] 持久化待审 {review_id} 抢占未命中（reason={claim_reason}），回退旧内存两阶段")
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#11] interrupt 恢复失败，回退旧内存两阶段：{e}")

        # ---- 旧降级路径：模块级 _PENDING_REVIEWS 内存 TTL 两阶段（原逻辑保留）----
        record = _take_review_record(review_id)
        if not record:
            # #10 审计补记：内存字典 miss（重启/过期），若持久化待审仍在则留痕
            # #16 并发幂等：同样走原子 claim，只有赢家写一条审计；输家/已消费不再重复 resolve+audit。
            # 旧实现（先 get_pending_review 再 resolve_pending_review，非原子）注释保留：
            #   pr = store.get_pending_review(review_id)
            #   if pr:
            #       store.resolve_pending_review(review_id, approved=bool(approved), source="resolved")
            #       store.insert_audit(..., source="memory_fallback_miss")
            try:
                claim = store.claim_pending_review(
                    review_id, session_id="", approved=bool(approved), source="memory_fallback_miss",
                )
                if claim.get("claimed"):
                    pr = claim.get("row") or {}
                    store.insert_audit(
                        review_id=review_id, session_id=pr.get("session_id") or session_id,
                        query=pr.get("query", ""), origin=pr.get("origin", ""),
                        destination=pr.get("destination", ""),
                        duration_hours=pr.get("duration_hours"),
                        approved=bool(approved), source="memory_fallback_miss",
                    )
                else:
                    print(f"ℹ️ [#16] 内存 miss 分支抢占失败 reason={claim.get('reason')}，跳过重复审计")
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#10] 内存 miss 审计补记失败（不阻断）：{e}")
            return {
                "answer": "审核会话已过期或不存在，请重新提问。",
                "map_url": "",
                "review_required": False,
                "review_invalid": True,
                "vision_event": vision_event,
            }
        # 用服务端暂存的原始问题/历史恢复，避免前端篡改；approved 决定放行或取消
        resume_query = record.get("query", raw_query)
        resume_history = record.get("history", history)
        resolved_query = rewrite_query(resume_query, resume_history)
        init_state = {
            # #P1 多用户：画像按 user 隔离（由调用方从请求头/JWT 解析，缺省 default）
            "user_id": user_id,
            # #生产化：一人多档画像档位
            "profile_id": profile_id,
            "user_query": resolved_query,
            "user_memory": user_memory,
            "messages": [],
            "map_url": "",
            # #T3 会话 id 透传给 memory_extract，画像落库时记录来源会话
            "session_id": session_id,
            # 关键：告知图这是前端已给出结论的审核续跑
            "review_resolved": True,
            "human_confirm": bool(approved),
            # #11 防 checkpoint 污染：显式重置审核/中断相关字段
            "review_pending": False,
            "need_human_review": False,
        }
        result = graph.invoke(init_state)
        answer_text = _extract_answer_text(result)
        map_url = result.get("map_url", "") if isinstance(result, dict) else ""
        # #10 待审结案 + 审计（source=memory_ttl）
        try:
            pr = store.get_pending_review(review_id)
            sess = (pr or {}).get("session_id") or session_id
            store.resolve_pending_review(review_id, approved=bool(approved), source="resolved")
            store.insert_audit(
                review_id=review_id, session_id=sess, query=resume_query,
                origin=(pr or {}).get("origin", ""), destination=(pr or {}).get("destination", ""),
                duration_hours=(pr or {}).get("duration_hours"),
                approved=bool(approved), source="memory_ttl",
            )
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#10] memory_ttl 路径审计落库失败（不阻断）：{e}")
        _persist_assistant_turn(session_id, answer_text)
        return {"answer": answer_text, "map_url": map_url or "",
                "review_required": False, "resume_source": "memory_ttl",
                "vision_event": vision_event, "citations": _citations_of(result)}

    # ===== 第一阶段：多轮指代消解（进图前把“那他的人均多少钱”补全为独立问题）=====
    # 只在有历史且当前句疑似省略/指代时调用大模型；任何异常都回退原句，不阻断问答。
    resolved_query = rewrite_query(graph_query, history)

    # 同步执行 graph.invoke，整套LangGraph
    init_state = {
        # #P1 多用户：画像按 user 隔离（由调用方从请求头/JWT 解析，缺省 default）
        "user_id": user_id,
        # #生产化：一人多档画像档位（请求带 profileId，缺省 default）
        "profile_id": profile_id,
        # 注意：这里用“指代消解后”的独立问题，而不是原始短句
        "user_query": resolved_query,
        "user_memory": user_memory,
        "messages": [],
        "map_url": "",
        # #T3 会话 id 透传给 memory_extract，画像落库时记录来源会话
        "session_id": session_id,
        # #11 显式重置审核/中断字段，避免同一 thread_id 上一轮 checkpoint 状态污染
        "review_resolved": False,
        "review_pending": False,
        "human_confirm": False,
        "need_human_review": False,
    }
    # #11 启用 checkpointer 且有 session_id 时带 thread_id；否则无 config 旧行为
    cfg = get_graph_config(session_id)
    result = graph.invoke(init_state, config=cfg) if cfg else graph.invoke(init_state)

    # ===== 第一阶段命中人工审核：图在 review_pause 结束，返回待审核载荷（不输出最终答案）=====
    # #11 中断路径：result 含 __interrupt__，review_info 从 Interrupt.value 取；
    # 旧内存路径：result.review_pending + result.review_info。两者统一处理。
    interrupt_info = _extract_interrupt_payload(result)
    if isinstance(result, dict) and (result.get("review_pending") or interrupt_info):
        review_info = result.get("review_info") or interrupt_info or {}
        rid = _create_review_record(raw_query, history)
        # #10 持久化未决审核（与模块级 _PENDING_REVIEWS 内存字典并存；内存字典仅作降级）
        try:
            store.save_pending_review(
                review_id=rid, session_id=session_id, query=raw_query,
                origin=review_info.get("origin", ""),
                destination=review_info.get("destination", ""),
                duration_hours=review_info.get("duration_hour"),
                payload=review_info,
            )
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#10] 待审记录落库失败（不阻断）：{e}")
        return {
            "answer": "",
            "map_url": "",
            "review_required": True,
            "review_id": rid,
            "review": review_info,
            "vision_event": vision_event,
        }

    # answer_node 以 LangGraph 的 messages 形式返回最终回答（没有独立 answer 键），
    # 这里优先取 answer，再从 messages 反向找最后一条 AI 消息，兼容两种返回结构
    answer_text = _extract_answer_text(result)
    if not answer_text and isinstance(result, dict):
        messages = result.get("messages") or []
        for msg in reversed(messages):
            content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
            if content:
                answer_text = content
                break
    map_url = result.get("map_url", "") if isinstance(result, dict) else ""
    # #10 助手消息落库 + #13 会话记忆快照（均失败不阻断）
    _persist_assistant_turn(session_id, answer_text)
    _persist_memory_snapshot(session_id, result.get("user_memory") if isinstance(result, dict) else None)
    return {"answer": answer_text, "map_url": map_url or "",
            "review_required": False, "vision_event": vision_event,
            "citations": _citations_of(result)}


async def stream_generator(user_query: str, user_memory: dict, history: list = None,
                           review_id: str = "", approved: bool = False,
                           session_id: str = "", image_base64: str = "",
                           need_multiquery: Optional[bool] = None,
                           trace_id: str = "", user_id: str = "default",
                           profile_id: str = "default") -> AsyncGenerator[str, None]:
    """SSE 生成器。

    #T2 真流式：图内 answer 节点调用 `llm_answer.stream()`，每拿到一个 chunk 就经
    sink（线程安全 Queue）推给本生成器，这里立即写成 content 帧；首字延迟≈首个 token 时间，
    不再是"整段生成完再切片"。检索阶段命中的引用也会在生成前作为 citations 帧先推出去。

    降级：如果本轮没有 token（规则直回、地点查询覆盖答案、流式异常回退），
    仍沿用旧的 8 字分片输出，保证前端行为不变。
    """
    loop = asyncio.get_running_loop()
    t_start = time.perf_counter()
    q: "queue.Queue[dict]" = queue.Queue()
    trace_id = trace_id or obs.get_trace_id()

    # #生产化（路线图第 6 项）：高频问句语义缓存——审核续跑不缓存（必须真续跑）。
    # 命中相似度 ≥ SEMCACHE_THRESHOLD 的历史问句时直接复用答案，零 LLM/检索调用。
    if not review_id and semcache.is_enabled():
        try:
            cached_answer, sim = semcache.lookup(user_query)
        except Exception as cache_err:  # noqa: BLE001 - 缓存故障不阻断主链路
            print(f"⚠️ [SEMCACHE] 查询失败（忽略缓存直连）：{cache_err}")
            cached_answer, sim = None, 0.0
        if cached_answer:
            obs.record_stage("semcache:hit", time.perf_counter() - t_start, sim=round(sim, 4))
            chunk_size = 8
            for i in range(0, len(cached_answer), chunk_size):
                piece = cached_answer[i:i + chunk_size]
                yield f"data: {json.dumps({'content': piece}, ensure_ascii=False)}\n\n"
                await asyncio.sleep(0.02)
            done = {"content": "[DONE]", "need_map": False, "map_url": "",
                    "streaming": "chunked", "trace_id": trace_id,
                    "cache_hit": True, "cache_similarity": round(sim, 4)}
            yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
            return

    def _sink(obj: dict) -> None:
        # 只做入队，绝不阻塞生成线程
        q.put(obj)

    def _worker():
        # 线程内显式绑定（run_in_executor 不自动传播 contextvars）
        token = streaming.set_token_sink(_sink)
        try:
            return run_graph_sync(
                user_query, user_memory, history, review_id, approved,
                session_id, image_base64, need_multiquery, trace_id=trace_id,
                user_id=user_id, profile_id=profile_id,
            )
        finally:
            streaming.reset_token_sink(token)
            q.put({"type": "end"})

    graph_task = loop.run_in_executor(None, _worker)

    streamed_chars = 0
    first_token_ts = None
    last_heartbeat = time.perf_counter()
    pending_citations = None
    end_seen = False
    # #T2 帧合并：模型常常一个字一个 chunk，逐字推会让前端（Streamlit）每秒重绘几十次。
    # 这里攒到 ≥12 字或距上次输出 ≥60ms 再发一帧，观感仍是逐字增长，重绘次数降一个量级。
    buf: list = []
    buf_len = 0
    buf_ts = time.perf_counter()

    async def _flush_buf():
        """把缓冲的 token 合并成一帧吐出（保证与事件帧的先后顺序）。"""
        nonlocal buf, buf_len, buf_ts
        if not buf:
            return
        piece = "".join(buf)
        buf = []
        buf_len = 0
        buf_ts = time.perf_counter()
        yield f"data: {json.dumps({'content': piece}, ensure_ascii=False)}\n\n"

    # 事件循环侧：边收 token 边写帧；空档期按 2.5s 发心跳，保持代理/浏览器连接
    while not end_seen:
        drained = False
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            drained = True
            itype = item.get("type")
            if itype == "end":
                end_seen = True
                break
            if itype == "token":
                text = item.get("text") or ""
                if not text:
                    continue
                if first_token_ts is None:
                    first_token_ts = time.perf_counter()
                    obs.record_stage("stream:first_token", first_token_ts - t_start)
                    try:
                        metrics.observe_timing("app_first_token", first_token_ts - t_start,
                                               kind="token")
                    except Exception:  # noqa: BLE001
                        pass
                buf.append(text)
                buf_len += len(text)
                streamed_chars += len(text)
            elif itype == "event":
                # 事件帧前先把已缓冲的正文吐出去，保证"引用/视觉提示"与正文的先后不错乱
                async for chunk in _flush_buf():
                    yield chunk
                name = item.get("name")
                data = item.get("data") or {}
                if name == "citations":
                    pending_citations = data.get("citations") or []
                    payload = json.dumps({"citations": pending_citations}, ensure_ascii=False)
                    yield f"data: {payload}\n\n"
                elif name:
                    yield f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        if end_seen:
            break
        now = time.perf_counter()
        if buf and (buf_len >= 12 or now - buf_ts >= 0.06):
            async for chunk in _flush_buf():
                yield chunk
        if not drained:
            if now - last_heartbeat >= 2.5:
                last_heartbeat = now
                yield f"data: {json.dumps({'heartbeat': True}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.02)
    # 收尾：最后一小段缓冲（不足 12 字/60ms 的尾巴）也要发出去
    async for chunk in _flush_buf():
        yield chunk

    # 图已结束：拿最终结果（异常也要把错误体面地推给前端，而不是断流）
    try:
        graph_result = await graph_task
    except Exception as e:  # noqa: BLE001
        metrics.inc("app_stream_error_total")
        # #P2 失败也记一次输入侧消耗（模型可能已经调用了一部分）
        try:
            quota.charge(user_id, quota.estimate_tokens(user_query), 0)
        except Exception:  # noqa: BLE001
            pass
        err = {"content": f"服务端生成失败：{e}", "error": True, "trace_id": trace_id}
        yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
        done_err = {"content": "[DONE]", "trace_id": trace_id}
        yield f"data: {json.dumps(done_err, ensure_ascii=False)}\n\n"
        return

    # #14 视觉不可用提示（SSE event: vision_unavailable），不阻断后续纯文本/审核流程
    vision_event = graph_result.get("vision_event") if isinstance(graph_result, dict) else None
    if vision_event:
        yield f"event: {vision_event['event']}\ndata: {json.dumps(vision_event['data'], ensure_ascii=False)}\n\n"

    final_answer = graph_result.get("answer", "") if isinstance(graph_result, dict) else str(graph_result)
    map_url = graph_result.get("map_url", "") if isinstance(graph_result, dict) else ""

    # #生产化（路线图第 10 项）：输出侧内容安全 + 地名表述白名单归一化。
    # 规则层默认开启；CONTENT_SAFETY_MODE=llm 时叠加模型复审（不可用自动降级）。
    # 注意：token 已流出的场景，清洗只作用于 done 帧/降级分片与落库文本；命中拦截词时
    # 会补发 safety_notice 事件帧，前端可据此替换或提示。
    try:
        final_answer, _safety_actions = safety.filter_answer(final_answer)
        if _safety_actions:
            obs.record_stage("safety:filter", 0.0, actions=_safety_actions)
            if any(a.startswith("blocked_words_replaced") or a == "llm_blocked"
                   for a in _safety_actions):
                yield ("event: safety_notice\n"
                       + f"data: {json.dumps({'actions': _safety_actions}, ensure_ascii=False)}\n\n")
    except Exception as safety_err:  # noqa: BLE001 - 审查层故障绝不阻断回答
        print(f"⚠️ [SAFETY] 输出审查失败（放行原文）：{safety_err}")

    # #生产化（路线图第 6 项）：问答写入语义缓存（审核分支提前 return，不会到这里）
    if not review_id and semcache.is_enabled() and final_answer:
        try:
            semcache.store(user_query, final_answer)
        except Exception as cache_err:  # noqa: BLE001
            print(f"⚠️ [SEMCACHE] 写入失败（忽略）：{cache_err}")

    # #P1 引用帧：流式路径下已在 rag_search 阶段推过；非流式/异常路径这里补齐
    citations = graph_result.get("citations") if isinstance(graph_result, dict) else None
    if citations and pending_citations is None:
        yield f"data: {json.dumps({'citations': citations}, ensure_ascii=False)}\n\n"

    # 人工审核第一阶段：先推审核事件，再用 [DONE] 携带 review_id/review，前端据此渲染审核卡片
    if isinstance(graph_result, dict) and graph_result.get("review_required"):
        # #25 指标：本轮触发人工审核（用于观察审核触发率）
        metrics.inc("app_review_created_total")
        review_payload = {
            "review_required": True,
            "review_id": graph_result.get("review_id", ""),
            "review": graph_result.get("review", {}),
        }
        yield f"data: {json.dumps(review_payload, ensure_ascii=False)}\n\n"
        done_payload = {
            "content": "[DONE]",
            "need_map": False,
            "map_url": "",
            "review_required": True,
            "review_id": graph_result.get("review_id", ""),
            "review": graph_result.get("review", {}),
            "trace_id": trace_id,
        }
        # #P2 审核分支没有产出正文，只记输入侧消耗
        try:
            done_payload["usage"] = quota.charge(
                user_id, quota.estimate_tokens(user_query), 0)
        except Exception:  # noqa: BLE001
            pass
        yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"
        return

    # 降级分片：本轮没有 token（规则直回/地点覆盖/流式失败）时按旧行为输出，
    # 已经流过的内容不再重复推，避免前端出现重复文本。
    streaming_mode = "token" if streamed_chars else "chunked"
    if not streamed_chars and final_answer:
        chunk_size = 8
        for i in range(0, len(final_answer), chunk_size):
            piece = final_answer[i:i + chunk_size]
            yield f"data: {json.dumps({'content': piece}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.04)

    # 结束标记：附带地图链接，前端据此在右侧地图区展示
    # #11 附加 resume_source（interrupt/memory_ttl），仅用于观测与测试，旧前端忽略未知字段
    metrics.inc("app_answer_total")
    done_payload = {
        "content": "[DONE]",
        "need_map": bool(map_url),
        "map_url": map_url,
        # #T2/#T1：流式方式与 trace_id（前端可展示/复制用于排障）
        "streaming": streaming_mode,
        "trace_id": trace_id,
    }
    if first_token_ts is not None:
        done_payload["first_token_ms"] = int((first_token_ts - t_start) * 1000)
    if isinstance(graph_result, dict) and graph_result.get("resume_source"):
        done_payload["resume_source"] = graph_result["resume_source"]
    # #P2 记账：按字符估算 token 与费用（真实 usage 可后续回填），结果随 done 帧返回给前端
    try:
        done_payload["usage"] = quota.charge(
            user_id,
            quota.estimate_tokens(user_query),
            quota.estimate_tokens(final_answer or ""),
        )
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#P2] 用量统计失败（不影响回答）：{e}")
    obs.record_stage("stream:total", time.perf_counter() - t_start,
                     mode=streaming_mode, chars=len(final_answer or ""))
    yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"


# ===== #14-voice 服务端语音识别：浏览器原生 Web Speech API 不可用时的兜底 =====
# Chrome 的 Web Speech API 在中国大陆环境基本不可用（仅 Edge 稳定），配置
# ASR_API_KEY（硅基流动 SenseVoice，免费）后任意浏览器可通过本接口转写。
@app.post("/asr/transcribe", dependencies=_protected_deps())
async def asr_transcribe(file: UploadFile = File(...)):
    raw = await file.read()
    # ASR 是阻塞 HTTP 调用，放线程池避免卡死事件循环（与 /upload 教训一致）
    result = await asyncio.to_thread(
        asr.transcribe, raw,
        filename=file.filename or "recording.wav",
        mime=file.content_type or "audio/wav",
    )
    if not result.get("ok"):
        # 未配置/失败：503 + 结构化 code，前端据此提示并降级
        raise HTTPException(503, f"{result.get('code', 'asr_error')}: {result.get('message', '')}")
    return {"ok": True, "text": result["text"], "model": result.get("model", "")}


@app.post("/chat", dependencies=_protected_deps())
async def chat_endpoint(req: ChatRequest, request: Request):
    # 新增：把前端历史 req.history 传入流式生成器，用于多轮指代消解；
    # session_id 用于 #10 持久化/#11 中断 thread_id；image_base64 用于 #14 可选视觉
    # #25 指标：区分首轮提问与审核续跑（review_id 非空），续跑再按结论分档
    if req.review_id:
        metrics.inc("app_review_resume_total",
                    result="approved" if req.approved else "cancelled")
    else:
        metrics.inc("app_chat_requests_total")
    trace_id = getattr(request.state, "trace_id", "") or obs.get_trace_id()
    # #P1 多用户：从 JWT 主体 / X-User-ID 请求头解析（缺省 default），画像按用户隔离
    user_id = _resolve_user_id(request)
    # #生产化：一人多档画像档位（请求带 profileId，服务端归一化，非法字符回 default）
    profile_id = safety.normalize_profile_id(req.profile_id)

    # #生产化（路线图第 10 项）：输入侧硬闸门——命中拦截词直接拒答，不进 LLM。
    if req.review_id:
        # 审核续跑复用已审过的问题，不做二次拦截
        pass
    else:
        ok, block_reason = safety.screen_query(req.query)
        if not ok:
            metrics.inc("app_safety_blocked_total", reason="query")
            obs.record_stage("safety:blocked", 0.0, reason=block_reason)

            def _refusal_stream():
                refusal = f"抱歉，您的问题未通过内容安全检查（{block_reason}），请调整后重试。"
                done_payload = {"content": "[DONE]", "trace_id": trace_id,
                                "safety_blocked": True}
                yield f"data: {json.dumps({'content': refusal}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps(done_payload, ensure_ascii=False)}\n\n"

            return StreamingResponse(_refusal_stream(), media_type="text/event-stream",
                                     headers={"X-Trace-ID": trace_id,
                                              "Cache-Control": "no-cache"})

    # #P2 生成前闸门：每分钟速率 + 每日次数 + 每日 token 预算（注意：审核续跑同样计数）
    gate = quota.precheck(user_id)
    if not gate.get("allowed"):
        reason = gate.get("reason") or "quota"
        metrics.inc("app_quota_rejected_total", reason=reason)
        retry_after = int(gate.get("retry_after") or 60)
        msg = {
            "rpm": f"请求过于频繁，请在 {retry_after} 秒后重试",
            "daily_questions": "今日提问次数已用完，明天再来",
            "daily_tokens": "今日 token 预算已用完，明天再来",
        }.get(reason, "配额已用尽")
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after), "X-Trace-ID": trace_id},
            content={
                "error": "quota_exceeded",
                "reason": reason,
                "message": msg,
                "retry_after": retry_after,
                "usage": gate.get("usage", {}),
                "trace_id": trace_id,
            },
        )
    return StreamingResponse(
        stream_generator(req.query, req.user_memory, req.history, req.review_id, req.approved,
                         req.session_id, req.image_base64, req.need_multiquery,
                         trace_id=trace_id, user_id=user_id, profile_id=profile_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Trace-ID": trace_id,
        }
    )


# ===================== #10/#13/#14 新增 HTTP 接口 =====================

@app.get("/config/capabilities")
def get_capabilities():
    """#14 能力探测：前端据此决定是否展示图片上传/中断审核等入口。"""
    try:
        return vision.capabilities()
    except Exception as e:  # noqa: BLE001
        return {"vision_enabled": False, "voice_enabled": True, "memory_enabled": True,
                "interrupt_enabled": False, "error": str(e)}


@app.get("/metrics")
def get_metrics():
    """#25 简易指标：Prometheus 文本格式（curl 可直接看，也可被 Prometheus 抓取）。

    口径为进程级、重启清零；route 用路由模板，避免 session_id 造成标签高基数。
    /metrics 自身不计数。只读、无副作用，故不挂鉴权；api 服务未发布到宿主机，
    仅容器网络内可访问（如需宿主机查看：docker exec 内 curl）。
    """
    try:
        return PlainTextResponse(metrics.render_prometheus(),
                                 media_type="text/plain; version=0.0.4; charset=utf-8")
    except Exception as e:  # noqa: BLE001
        return PlainTextResponse("# metrics render error: %s\n" % e, status_code=500)


@app.get("/rag/preview", dependencies=_protected_deps())
def get_rag_preview(q: str = Query(..., min_length=1, max_length=200),
                    k: int = Query(5, ge=1, le=10),
                    multiquery: Optional[bool] = Query(None)):
    """#P1 检索预览：只跑检索、不调大模型，返回引用 + 检索元数据 + 上下文片段。

    用途：演示时现场展示"命中了哪些知识块"、验收引用链路、排查召回问题；
    耗时仅为一次本地向量检索（不含 LLM），可放心在演示中点击。
    """
    try:
        from core import rag as _rag
        docs, meta = _rag.retrieve_documents(q, need_multiquery=multiquery)
        citations = _rag.build_citations(docs, query=q, max_n=k)
        context = "\n---\n".join([getattr(d, "page_content", "") for d in docs])
        return {
            "query": q,
            "citations": citations,
            "retrieval": {key: meta.get(key) for key in
                          ("retriever", "multiquery_enabled", "n_docs", "retrieve_latency_s", "reranker")},
            "context_preview": context[:800],
        }
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"检索预览失败：{e}"})


@app.get("/metrics/summary")
def get_metrics_summary():
    """#25 指标结构化快照（JSON），给演示页/排障用，字段稳定不随 Prometheus 变动。"""
    try:
        snap = metrics.snapshot()
        # #生产化：附带语义缓存运行状态（后端/条目数/阈值），便于观测命中率口径
        try:
            snap["semcache"] = semcache.stats()
        except Exception:  # noqa: BLE001 - 观测信息失败不影响指标主体
            pass
        return snap
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"读取指标失败：{e}"})


@app.get("/sessions/{session_id}/messages", dependencies=_protected_deps())
def get_session_messages(session_id: str, limit: int = Query(50, ge=1, le=500)):
    """#10 读取某会话历史消息（按 id 正序，最近 limit 条）。"""
    try:
        msgs = store.list_messages(session_id, limit=limit)
        return {"session_id": session_id, "count": len(msgs), "messages": msgs}
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"读取消息失败：{e}"})


@app.get("/reviews/pending", dependencies=_protected_deps())
def get_pending_reviews(session_id: str = Query("", description="可选，按会话过滤")):
    """#10 列出未决人工审核（可按 session_id 过滤）。"""
    try:
        items = store.list_pending_reviews(session_id=session_id or None)
        return {"session_id": session_id, "count": len(items), "pending": items}
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"读取待审失败：{e}"})


@app.get("/reviews/audit", dependencies=_protected_deps())
def get_review_audit(session_id: str = Query("", description="可选，按会话过滤"),
                     limit: int = Query(100, ge=1, le=1000)):
    """#10 读取审核决策审计（按时间倒序）。"""
    try:
        items = store.list_audit(session_id=session_id or None, limit=limit)
        return {"session_id": session_id, "count": len(items), "audit": items}
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"读取审计失败：{e}"})


@app.get("/memory", dependencies=_protected_deps())
def get_memory(session_id: str = Query("", description="可选，会话 id")):
    """#13 记忆闭环：返回全局 memory.json、会话快照与深合并后的 merged。
    覆盖关系：session_memory 同名键覆盖 global_memory（dict 递归深合并）。"""
    try:
        global_mem = load_memory()
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#13] 读取全局 memory.json 失败：{e}")
        global_mem = {}
    session_mem = {}
    if session_id:
        try:
            session_mem = store.get_memory_snapshot(session_id) or {}
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#13] 读取会话记忆快照失败：{e}")
            session_mem = {}
    merged = _deep_merge(global_mem, session_mem)
    return {"session_id": session_id, "global_memory": global_mem,
            "session_memory": session_mem, "merged": merged}


@app.post("/memory/reset", dependencies=_admin_deps())
def reset_memory(body: dict):
    """#13 记忆重置：
    - scope=session：删除该会话记忆快照（session_id 必填）；
    - scope=global：先把 memory.json 复制为 memory.json.bak-<时间戳>，再写回干净默认态。
    """
    session_id = (body or {}).get("session_id", "")
    scope = (body or {}).get("scope", "session")
    if scope == "session":
        if not session_id:
            return JSONResponse(status_code=400,
                                content={"detail": "scope=session 时必须提供 session_id"})
        try:
            store.delete_memory_snapshot(session_id)
        except Exception as e:  # noqa: BLE001
            return JSONResponse(status_code=500, content={"detail": f"删除会话快照失败：{e}"})
        return {"ok": True, "scope": "session", "session_id": session_id,
                "reset": "session_snapshot_deleted"}
    if scope == "global":
        try:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_name = f"memory.json.bak-{ts}"
            # 规格要求：先在 memory.json 旁复制一份（容器内 /app，挂载文件可写）
            backup = MEMORY_PATH.parent / backup_name
            try:
                shutil.copy2(MEMORY_PATH, backup)
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#13] 容器内备份写入失败（继续尝试持久化目录）：{e}")
                backup = None
            # 增量加固：额外复制到持久化挂载目录 ./state（compose 已挂载，
            # 即使后续 docker compose up 重建容器，备份仍保留在宿主机 <project-root>\state）
            durable_backup = None
            try:
                durable_backup = store.state_dir() / backup_name
                shutil.copy2(MEMORY_PATH, durable_backup)
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#13] 持久化目录备份写入失败：{e}")
            # 先备份再覆盖（不删除原文件，仅复制备份）
            save_memory(copy.deepcopy(DEFAULT_MEMORY))
        except Exception as e:  # noqa: BLE001
            return JSONResponse(status_code=500, content={"detail": f"重置全局记忆失败：{e}"})
        # backup 优先返回持久化路径；容器内路径放在 backup_container 供排查
        backup_path = durable_backup or backup
        return {"ok": True, "scope": "global",
                "backup": str(backup_path) if backup_path else "",
                "backup_container": str(backup) if backup else "",
                "reset": "memory.json_restored_default"}
    return JSONResponse(status_code=400, content={"detail": "scope 仅支持 session 或 global"})


# ===================== #T1 trace / #T3 跨会话画像 接口 =====================

@app.get("/trace/{trace_id}", dependencies=_protected_deps())
def get_trace(trace_id: str):
    """#T1 单次请求的阶段拆解：节点耗时、LLM 耗时、首字延迟、总耗时。

    仅保留进程内最近 100 条（重启清空）；查不到返回 404，便于演示时确认 id 是否写错。
    """
    item = obs.get_trace(trace_id)
    if not item:
        return JSONResponse(status_code=404, content={
            "detail": "trace 不存在或已被挤出缓存（仅保留最近 100 条，重启清零）",
            "trace_id": trace_id,
        })
    return item


@app.get("/traces/recent", dependencies=_protected_deps())
def get_recent_traces(limit: int = Query(20, ge=1, le=100)):
    """#T1 最近 N 条 trace（倒序），用于批量排查"哪一步慢"。"""
    items = obs.recent_traces(limit)
    return {"count": len(items), "traces": items}


@app.get("/memory/profile", dependencies=_protected_deps())
def get_memory_profile(request: Request,
                       q: str = Query("", description="可选，传入当前问题以返回相关偏好召回"),
                       user_id: str = Query("", description="可选，覆盖请求头解析出的用户 id")):
    """#P1 跨会话画像：按用户返回完整画像 + （带 q 时）相关条目及命中理由。"""
    uid = store.normalize_user_id(user_id) if (user_id or "").strip() else _resolve_user_id(request)
    try:
        ctx = memory_mod.recall(profile_override={}, query=q, user_id=uid)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"读取画像失败：{e}"})
    profile = ctx.get("profile") or {}
    return {
        "user_id": uid,
        "profile": {k: v for k, v in profile.items() if not k.startswith("_")},
        "meta": profile.get("_meta") or {},
        "query": q,
        "hits": ctx.get("hits") or [],
    }


@app.post("/memory/profile/reset", dependencies=_admin_deps())
def reset_memory_profile(request: Request, body: dict = None):
    """#P1 清空某用户画像（default 用户同时清 memory.json）。"""
    uid = _resolve_user_id(request)
    try:
        body = body if isinstance(body, dict) else {}
        if (body.get("user_id") or "").strip():
            uid = store.normalize_user_id(body.get("user_id"))
        memory_mod.reset_profile(user_id=uid)
        return {"ok": True, "user_id": uid, "reset": "memory_profile_cleared"}
    except Exception as e:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"清空画像失败：{e}"})


@app.get("/quota/status", dependencies=_protected_deps())
def quota_status():
    """#P2 配额配置与计数后端（运维页面/演示用，不含任何密钥）。"""
    cfg = quota.get_config()
    c = quota._get_counter()
    return {
        "enabled": cfg["enabled"],
        "backend": getattr(c, "backend", "unknown"),
        "limits": {
            "rpm": cfg["rpm"],
            "daily_questions": cfg["daily_questions"],
            "daily_tokens": cfg["daily_tokens"],
        },
        "price": {
            "in_per_1k_cny": cfg["price_in_per_1k"],
            "out_per_1k_cny": cfg["price_out_per_1k"],
        },
    }


@app.get("/quota/usage", dependencies=_protected_deps())
def quota_usage(request: Request,
                user_id: str = Query("", description="可选，覆盖请求头解析出的用户 id")):
    """#P2 某用户当天用量：提问数 / token / 估算费用（元）。"""
    uid = store.normalize_user_id(user_id) if (user_id or "").strip() else _resolve_user_id(request)
    return quota.usage(uid)


if __name__ == "__main__":
    import uvicorn
    # 修正：本文件是 fastapi_server.py，模块名应为 fastapi_server:app（原误写 api_server:app）
    uvicorn.run("fastapi_server:app", host="0.0.0.0", port=8000, reload=True)

# ======================================================================
# 豆包风格 Web 前端（./web 静态托管，与 /api 接口同端口同源）
# 必须在所有路由定义之后挂载：FastAPI 中先注册的路由（/chat、/docs 等）优先，
# 其余路径回落到静态文件；html=True 使访问 / 直接返回 index.html。
# ======================================================================
from fastapi.staticfiles import StaticFiles

_WEB_DIR = BASE_DIR / "web"
if _WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(_WEB_DIR), html=True), name="web")
    print(f"✅ [web] 豆包风格前端已挂载：{_WEB_DIR}")
else:
    print("⚠️ [web] ./web 目录不存在，跳过前端挂载（仅 API 模式）")
