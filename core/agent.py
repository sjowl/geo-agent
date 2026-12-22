import os
import re
import json
import copy
import time
import requests
from pathlib import Path
from typing import TypedDict, Annotated, Sequence
import operator
from datetime import date, timedelta, datetime
from dotenv import load_dotenv

# LangChain 相关导入
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import StateGraph, END
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

# #T1 全链路 trace / #T2 真流式通道 / #T3 跨会话记忆（均为可选增强，失败不影响主链路）
from core import obs
from core import streaming
from core import memory as memory_mod
from core import metrics

# ===== #11 真中断恢复（可选依赖）=====
# LangGraph interrupt()/Command(resume) 与 SqliteSaver checkpointer。
# 若 langgraph-checkpoint-sqlite 未安装或初始化失败，INTERRUPT_ENABLED=False，
# fastapi_server 自动回退旧的模块级 _PENDING_REVIEWS 内存 TTL 两阶段（旧逻辑保留）。
try:
    from langgraph.types import interrupt, Command
    from langgraph.errors import GraphInterrupt
    from langgraph.checkpoint.sqlite import SqliteSaver
    _HAS_CHECKPOINT_SQLITE = True
except Exception as _ckpt_err:  # noqa: BLE001 - 依赖缺失时降级，不能让后端启动崩溃
    print(f"⚠️ [#11] langgraph-checkpoint-sqlite 不可用，中断恢复降级为内存两阶段：{_ckpt_err}")
    interrupt = None
    Command = None
    GraphInterrupt = None
    SqliteSaver = None
    _HAS_CHECKPOINT_SQLITE = False


def _checkpoint_db_path() -> str:
    """checkpoint SQLite 路径：与 #10 状态库同目录（/app/state），可用 STATE_DB 推导。"""
    env_db = (os.getenv("STATE_DB") or "").strip()
    if env_db:
        p = Path(env_db)
        if not p.is_absolute():
            p = Path("/app") / env_db if Path("/app").is_dir() else Path.cwd() / env_db
        return str(p.parent / "checkpoints.db")
    base = Path("/app/state") if Path("/app").is_dir() else Path.cwd() / "state"
    return str(base / "checkpoints.db")


# #P1 PG checkpointer 的连接池（进程级单例；保持引用避免被 GC 关闭）
_PG_CKPT_POOL = None


def _build_postgres_checkpointer():
    """#23/#P1 可选 LangGraph PostgresSaver（langgraph-checkpoint-postgres）。

    启用条件：CHECKPOINTER_BACKEND=postgres，或 STATE_BACKEND=postgres 且已配置
    DATABASE_URL（见下方初始化块）。缺包 / 缺连接串 / 连不上均抛异常，由调用方
    回退 SqliteSaver，绝不阻断后端启动。

    #P1 关键改动：从"单条 psycopg 连接"改为 **ConnectionPool**。
    原因：uvicorn 的同步端点跑在线程池里，单条 psycopg 连接不支持多线程并发使用；
    多副本部署时每个进程各持一个池，checkpoint 状态在 PG 里共享，才能真正水平扩展。
    """
    conn_str = (os.getenv("DATABASE_URL") or os.getenv("STATE_DATABASE_URL") or "").strip()
    if not conn_str:
        raise RuntimeError("CHECKPOINTER_BACKEND=postgres 但未配置 DATABASE_URL（或 STATE_DATABASE_URL）")
    try:
        from langgraph.checkpoint.postgres import PostgresSaver
    except Exception as e:  # noqa: BLE001 - 缺包时给出可操作提示
        raise ImportError(
            "langgraph-checkpoint-postgres 未安装（见 requirements.prod.txt）：%s" % e
        ) from e
    try:
        import psycopg  # noqa: F401 - PostgresSaver 依赖 psycopg[binary] v3
        from psycopg_pool import ConnectionPool
    except Exception as e:  # noqa: BLE001
        raise ImportError("psycopg[binary] / psycopg_pool 未安装（见 requirements.prod.txt）：%s" % e) from e
    # autocommit=True + prepare_threshold=0：PostgresSaver 官方推荐配置，
    # 避免 prepared statement 与连接池复用/多进程冲突；setup() 幂等建 checkpoint 表。
    global _PG_CKPT_POOL
    _PG_CKPT_POOL = ConnectionPool(
        conninfo=conn_str,
        min_size=1,
        max_size=int(os.getenv("CHECKPOINTER_POOL_MAX", "8") or "8"),
        timeout=10,
        kwargs={"autocommit": True, "prepare_threshold": 0},
        open=True,
    )
    _PG_CKPT_POOL.wait(timeout=15)
    saver = PostgresSaver(_PG_CKPT_POOL)
    saver.setup()
    return saver

os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
os.environ["HF_HUB_DOWNLOAD_TIMEOUT"] = "120"  # 拉长超时到2分钟

#加载.env配置
load_dotenv()

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL")
AMAP_KEY = os.getenv("AMAP_KEY")

#初始化大模型
llm = ChatOpenAI(
    model="deepseek-chat",
    api_key=DEEPSEEK_API_KEY,
    base_url=DEEPSEEK_BASE_URL,
    temperature=0
)
llm_answer = ChatOpenAI(
    model="deepseek-chat",
    api_key=DEEPSEEK_API_KEY,
    base_url=DEEPSEEK_BASE_URL,
    temperature=0.5
)

#定义 State
def overwrite_reducer(a, b):
    return b

def merge_dict_reducer(a: dict, b: dict):
    return {**a, **b}

class AgentState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], operator.add]
    user_query: str
    intent: Annotated[str, overwrite_reducer]
    query_date: Annotated[str | None, overwrite_reducer]
    rag_context: Annotated[str, overwrite_reducer]
    tool_result: Annotated[dict, overwrite_reducer]
    map_url: Annotated[str, overwrite_reducer]
    user_memory: Annotated[dict, merge_dict_reducer]
    need_human_review: Annotated[bool, overwrite_reducer]
    human_confirm: Annotated[bool, overwrite_reducer]
    weather_info: Annotated[dict, overwrite_reducer]
    budget_limit: float
    time_window: dict
    schedule_result: list
    # 模块3：规则通道直接回复的话术（命中白名单/正则时由 router 写入，answer 直接返回）
    direct_reply: str
    # 模块4：行程物理校验结果（plan_validate_node 写入）
    validation: dict
    # 人工审核（前端两阶段确认）：
    # review_pending=True 表示本轮在审核点暂停、等待前端按钮确认；
    # review_resolved=True 表示前端已带回结论（human_confirm=True/False）；
    # review_info 为推送给前端审核卡片的结构化信息。
    review_pending: Annotated[bool, overwrite_reducer]
    review_resolved: Annotated[bool, overwrite_reducer]
    review_info: Annotated[dict, overwrite_reducer]
    # #P1 引用：本轮 RAG 检索命中的知识片段（来源/文件/片段/相似度），仅用于展示与验收
    citations: Annotated[list, overwrite_reducer]
    # #T3 跨会话记忆：memory_recall 节点产出的「与本问题相关的偏好」prompt 片段与召回明细
    memory_context: Annotated[str, overwrite_reducer]
    memory_hits: Annotated[list, overwrite_reducer]
    # #T1 会话 id（memory_extract 写画像时记录来源会话；可选）
    session_id: Annotated[str, overwrite_reducer]
    # #P1 多用户：本次请求归属的用户 id（画像按 user 隔离；缺省 default）
    user_id: Annotated[str, overwrite_reducer]
    # #生产化：一人多档画像档位 id（请求带 profileId；缺省 default，行为与旧版一致）
    profile_id: Annotated[str, overwrite_reducer]

#工具函数
def get_location_coordinate(address: str) -> str | None:
    url = f"https://restapi.amap.com/v3/geocode/geo?address={address}&key={AMAP_KEY}"
    try:
        res = requests.get(url, timeout=5).json()
        if res["status"] == "1" and res["geocodes"]:
            return res["geocodes"][0]["location"]
    except Exception as e:
        print(f"地理编码失败: {e}")
    return None

def get_route_api(origin_name: str, dest_name: str) -> dict:
    origin_coord = get_location_coordinate(origin_name)
    dest_coord = get_location_coordinate(dest_name)
    if not origin_coord or not dest_coord:
        return {"error": "找不到起点或终点的位置"}

    # 修复：destination 必须传坐标 dest_coord；原代码误传地名 dest_name，
    # 会导致高德驾车路线规划失败（“未能规划出路线”），长途审核也就永远不会触发
    # url = f"https://restapi.amap.com/v3/direction/driving?origin={origin_coord}&destination={dest_name}&key={AMAP_KEY}"
    url = f"https://restapi.amap.com/v3/direction/driving?origin={origin_coord}&destination={dest_coord}&key={AMAP_KEY}"
    try:
        res = requests.get(url, timeout=5).json()
        if res["status"] == "1" and res["route"]["paths"]:
            path = res["route"]["paths"][0]
            duration_hour = int(path["duration"]) / 3600
            distance_km = int(path["distance"]) / 1000
            return {
                "text": f"从{origin_name}到{dest_name}，距离约{distance_km:.1f}公里，驾车预计{duration_hour:.1f}小时。",
                "duration_hour": duration_hour
            }
    except Exception as e:
        return {"error": f"高德接口请求异常: {e}"}
    return {"error": "未能规划出路线"}

def search_nearby_api(location_name: str, keyword: str) -> str:
    coord = get_location_coordinate(location_name)
    if not coord:
        return "找不到该地点"

    url = f"https://restapi.amap.com/v3/place/around?location={coord}&keywords={keyword}&key={AMAP_KEY}"
    try:
        res = requests.get(url, timeout=5).json()
        if res["status"] == "1" and res["pois"]:
            out = f"{location_name}附近的{keyword}推荐：\n"
            for p in res["pois"][:3]:
                out += f"- {p['name']}，地址：{p['address']}\n"
            return out
    except Exception as e:
        return f"周边搜索异常: {e}"
    return "没有找到周边推荐"

#导入rag和tools
from core.rag import rag_search
from core.tools import (
    load_memory,
    save_memory,
    get_weather,
    calc_total_cost,
    get_poi_stay_info,
    safe_parse_json,   # 模块5：LLM 输出 JSON 安全解析
    validate_plan,     # 模块4：行程物理校验
    extract_constraints,  # 模块4补充：从用户原话解析预算/时间窗约束
    locate_poi,         # 单点定位：处理“XX在哪/位置/地址”
)
# 模块3：双轨路由（规则前置 + 大模型兜底）
# ③ #18：新增交通意图前置信号（detect_transport_intent / detect_transport_mode），
# 纯规则、无新依赖；rule_route 旧接口与行为保持不变。
from core.routing import rule_route, detect_transport_intent, detect_transport_mode


# ======================================================================
# ③ #18 路由修复辅助：公共交通结果构造 / 起终点抽取 / 路线失败分类与留痕
# ======================================================================
def _extract_od(query: str) -> tuple[str, str]:
    """
    ③ #18：从“从 A 到 B”句式轻量抽取起终点（仅用于公共交通回答文案与驾车抽参兜底）。
    先剥掉交通方式词与常见诉求/语气词，避免“从延吉坐高铁到长春”把“坐高铁”吞进地名；
    抽取失败返回 ("", "")，不影响主流程。
    """
    q = str(query or "")
    # 剥词表：交通方式 + 路程诉求 + 礼貌/填充词（通用词，不含任何城市名）
    strip_words = (
        # 交通方式词（先剥长词，再剥乘坐动词，避免“坐高铁”残留“坐”字进地名）
        "高铁", "火车", "动车", "列车", "城际", "轻轨", "地铁", "飞机", "航班",
        "大巴", "客运", "长途汽车", "班车", "公交", "步行", "走路", "骑行",
        "自行车", "轮渡", "渡船", "自驾", "开车", "驾车", "驾驶", "打车",
        "出租车", "网约车", "乘坐", "搭乘", "坐", "乘", "搭",
        "大概", "大约", "多久", "多长时间", "几小时",
        "怎么走", "怎么去", "怎么到达", "路线", "车程", "距离", "多远",
        "多少公里", "高速", "需要", "请问", "帮我", "想", "一下",
    )
    for w in strip_words:
        q = q.replace(w, " ")
    m = re.search(
        r"从\s*([\u4e00-\u9fa5A-Za-z0-9·]{1,20}?)\s*到\s*([\u4e00-\u9fa5A-Za-z0-9·]{1,20}?)[，,。？?！!\s]*$",
        q.strip(),
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", ""


def _build_transit_result(query: str, params: dict) -> dict:
    """
    ③ #18：构造公共交通 / 非驾车意图的工具结果。
    - 不调用驾车工具、不套用 long_drive 时长阈值、need_human_review 恒为 False；
    - 当前图未接入实时高铁/公交工具（core.tools.get_route 未挂图且依赖地名坐标），
      因此走“显式说明 + 通用回答链”，明确告知用户不按驾车估算，并给出官方查询渠道建议。
    """
    params = params if isinstance(params, dict) else {}
    origin = str(params.get("origin", "") or "").strip()
    dest = str(params.get("destination", "") or "").strip()
    mode = detect_transport_mode(query) or "公共交通"
    if not origin or not dest:
        o2, d2 = _extract_od(query)
        origin = origin or o2
        dest = dest or d2
    od_text = f"{origin} → {dest}" if origin and dest else "当前起终点"
    text = (
        f"您询问的是{mode}出行（{od_text}）。当前系统未接入高铁/火车、公交/地铁等公共交通的"
        "实时班次、票价与耗时工具，因此不会按驾车路线估算时长或距离，也不会触发长途自驾人工审核。"
        f"建议通过 12306（铁路）、航空公司/客运站官方渠道或地图 App 查询{mode}班次、耗时与换乘方案，"
        "并可对比高铁/动车等公共交通方式后再决定出行。"
    )
    return {
        "tool_result": {
            "text": text,
            "transit": True,
            "mode": mode,
            "origin": origin,
            "destination": dest,
        },
        "need_human_review": False,
    }


def classify_route_failure(error_text: str) -> dict:
    """
    ③ #18：把 get_route_api 返回的错误文本分为可解释类别，并给出替代方案建议。
    - geocode_failed：起点/终点地名解析失败（地名写法/歧义），非瞬时，重试意义不大；
    - transient：网络/超时/接口异常，可重试；
    - no_route：高德明确未规划出驾车路线（无可达方案/参数问题）；
    - unknown：其余未分类错误。
    不写死任何城市名；建议统一指向“核对地名 / 稍后重试 / 公共交通替代”。
    """
    e = str(error_text or "")
    if "找不到起点或终点" in e or "地理编码" in e:
        return {
            "error_type": "geocode_failed",
            "retryable": False,
            "suggestion": "未能解析起点或终点地名，建议核对地名全称（如带“市/区/站”后缀）后重试；"
                          "若仍无法规划驾车路线，可改用高铁/动车、公交或地图 App 查询公共交通方案。",
        }
    if any(k in e for k in ("请求异常", "超时", "timeout", "Connection", "Max retries",
                            "timed out", "502", "503", "504")):
        return {
            "error_type": "transient",
            "retryable": True,
            "suggestion": "路线服务暂时异常（网络或接口超时），可稍后重试；"
                          "也可先通过高铁/动车或地图 App 查询替代出行方案。",
        }
    if "未能规划出路线" in e:
        return {
            "error_type": "no_route",
            "retryable": False,
            "suggestion": "未查询到可达的驾车路线，建议核对起终点或改用高铁/动车、大巴等公共交通方式出行。",
        }
    return {
        "error_type": "unknown",
        "retryable": False,
        "suggestion": "路线规划未成功，建议核对起终点后重试，或改用公共交通/高铁等替代方式。",
    }


def _record_route_event(payload: dict) -> None:
    """
    ③ #18：路线失败事件尽力而为追加写入 /app/state/route_events.jsonl
    （/app/state 已 bind-mount 到宿主 <project-root>\\state，可查可观测）。
    任何异常都不阻断主流程；不读取、不删除、不修改任何既有 state 文件。
    """
    try:
        base = Path("/app/state") if Path("/app").is_dir() else Path.cwd() / "state"
        base.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {"ts": datetime.now().isoformat(timespec="seconds"), **payload},
            ensure_ascii=False,
        )
        with open(base / "route_events.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:  # noqa: BLE001 - 留痕失败不得影响回答链路
        print(f"⚠️ [#18] 路线事件留痕失败（不阻断）：{e}")


# 记忆深合并：新抽取结果合并到已有记忆上，避免本轮未提到的字段被 null/空列表覆盖
def _merge_memory(base: dict, extra: dict) -> dict:
    merged = copy.deepcopy(base) if isinstance(base, dict) else {}
    for k, v in (extra or {}).items():
        if v is None:
            # 本轮没提到的字段保留旧值，不用 null 覆盖
            continue
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _merge_memory(merged[k], v)
        elif isinstance(v, list):
            # 非空列表才替换，空列表不覆盖已有偏好
            if v:
                merged[k] = v
        else:
            merged[k] = v
    return merged

# ===== #T3 跨会话记忆召回节点（图入口，纯规则 + 读画像，不调 LLM）=====
def memory_recall_node(state: AgentState):
    """进图第一步：读跨会话画像 → 合并请求偏好 → 召回与当前问题相关的偏好条目。

    产出：
      user_memory     合并后的完整画像（后续节点/落盘用）
      memory_context  只含"相关"条目的 prompt 片段（answer 节点注入，避免整份画像灌 prompt）
      memory_hits     召回明细 [{field,value,reason,text}]（可展示、可评测）
    失败降级：任何异常都返回原 state 的记忆，memory_context 置空，不阻断问答。
    """
    try:
        ctx = memory_mod.recall(profile_override=state.get("user_memory") or {},
                                query=state.get("user_query", ""),
                                user_id=state.get("user_id") or "default",
                                profile_id=state.get("profile_id") or "default")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [MEMORY] 召回失败，按原记忆继续：{e}")
        return {"memory_context": "", "memory_hits": []}
    hits = ctx.get("hits") or []
    print(f"🧠 [MEMORY] user={ctx.get('user_id')} 画像来源={ctx.get('profile_source')} 召回 {len(hits)} 条相关偏好")
    return {
        "user_memory": ctx.get("profile") or {},
        "memory_context": ctx.get("prompt_text") or "",
        "memory_hits": hits,
    }


#记忆抽取节点
def memory_extract_node(state: AgentState):
    # #P2-4 按需抽取：没有偏好/约束信号的问题（"延吉冷面是什么样的"）直接跳过，
    # 省掉 0.6~1.9s（这段耗时就发生在 [DONE] 之前，直接影响"回答完成"的观感）。
    _q = state.get("user_query") or ""
    if not _query_has(_q, _MEMORY_SIGNAL_KEYWORDS):
        try:
            metrics.inc("app_memory_extract_skipped_total", reason="no_signal")
        except Exception:  # noqa: BLE001
            pass
        print("🧠 [MEMORY] 本轮无偏好信号，跳过 LLM 抽取")
        return {}
    llm_memory = ChatOpenAI(
        model="deepseek-chat",
        api_key=os.getenv("DEEPSEEK_API_KEY"),
        base_url=DEEPSEEK_BASE_URL,
        temperature=0
    )
    prompt = """
读取用户这句话，提取用户旅游偏好，严格按照json格式输出，没有提到的字段保留原值，不要编造：
字段：
physical.can_climb: bool；physical.walk_level: low/normal/high；physical.motion_sickness: bool
preference.like_poi_type: list；preference.dislike_poi_type: list；preference.dislike_food: list（饮食忌口，例如不吃辣、不吃香菜，没有则空列表）
budget.daily_max: float or null（每日预算上限；如果用户说的是总预算或多日预算，不要自行折算，填 null）；companion: alone/family/elderly/child
用户输入：{query}
原有记忆：{old_memory}
只输出json，不要别的文字！
"""
    chain = ChatPromptTemplate.from_template(prompt) | llm_memory | StrOutputParser()
    # #P1 多用户：合并基准按用户取。
    #   default 用户：历史 memory.json（单机文件）继续作为底；
    #   其他用户：只读自己的 store 画像，绝不继承 memory.json（否则 A 的偏好会漏给 B）。
    _uid = state.get("user_id") or "default"
    # #生产化：一人多档画像（请求带 profileId），默认 default 档，行为与旧版一致
    _pid = state.get("profile_id") or "default"
    try:
        if _uid == "default" and _pid == "default":
            old_mem = load_memory()
        else:
            _prof = memory_mod.load_profile(user_id=_uid, profile_id=_pid)
            old_mem = {k: v for k, v in (_prof or {}).items() if not str(k).startswith("_")}
    except Exception as e:
        print(f"⚠️ 读取画像失败（user={_uid}），按空记忆处理：{e}")
        old_mem = {}
    base_mem = _merge_memory(old_mem, state.get("user_memory") or {})
    # 模块3：命中规则直回的寒暄没有可提取记忆，跳过 LLM 记忆抽取，直接透传
    if state.get("direct_reply"):
        return {"user_memory": base_mem}
    res_json = chain.invoke({"query": state["user_query"], "old_memory": base_mem})
    # 模块5：JSON 安全解析（正则清洗 Markdown + try-except 兜底），避免 ```json 包裹导致崩溃
    new_memory = safe_parse_json(res_json, default={})
    if not isinstance(new_memory, dict):
        print(f"❌ 记忆解析失败，已兜底为原有记忆，原始返回：{res_json}")
        # #P1 兜底也按用户写：default 走 memory.json，其他用户只写自己的画像行
        try:
            memory_mod.save_profile(
                {k: v for k, v in base_mem.items() if not str(k).startswith("_")},
                session_id=state.get("session_id", "") or "", user_id=_uid,
                profile_id=_pid,
            )
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [MEMORY] 兜底画像落库失败（不阻断）：{e}")
        return {"user_memory": base_mem}
    # 关键修复：合并到旧记忆后再落盘，避免多轮对话中本轮未提及的预算/同行人被清空
    merged_memory = _merge_memory(base_mem, new_memory)
    # #T3 跨会话画像：去掉内部 _meta 后同时写 store 画像与 memory.json（任一路失败不阻断）
    clean_memory = {k: v for k, v in merged_memory.items() if not str(k).startswith("_")}
    # #P1 落库统一走 save_profile：default 用户它内部会连 memory.json 一起写，
    # 其他用户只写自己的画像行（不再无条件写全局 memory.json）。
    try:
        memory_mod.save_profile(clean_memory, session_id=state.get("session_id", "") or "",
                                user_id=_uid, profile_id=_pid)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [MEMORY] 画像落库失败（不阻断）：{e}")
    return {"user_memory": merged_memory}

#偏好过滤节点
# ---------------------------------------------------------------- #P2-3/#P2-4 前置节点瘦身
# 问题（trace 实测）：一次"延吉冷面是什么样的"这类事实/科普问题，
#   memory_filter 会无脑调一次 LLM 重写检索上下文，耗时 2.6~2.7s，
#   而它后面的 budget/timeline/validate 都是 0s——首字 2.9s 里近 2.7s 花在这。
# 策略：
#   1) 只有命中规划词才走「记忆过滤→预算→时序→校验」，事实题直达 answer；
#   2) 记忆过滤改成规则裁剪 + 约束注入（core/memfilter.py），不再让 LLM 重写整段；
#      需要旧行为时设 MEMORY_FILTER_MODE=llm；
#   3) 记忆抽取按信号触发（MEMORY_SIGNAL_KEYWORDS），事实题收尾不再调 LLM。
from core.memfilter import (
    PLAN_KEYWORDS as _PLAN_KEYWORDS,
    RECO_KEYWORDS as _RECO_KEYWORDS,
    MEMORY_SIGNAL_KEYWORDS as _MEMORY_SIGNAL_KEYWORDS,
    query_has as _query_has,
    memory_is_actionable,
    rule_filter_context,
)


def needs_planning_chain(state: AgentState) -> bool:
    """是否值得走「记忆过滤 -> 预算 -> 时序 -> 校验」这条重链路。"""
    return _query_has(state.get("user_query") or "", _PLAN_KEYWORDS)


def memory_filter_node(state: AgentState):
    memory = state.get("user_memory")
    context = state["rag_context"]
    # 事实/科普类问题（不是推荐/规划）直接透传，省掉一次 LLM 调用
    if not _query_has(state.get("user_query") or "", _RECO_KEYWORDS + _PLAN_KEYWORDS):
        try:
            metrics.inc("app_memory_filter_skipped_total", reason="not_reco")
        except Exception:  # noqa: BLE001
            pass
        return {"rag_context": context}
    if not memory_is_actionable(memory):
        try:
            metrics.inc("app_memory_filter_skipped_total", reason="no_constraint")
        except Exception:  # noqa: BLE001
            pass
        return {"rag_context": context}

    mode = (os.getenv("MEMORY_FILTER_MODE") or "rule").strip().lower()
    if mode != "llm":
        new_ctx, dropped, n_notes = rule_filter_context(context, memory)
        try:
            metrics.inc("app_memory_filter_mode_total", mode="rule")
        except Exception:  # noqa: BLE001
            pass
        print(f"🧹 [MEMORY_FILTER] 规则过滤：剔除 {dropped} 行，约束 {n_notes} 条（0 LLM）")
        return {"rag_context": new_ctx}

    filter_prompt = f"""
下面是检索出来的景点信息，根据用户偏好过滤：
用户偏好：{memory}
规则：
1. 如果walk_level=low，删除爬山、长距离徒步景点
2. 如果can_climb=False，移除所有山地景点
3. 如果motion_sickness=True，优先推荐短途、公共交通方案，减少打车长途路线
4. 不要删除美食、室内点位
原始内容：{context}
只返回过滤之后的文本内容
"""
    try:
        metrics.inc("app_memory_filter_mode_total", mode="llm")
    except Exception:  # noqa: BLE001
        pass
    res = llm.invoke(filter_prompt)
    return {"rag_context": res.content}
#天气节点
def weather_filter_node(state: AgentState):
    query_date = state.get("query_date")
    print("=====进入天气节点=====")
    print("拿到的query_date：", query_date)
    weather_res = get_weather(date=query_date)
    print("天气工具返回结果：", weather_res)

    if weather_res.get("is_rain") is True:
        prompt = """
        当前查询当日延吉有大雨，把下面景点列表里的室外景点（帽儿山、户外公园）全部剔除，替换延吉室内景点：延边博物馆、延吉恐龙博物馆等室内点位
        原始rag内容：{rag_context}
        返回修改后的景点内容
        """
        res = llm.invoke(prompt.format(rag_context=state["rag_context"]))
        return {"rag_context": res.content, "weather_info": weather_res}
    return {"weather_info": weather_res}

# 预算校验节点
def budget_check_node(state: AgentState):
    limit = state.get("budget_limit")
    if limit is None:
        return state
    extract_prompt = ChatPromptTemplate.from_template("从下面文本提取所有景点名称，输出list：{rag_context}")
    # 模块5：安全解析，失败兜底为空列表，避免 Markdown 包裹导致 json.loads 崩溃
    name_list = safe_parse_json((extract_prompt | llm | StrOutputParser()).invoke({"rag_context": state["rag_context"]}), default=[])
    if not isinstance(name_list, list):
        name_list = []
    cost = calc_total_cost(name_list, 129.5, 42.8, 1)
    if cost > limit:
        reselect_prompt = f"""总花费{cost}超过预算{limit}，重新挑选低价POI组合，控制总价不超{limit}，输出新的景点介绍"""
        new_ctx = llm.invoke(reselect_prompt).content
        return {"rag_context": new_ctx}
    return state

#时序规划节点
def timeline_plan_node(state: AgentState):
    tw = state.get("time_window")
    if tw is None:
        return state
    extract_prompt = ChatPromptTemplate.from_template("从下面文本提取所有景点名称，输出list：{rag_context}")
    # 模块5：安全解析，失败兜底为空列表
    name_list = safe_parse_json((extract_prompt | llm | StrOutputParser()).invoke({"rag_context": state["rag_context"]}), default=[])
    if not isinstance(name_list, list):
        name_list = []
    poi_info = get_poi_stay_info(name_list)
    plan_prompt = f"""
    做旅游时序规划：
    可用时间窗口：{tw['start']} ~ {tw['end']}
    候选景点：{poi_info}
    规则：
    1. 景点之间通勤耗时调用高德驾车耗时
    2. 严格遵守每个景点停留时长
    3. 输出清晰时间轴
    """
    timeline = llm.invoke(plan_prompt).content
    return {"schedule_result": timeline}

# 模块4：行程物理校验节点（Runtime Validation）
def plan_validate_node(state: AgentState):
    """
    在时序规划生成方案后、最终回答前，用代码层校验预算 / 通勤 / 时间窗 / 点位数量。
    纯函数校验，不调用大模型；任何异常都不阻断主流程（降级为仅警告）。
    违规结果写入 state["validation"]，由 answer_node 在回答末尾提示打回。
    """
    schedule_result = state.get("schedule_result", "")
    budget = state.get("budget_limit")
    time_window = state.get("time_window")
    tool_result = state.get("tool_result", {}) or {}

    # 非规划链路（没有行程方案、也没有预算/时间窗约束）直接透传
    if not schedule_result and not budget and not time_window:
        return {"validation": {}}

    # 从工具结果里尽量拼高德真实通勤数据（兼容 get_route_api / calc_total_cost 的字段）
    amap_data = {}
    if isinstance(tool_result, dict):
        if "distance" in tool_result or "duration_hour" in tool_result:
            amap_data["distance"] = tool_result.get("distance")
            amap_data["duration_hour"] = tool_result.get("duration_hour")
        if "taxi_fee" in tool_result:
            amap_data["taxi_fee"] = tool_result.get("taxi_fee")
        if "distances" in tool_result:
            amap_data["distances"] = tool_result.get("distances")
        if "durations_min" in tool_result:
            amap_data["durations_min"] = tool_result.get("durations_min")

    # 时间窗字符串 "09:00-18:00" -> dict
    tw = None
    if isinstance(time_window, str) and "-" in time_window:
        try:
            s, e = time_window.split("-", 1)
            tw = {"start": s.strip(), "end": e.strip()}
        except Exception:
            tw = None
    elif isinstance(time_window, dict):
        tw = time_window

    # 本项目 timeline 输出为文本，先以文本方案做非空/预算/通勤校验
    plan = {"schedule": schedule_result} if schedule_result else {}
    try:
        validation = validate_plan(
            plan=plan,
            budget=budget if budget else None,
            amap_data=amap_data,
            time_window=tw,
            person_num=1,
            strict=False,
        )
    except Exception as e:
        validation = {
            "ok": True, "errors": [], "warnings": [f"校验节点异常已跳过：{e}"],
            "summary": "校验跳过",
        }
    print(f"🧪 [物理校验] {validation.get('summary')}")
    for err in validation.get("errors", []):
        print(f"   ❌ {err}")
    for w in validation.get("warnings", []):
        print(f"   ⚠️ {w}")
    return {"validation": validation}

#定义核心节点
# #P2-4 知识问答/攻略类信号词（仅用于 Router 的规则前置，命中即判 rag，不调 LLM）
_RAG_HINT_WORDS = (
    "是什么", "为什么", "介绍", "历史", "由来", "特色", "文化", "习俗",
    "好吃", "美食", "冷面", "烤肉", "拌饭", "米肠", "打糕", "明太鱼", "特产",
    "景点", "博物馆", "公园", "民俗", "朝鲜族", "攻略", "怎么玩", "好玩",
    "值得去", "推荐", "一日游", "两日游", "怎么安排",
)


def router_node(state: AgentState):
    query = state["user_query"]

    # ===== 模块3 双轨路由：规则前置（白名单 + 正则）=====
    # 高频简单意图（问候/致谢/天气）本地命中，不调用大模型做意图分类，路由耗时目标 <300ms；
    # 未命中返回 None，继续走下面的 LLM 分类（大模型兜底），原有逻辑保持不变。
    rule = rule_route(query)
    if rule is not None:
        print(f"⚡ [双轨路由] 命中规则={rule['rule']} intent={rule['intent']} 耗时={rule['elapsed_ms']:.2f}ms（未调用大模型分类）")
        route_out = {"intent": rule["intent"]}
        if rule.get("query_date"):
            route_out["query_date"] = rule["query_date"]
        if rule.get("direct_reply"):
            route_out["direct_reply"] = rule["direct_reply"]
        return route_out

    if "天气" in query:
        intent = "weather"
        query_date = None
        if "今天" in query:
            query_date = date.today().strftime("%Y-%m-%d")
        elif "明天" in query:
            query_date = (date.today() + timedelta(days=1)).strftime("%Y-%m-%d")
        elif "后天" in query:
            query_date = (date.today() + timedelta(days=2)).strftime("%Y-%m-%d")
        print(f"👉 [Router 节点] 识别到意图: {intent}, query_date={query_date}")
        return {"intent": intent, "query_date": query_date}

    # ③ #18 交通意图前置规则（通用信号，不写死城市名/问句黑名单；规则实现见 core/routing.py）：
    # - tool_transit：高铁/火车/飞机/公交/地铁/步行/骑行/轮渡等公共交通或非驾车意图，
    #   走显式说明回答链，绝不进入驾车工具、不套用 long_drive 时长阈值（修复 id14 误拦）；
    # - tool_route：开车/自驾/驾车/打车，或“从…到…”+路线诉求，先于下方 poi_location 的
    #   “怎么走/怎么去”正则命中，避免路线问句被单点定位抢走（修复 id6 漏拦）。
    # 旧 poi_location 正则与 LLM 分类逻辑原样保留（见下方代码，未删除）。
    transport = detect_transport_intent(query)
    if transport is not None:
        print(f"👉 [Router 节点] 交通规则命中：intent={transport['intent']} "
              f"mode={transport.get('mode')}（③#18 规则前置，未调用 LLM）")
        return {"intent": transport["intent"]}

    # 规则前置：单点定位问句，例如“延边大学在哪”“帽儿山位置”“民俗园地址”
    # 这类问题不是起点到终点的路线规划，也不是周边搜索，直接走 poi_location 分支。
    # 注：③#18 已在上方用交通规则拦截“从A到B+怎么走”的路线句，本正则保留给纯地点查询。
    if re.search(r"(在哪|在哪里|位置|地址|怎么走|怎么去|怎么到达)", query) and not re.search(r"(附近|周边)", query):
        print("👉 [Router 节点] 规则命中：单点定位意图 poi_location")
        return {"intent": "poi_location"}

    # 新增：地点/店铺的“人均、价格、评分、营业时间、电话”等详情追问。
    # 指代消解后这类句子通常已带具体店名（如“服务大楼的冷面人均多少钱”），
    # 走 poi_location 工具，由 locate_poi 调高德 extensions=all 取评分/人均。
    # 排除附近/周边（走 tool_nearby）以及路线/打车/门票等易混问题，避免抢意图。
    if re.search(r"(人均|多少钱|价格|价位|评分|几分|营业时间|几点开门|几点关门|联系电话|电话)", query) \
            and not re.search(r"(附近|周边|路线|怎么走|怎么去|打车|车费|路费|机票|火车票|门票)", query):
        print("👉 [Router 节点] 规则命中：地点详情/人均评分意图 poi_location")
        return {"intent": "poi_location"}

    # #P2-4 规则前置：明显的"知识问答/攻略介绍"句直接判 rag，省掉一次 0.3~1.3s 的 LLM 分类。
    # 放在交通/定位/详情规则之后，确保"怎么去""在哪""人均多少"仍走各自工具分支。
    if _query_has(query, _RAG_HINT_WORDS) and not re.search(
            r"(附近|周边|人均|多少钱|门票|车费|路费|几点|电话)", query):
        print("👉 [Router 节点] 规则命中：知识问答/攻略解释意图 rag（未调用 LLM）")
        return {"intent": "rag"}

    prompt = f"""判断用户这句话属于哪一类，只输出一个单词，不要解释、不要标点：
chat：日常闲聊问好
rag：延吉旅游攻略、景点介绍、美食推荐介绍
tool_route：问怎么去、路线规划、驾车/自驾/打车交通
tool_transit：高铁/火车/动车/飞机/大巴/公交/地铁/步行/骑行/轮渡等公共交通或非驾车出行咨询
tool_nearby：附近有什么、周边找饭店景点
poi_location：问某个地点/店铺在哪、位置、地址，或人均多少钱、评分、营业时间、电话等具体信息
用户输入：{query}
只返回分类单词："""
    try:
        resp = llm.invoke(prompt)
        intent = resp.content.strip().lower()
        # ③ #18：allow_intent 增加 tool_transit（规则前置通常已拦截，此处为 LLM 兜底一致性）
        allow_intent = {"chat", "rag", "tool_route", "tool_transit", "tool_nearby", "poi_location"}
        if intent not in allow_intent:
            intent = "chat"
    except Exception as e:
        print(f"Router LLM异常: {e}")
        intent = "chat"

    print(f"👉 [Router 节点] 识别到意图: {intent}")
    return {"intent": intent}

def rag_search_node(state: AgentState):
    query = state["user_query"]
    citations = []
    try:
        context = rag_search(query)  # ✅ 这里调用rag.py里面的rag_search函数，崩溃就在这里
        if not context or len(context.strip()) < 3:
            context = "知识库没有找到相关内容"
        # #P1 引用：取最近一次检索的元数据（来源/片段/相似度），随 state 传到 answer 与前端
        try:
            from core.rag import get_last_citations
            citations = get_last_citations()
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [RAG 节点] 读取引用失败（不阻断）：{e}")
    except Exception as e:
        print(f"RAG检索异常，{e}")  # 🎯 重点！看终端这里打印出来的e是什么！
        context = "检索知识库失败，请稍后重试"
    print(f"🐟 [RAG 节点] 检索到上下文: {context[:20]}...（引用 {len(citations)} 条）")
    # #T2 真流式：检索在生成之前，引用帧先于正文推给前端（无 sink 时为空操作）
    if citations:
        streaming.emit_event("citations", {"citations": citations})
    return {"rag_context": context, "citations": citations}

def constraint_parse_node(state: AgentState):
    """
    模块4 前置节点（纯规则、不调 LLM、不联网）：
    从用户原话解析预算 budget_limit 与时间窗 time_window，写入 state，
    接通下游 budget_check_node（预算估算/重选）、timeline_plan_node（时间轴）、
    plan_validate_node（物理校验）。
    解析不到任何约束时返回空 dict，LangGraph 不会覆盖其它 state，普通问答行为不变。
    """
    query = state.get("user_query", "")
    try:
        constraints = extract_constraints(query)
    except Exception as e:
        print(f"⚠️ [约束解析] 节点异常已跳过：{e}")
        constraints = {}
    if constraints:
        print(f"🧭 [约束解析] 提取到行程约束：{constraints}")
    # 只返回命中的字段（budget_limit / time_window），未命中则返回 {}
    return constraints

def _extract_location_keyword(query: str) -> str:
    """从单点定位问句里尽量剥掉疑问词，保留地点名；失败时返回原句。"""
    q = (query or "").strip()
    q = re.sub(r"[？?！!。\s]+$", "", q)
    q = re.sub(r"^(请问|麻烦|帮我|帮我查一下|查一下|找一下)", "", q)
    q = re.sub(r"(在哪|在哪里|位置|地址|怎么走|怎么去|怎么到达|具体位置|具体地址)$", "", q)
    # 新增：剥掉“人均多少钱 / 价格 / 评分 / 营业时间 / 电话”等追问后缀，
    # 只把店铺/地点名交给高德检索（例：服务大楼的冷面人均多少钱 -> 服务大楼的冷面）
    q = re.sub(
        r"(人均(?:多少钱|多少|价格)?|多少钱|价格|价位|评分|几分|营业时间|几点开门|几点关门|联系电话|电话)$",
        "", q
    )
    # 新增：去掉剥离疑问/价格词后残留的结构助词与语气助词（如“…店的”“…呢”）
    q = re.sub(r"[的了呢吧啊吗嘛呀哦\s]+$", "", q)
    return q.strip() or query.strip()


def tool_node(state: AgentState):
    intent = state["intent"]
    query = state["user_query"]

    # 单点定位：直接按地点名调高德 POI 搜索，不做起点/终点路线规划。
    if intent == "poi_location":
        keyword = _extract_location_keyword(query)
        print(f"👉 [Tool 节点] 单点定位: {keyword}")
        loc = locate_poi(keyword, city="延吉")
        if loc.get("found"):
            return {
                "tool_result": loc,
                "map_url": loc.get("map_url", ""),
                "need_human_review": False,
            }
        return {"tool_result": loc, "map_url": "", "need_human_review": False}

    extract_prompt = f"""从用户输入中提取关键信息，只返回 JSON 格式。
用户输入：{query}
如果是问路线，返回格式：{{"origin": "起点", "destination": "终点"}}
如果是问周边，返回格式：{{"location": "地点", "keyword": "搜索词"}}
如果没有提取到，原样返回空字符串。"""
    try:
        res = llm.invoke(extract_prompt)
        # 模块5：安全解析（内部已做 ```json/``` 清洗与兜底），替代手写 replace + json.loads
        params = safe_parse_json(res.content, default={})
        if not isinstance(params, dict):
            params = {}
    except Exception as e:
        print(f"参数提取失败: {e}")
        # ③ #18：公共交通意图不依赖 LLM 抽参，抽参失败也走显式说明链，不返回“无法提取地点信息”
        if intent == "tool_transit":
            return _build_transit_result(query, {})
        return {"tool_result": {"error": "无法提取地点信息"}, "need_human_review": False}

    # ③ #18：公共交通 / 非驾车意图分支（位于驾车路线分支之前）。
    # 不调用 get_route_api、不计算驾车时长、need_human_review 恒 False，
    # 从根上避免“坐高铁…多久”被驾车 4.7h 阈值误拦（id14）。
    if intent == "tool_transit":
        return _build_transit_result(query, params)

    if intent == "tool_route":
        origin = str(params.get("origin", "") or "").strip()
        dest = str(params.get("destination", "") or "").strip()
        # ③ #18：LLM 抽参缺失时，用“从A到B”规则抽取兜底（id6 类句式），再缺起点才默认延吉
        if not origin or not dest:
            od_o, od_d = _extract_od(query)
            origin = origin or od_o
            dest = dest or od_d
        # ③ #18：起点仍缺失时，以本助手服务城市“延吉”作为可解释默认起点兜底
        # （服务默认值，不是城市名黑名单；仅起点缺失时启用，终点仍须由用户给出）。
        if not origin:
            origin = "延吉"
        print(f"👉 [Tool 节点] 规划路线: {origin} -> {dest}")
        res = get_route_api(origin, dest)
        if "error" in res:
            # ③ #18 路线失败分支：区分“明确无路线/地名解析失败”与“瞬时失败/超时/歧义”，
            # 结构化打印 [ROUTE_FAIL] 事件并追加 /app/state/route_events.jsonl 留痕，
            # 不再静默直接兜底；同时给出公共交通/高铁替代建议，由 answer_node 渲染。
            # 说明：失败分支不自动触发 long_drive 审核，避免瞬时网络失败制造新 FP；
            # 长距离风险审核仅在成功拿到驾车时长后由 duration > 3.0 触发（原逻辑保留）。
            fail_info = classify_route_failure(res.get("error", ""))
            print(f"[ROUTE_FAIL] event=route_failure origin={origin} dest={dest} "
                  f"error_type={fail_info['error_type']} retryable={fail_info['retryable']} "
                  f"raw={res.get('error', '')}")
            _record_route_event({
                "event": "route_failure",
                "origin": origin,
                "destination": dest,
                "error": res.get("error", ""),
                **fail_info,
            })
            res = dict(res)
            res["origin"] = origin
            res["destination"] = dest
            res.update(fail_info)
            return {"tool_result": res, "need_human_review": False}
        # 新增：把起终点写入工具结果，供前端人工审核卡片展示
        res = dict(res)
        res["origin"] = origin
        res["destination"] = dest
        duration = res["duration_hour"]
        need_review = duration > 3.0
        return {"tool_result": res, "need_human_review": need_review}

    elif intent == "tool_nearby":
        loc = params.get("location", "")
        kw = params.get("keyword", "")
        print(f"👉 [Tool 节点] 周边搜索: {loc} 附近的 {kw}")
        res_text = search_nearby_api(loc, kw)
        return {"tool_result": {"text": res_text}, "need_human_review": False}

def human_review_node(state: AgentState):
    """
    人工审核节点（前端两阶段确认版）。
    - 首次进入（前端尚未给结论）：不再硬编码 confirm=False，而是标记 review_pending，
      由 review_pause_node 结束本轮，把审核信息经 SSE 发给前端，等待用户点【确认/取消】。
    - 前端二次请求带回 review_resolved=True 与 human_confirm=True/False：尊重用户结论，
      直接进入 answer 节点（确认则正常给路线；取消则走“长途不推荐/建议替代交通”话术）。
    """
    # 前端已带回审核结论：尊重用户选择，不再自动拦截
    if state.get("review_resolved"):
        approved = bool(state.get("human_confirm", False))
        print(f"👉 [人工审核] 收到前端结论 approved={approved}，进入回答节点")
        return {"human_confirm": approved, "review_pending": False}

    print("\n" + "=" * 40)
    print("⚠️ 触发人工审核（路线过长，判定跨市/长时间驾驶），暂停等待前端确认")
    print(f"路线方案: {state.get('tool_result', {}).get('text')}")
    # 仅标记待审核，不写死 human_confirm；是否放行交给前端按钮
    return {"need_human_review": True, "review_pending": True}


def review_pause_node(state: AgentState):
    """审核暂停节点：把待确认路线组装成 review_info，本轮到此结束（END）。
    fastapi_server 识别 review_pending 后，通过 SSE 把审核卡片数据推给前端。"""
    tool_res = state.get("tool_result", {}) or {}
    duration_hour = tool_res.get("duration_hour")
    review_info = {
        "reason": "long_drive",
        "title": "长途自驾路线需要人工确认",
        "origin": tool_res.get("origin", ""),
        "destination": tool_res.get("destination", ""),
        "duration_hour": duration_hour,
        "detail": tool_res.get("text", "") or "该路线自驾时间较长，请确认是否继续。",
        "suggestion": "自驾时长超过 3 小时，建议优先考虑高铁/动车或其他交通方式；如确认自驾，请注意休息与路况。",
    }
    print(f"⏸️ [人工审核] 已暂停，等待前端确认：{review_info['origin']} -> {review_info['destination']}")

    # ===== #11 真中断：启用 SqliteSaver 时用 LangGraph interrupt() 挂起 =====
    # interrupt(review_info) 会把审核卡片信息写入 checkpoint 并抛出 GraphInterrupt，
    # 图在本节点暂停、本轮 invoke 返回（含 __interrupt__）；
    # 第二阶段 fastapi_server 用 Command(resume={"approved": bool}) 从断点续跑，
    # 本节点重新执行时 interrupt() 返回 resume 字典，据此放行/取消。
    # 注意：GraphInterrupt 是 Exception 子类，必须先显式 re-raise，
    # 否则会被下面的 except Exception 吞掉导致中断失效。
    if INTERRUPT_ENABLED and interrupt is not None:
        try:
            resume_value = interrupt(review_info)
        except GraphInterrupt:
            raise
        except Exception as e:  # noqa: BLE001 - interrupt 本身异常时回退旧暂停路径
            print(f"⚠️ [#11] interrupt 调用异常，回退旧 END 暂停路径：{e}")
            return {"review_pending": True, "review_info": review_info}
        approved = bool((resume_value or {}).get("approved", False))
        print(f"▶️ [#11] 中断恢复，用户结论 approved={approved}，进入 answer 节点")
        # 恢复后标记已解决，review_pause_branch 据此路由到 answer（而非 END）
        return {
            "review_pending": False,
            "review_resolved": True,
            "human_confirm": approved,
            "review_info": review_info,
        }

    # 旧路径（无 checkpointer / 中断不可用）：组装信息后结束本轮，
    # 由 fastapi_server 模块级 _PENDING_REVIEWS 内存字典 + review_id 两阶段恢复。
    return {"review_pending": True, "review_info": review_info}


def review_after_node(state: AgentState):
    """human_review 之后的分流：前端已给结论 -> answer；否则 -> review_pause 暂停。"""
    if state.get("review_resolved"):
        return "answer"
    return "review_pause"

def answer_node(state: AgentState):
    query = state["user_query"]

    # 模块3：规则通道命中的高频简单意图，直接返回固定话术，不再调用大模型生成
    direct_reply = state.get("direct_reply")
    if direct_reply:
        print("⚡ [双轨路由] 规则直回，跳过 LLM 回答生成")
        return {"messages": [HumanMessage(content=query), AIMessage(content=direct_reply)]}

    rag_ctx = state.get("rag_context", "")
    tool_res = state.get("tool_result", {})
    mem = state.get("user_memory", {}) or {}
    # #13 兜底：若进图时未带记忆（如直接调用 graph / 旧调用方），从 memory.json 载入全局偏好注入 prompt
    if not mem:
        try:
            mem = load_memory() or {}
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ answer_node 载入 memory.json 失败，按空记忆处理：{e}")
            mem = {}
    confirm = state.get("human_confirm", False)
    weather_info = state.get("weather_info", {})

    info_parts = []
    if rag_ctx:
        info_parts.append(f"知识库资料：{rag_ctx}")
    if weather_info:
        info_parts.append(f"天气信息：{weather_info}")

    if tool_res:
        if state.get("need_human_review") and not confirm:
            info_parts.append("工具查询结果：路线自驾时长超过3小时，长途自驾不推荐，考虑高铁或者其他交通方式。")
        elif tool_res.get("found") is False:
            info_parts.append(f"工具查询失败：{tool_res.get('text') or tool_res.get('error', '未查到地点')}")
        elif "error" in tool_res:
            info_parts.append(f"工具查询失败：{tool_res['error']}")
            # ③ #18：路线失败分类后的可解释替代建议（核对地名 / 稍后重试 / 高铁等公共交通）
            if tool_res.get("suggestion"):
                info_parts.append(f"替代建议：{tool_res['suggestion']}")
        else:
            info_parts.append(f"工具查询结果：{tool_res.get('text', str(tool_res))}")

    if mem.get("motion_sickness"):
        info_parts.append("用户偏好记忆：用户晕车，优先推荐公共交通，避免长时间自驾。")
    # 多轮记忆注入：同行人、节奏、饮食忌口、预算，让最终回答真正用上持久化画像
    if mem.get("companion"):
        info_parts.append(f"用户同行人：{mem['companion']}，推荐节奏与项目需适配（如带老人则放慢、少爬山）。")
    pref = mem.get("preference") or {}
    if pref.get("dislike_food"):
        info_parts.append(f"用户饮食忌口：{pref['dislike_food']}，推荐餐饮时主动避开或提示可免辣/免忌口，不要推荐忌口食材。")
    if pref.get("dislike_poi_type"):
        info_parts.append(f"用户不感兴趣的景点类型：{pref['dislike_poi_type']}。")
    # #13 补齐：喜欢的景点/美食类型也显式注入 prompt（原逻辑只注入了忌口/不喜欢/同行人/预算）
    if pref.get("like_poi_type"):
        info_parts.append(f"用户喜欢的景点/美食类型：{pref['like_poi_type']}，推荐时优先考虑。")
    budget_mem = mem.get("budget") or {}
    if budget_mem.get("daily_max"):
        info_parts.append(f"用户每日预算上限约：{budget_mem['daily_max']} 元。")
    # 设置面板：自定义导游指令（前端设置保存，随请求 user_memory 传入，每轮真实注入回答 prompt）
    ci = mem.get("custom_instruction")
    if ci:
        info_parts.append(f"用户自定义指令（必须遵守）：{ci}")

    # #T3 相关记忆：只注入与当前问题相关的画像条目（由 memory_recall 节点产出，含命中理由）
    mem_ctx = state.get("memory_context") or ""
    if mem_ctx:
        info_parts.append(f"与本问题相关的历史偏好（跨会话记忆）：\n{mem_ctx}")

    info_text = "\n".join(info_parts) if info_parts else "暂无额外资料"

    # 单点定位成功时，参考信息已经是高德返回的地址/坐标，要求直接转述，避免模型仍按“未查到”回答
    if tool_res and tool_res.get("found"):
        answer_prompt = f"""你是延吉文旅智能导游。根据下面高德定位结果回答用户问题。
用户问题：{query}
定位结果：
{info_text}
要求：
1. 直接告诉用户查到的名称、地址和位置；
2. 口语自然，简短易懂；
3. 不要说“查不到”“暂时没有信息”，不要编造地址；
4. 不要主动推荐路线，除非用户继续问怎么走。
"""
    else:
        answer_prompt = f"""你是延吉文旅智能导游。根据下面信息回答用户问题。
用户问题：{query}
参考信息：
{info_text}
要求：口语自然，简短易懂，如果没有资料就如实说不知道，不要编造。
"""
    # ===== #T2 真流式：有 SSE sink 时逐 token 输出，否则回退一次性 invoke =====
    # 注意：定位类问题（tool_res.found）答案会被工具文本覆盖，不适合边生成边推，
    # 因此这类请求不流式，交给 SSE 侧做分片兜底，保证用户最终看到的与落库一致。
    location_override = bool(tool_res and tool_res.get("found"))
    answer_text = ""
    streamed = False
    t_llm0 = time.perf_counter()
    if streaming.has_sink() and not location_override:
        pieces = []
        try:
            for chunk in llm_answer.stream(answer_prompt):
                piece = getattr(chunk, "content", "") or ""
                if not piece:
                    continue
                pieces.append(piece)
                streaming.emit_token(piece)
            answer_text = "".join(pieces).strip()
            streamed = bool(answer_text)
        except Exception as e:  # noqa: BLE001  流式失败回退一次性生成，绝不抛给用户
            print(f"⚠️ [STREAM] 流式生成失败，回退一次性 invoke：{e}")
            pieces = []
    if not streamed:
        try:
            final_resp = llm_answer.invoke(answer_prompt)
            answer_text = final_resp.content
        except Exception as e:
            answer_text = f"抱歉，生成回答时出了点问题：{e}"
    obs.record_stage("llm:answer", time.perf_counter() - t_llm0,
                     streamed=streamed, chars=len(answer_text or ""))

    # 模块4：若行程物理校验存在错误，在回答末尾追加拦截提示（违规打回，提醒调整）
    validation = state.get("validation", {}) or {}
    if validation.get("errors"):
        err_lines = "\n".join(f"- {e}" for e in validation["errors"])
        extra = f"\n\n⚠️ 行程物理校验未通过（建议调整后重新规划）：\n{err_lines}"
        answer_text += extra
        if streamed:
            streaming.emit_token(extra)

    # 单点定位成功时，把地图链接写入 state，供后端 / 前端展示地图
    map_url = state.get("map_url", "") or (tool_res.get("map_url", "") if tool_res else "")

    # 定位类问题：工具已查到结构化地点，直接使用工具文本作为回答，
    # 避免大模型忽略参考信息后仍输出“查不到”。
    if tool_res and tool_res.get("found"):
        location_text = tool_res.get("text", "")
        if location_text:
            answer_text = location_text

    return {"messages": [HumanMessage(content=query), AIMessage(content=answer_text)], "map_url": map_url}

def route_condition(state: AgentState):
    return state["intent"]

def weather_only_node(state: AgentState):
    """只处理天气查询，不走RAG、不走其他工具"""
    # 这里直接调用天气工具，你之前写好的天气逻辑搬进来
    from core.tools import get_weather
    # 模块3：优先用路由解析出的 query_date；缺失时默认查今天。
    # 修复：原先把整句 user_query 当 date 传入，会匹配不到 fxDate 而返回“没有找到该日期天气”。
    query_date = state.get("query_date") or date.today().strftime("%Y-%m-%d")
    weather_res = get_weather(date=query_date)
    return {
        "tool_result": weather_res,
        "weather_info": weather_res
    }

#构建 LangGraph
builder = StateGraph(AgentState)
# #T1 所有节点统一包一层 trace 计时（只加日志与阶段记录，不改变返回值/异常语义）
def _tn(name, fn):
    return obs.traced_node(name)(fn)

builder.add_node("memory_recall", _tn("memory_recall", memory_recall_node))  # #T3 跨会话记忆召回（入口）
builder.add_node("router", _tn("router", router_node))
builder.add_node("rag_search_node", _tn("rag_search", rag_search_node))
builder.add_node("constraint_parse", _tn("constraint_parse", constraint_parse_node))  # 模块4补充：预算/时间窗约束解析
builder.add_node("tool_node", _tn("tool", tool_node))
builder.add_node("human_review", _tn("human_review", human_review_node))
builder.add_node("review_pause", _tn("review_pause", review_pause_node))  # 新增：审核暂停节点（等待前端确认）
builder.add_node("answer", _tn("answer", answer_node))
builder.add_node("memory_extract", _tn("memory_extract", memory_extract_node))
builder.add_node("memory_filter", _tn("memory_filter", memory_filter_node))
builder.add_node("weather_filter", _tn("weather_filter", weather_filter_node))
builder.add_node("budget_check", _tn("budget_check", budget_check_node))
builder.add_node("timeline_plan", _tn("timeline_plan", timeline_plan_node))
builder.add_node("plan_validate", _tn("plan_validate", plan_validate_node))
builder.add_node("weather_only_node", _tn("weather_only", weather_only_node))
builder.add_conditional_edges(
    "router",
    route_condition,
    {
        "weather": "weather_only_node",
        "chat": "answer",
        "rag": "rag_search_node",
        "tool_route": "tool_node",
        # ③ #18：公共交通/非驾车意图同样进入 tool_node，由 tool_node 内 tool_transit 分支处理
        "tool_transit": "tool_node",
        "tool_nearby": "tool_node",
        "poi_location": "tool_node"
    }
)
# ======================================================

builder.set_entry_point("memory_recall")
# #T3：先做跨会话记忆召回，再走原有路由（router 及之后的分支/边全部不变）
builder.add_edge("memory_recall", "router")

def route_condition(state: AgentState):
    intent = state["intent"]
    if intent == "weather":
        # return "weather_direct_answer"
        return "weather"
    elif intent == "chat":
        # return "answer"
        return "chat"
    elif intent == "rag":
        # return "rag_search_node"
        return "rag"
    elif intent == "tool_route":
        # return "tool_node"
        return "tool_route"
    elif intent == "tool_transit":
        # ③ #18：公共交通意图进入 tool_node（与上方条件边映射保持一致）
        return "tool_transit"
    elif intent == "tool_nearby":
        # return "tool_node"
        return "tool_nearby"
    elif intent == "poi_location":
        return "poi_location"
    else:
        # return "answer"
        return "chat"

# RAG链路：rag_search_node → constraint_parse → memory_filter → budget_check → timeline_plan → plan_validate → answer
# 模块4补充：在检索后、记忆过滤前插入约束解析节点（纯规则，缺失约束时透传，不影响原流程）
# #P2-3：约束解析后按"是否需要规划链"分流——事实/科普问题直接进 answer，
#   规划类问题继续走 记忆过滤 → 预算 → 时序 → 校验（原链路一字未改）。
def after_constraint(state: AgentState):
    return "plan" if needs_planning_chain(state) else "answer"

builder.add_edge("rag_search_node", "constraint_parse")
builder.add_conditional_edges(
    "constraint_parse", after_constraint,
    {"plan": "memory_filter", "answer": "answer"},
)
builder.add_edge("memory_filter", "budget_check")
builder.add_edge("budget_check", "timeline_plan")
builder.add_edge("timeline_plan", "plan_validate")
builder.add_edge("plan_validate", "answer")

builder.add_edge("weather_only_node", "answer")
builder.add_edge("weather_filter", "answer")

# tool分支
def tool_branch(state: AgentState):
    if state.get("need_human_review"):
        return "human_review"
    return "answer"
builder.add_conditional_edges("tool_node", tool_branch, {"human_review":"human_review", "answer":"answer"})
# 新增：human_review 后按“是否已收到前端结论”分流：已确认->answer；未确认->review_pause->END
builder.add_conditional_edges(
    "human_review",
    review_after_node,
    {"answer": "answer", "review_pause": "review_pause"}
)
# #11：review_pause 出边改为条件路由——
#   中断恢复后节点返回 review_resolved=True -> answer（继续生成最终回答）；
#   旧内存两阶段路径（无 checkpointer）返回 review_pending=True -> END（本轮暂停）。
def review_pause_branch(state: AgentState):
    if state.get("review_resolved"):
        return "answer"
    return "end"
builder.add_conditional_edges(
    "review_pause",
    review_pause_branch,
    {"answer": "answer", "end": END}
)
# 旧直连边（无中断时 review_pause 直接结束本轮），注释保留：
# builder.add_edge("review_pause", END)

# answer之后提取记忆收尾
builder.add_edge("answer", "memory_extract")
builder.add_edge("memory_extract", END)

# ===== #11 SqliteSaver checkpointer（可选，失败降级无状态编译）=====
# 启用后 graph.invoke 支持 config={"configurable":{"thread_id": session_id}}，
# review_pause 节点的 interrupt() 断点与状态写入 /app/state/checkpoints.db，
# 容器 restart / 重建后仍可凭 thread_id + Command(resume=...) 续跑。
CHECKPOINTER = None
INTERRUPT_ENABLED = False
# #23 分布式化：可选 PostgresSaver 分支。启用条件：
#   STATE_BACKEND=postgres 且 CHECKPOINTER_BACKEND=postgres；或
#   STATE_BACKEND=postgres、CHECKPOINTER_BACKEND 未显式设置且已配置 DATABASE_URL。
# 默认（未设置上述变量）_use_pg_ckpt=False，仍走下方原 SqliteSaver 分支，行为不变。
_ckpt_state_backend = (os.getenv("STATE_BACKEND") or "sqlite").strip().lower()
_ckpt_backend = (os.getenv("CHECKPOINTER_BACKEND") or "").strip().lower()
_use_pg_ckpt = (
    _ckpt_backend == "postgres"
    or (
        _ckpt_state_backend == "postgres"
        and _ckpt_backend == ""
        and bool((os.getenv("DATABASE_URL") or "").strip())
    )
)
try:
    # ---- #23 可选 PostgresSaver（显式启用；失败回退 sqlite，不阻断启动）----
    if _use_pg_ckpt:
        try:
            CHECKPOINTER = _build_postgres_checkpointer()
            INTERRUPT_ENABLED = True
            print("✅ [#P1] PostgresSaver checkpointer 已启用（连接池，支持多实例/多进程）")
        except Exception as pg_err:  # noqa: BLE001 - PG 不可用回退 SqliteSaver
            print(f"⚠️ [#23] PostgresSaver 初始化失败，回退 SqliteSaver：{pg_err}")
            CHECKPOINTER = None
            INTERRUPT_ENABLED = False
    # ---- #11 原 SqliteSaver 分支（默认路径；PG 未启用或失败时执行，原样保留）----
    if CHECKPOINTER is None and _HAS_CHECKPOINT_SQLITE:
        import sqlite3 as _sqlite3
        _ckpt_path = _checkpoint_db_path()
        os.makedirs(os.path.dirname(_ckpt_path), exist_ok=True)
        # check_same_thread=False：FastAPI 线程池多线程复用同一连接；
        # SqliteSaver 内部自带 threading.Lock 保证串行写。
        _ckpt_conn = _sqlite3.connect(_ckpt_path, check_same_thread=False, timeout=30)
        CHECKPOINTER = SqliteSaver(_ckpt_conn)
        CHECKPOINTER.setup()
        INTERRUPT_ENABLED = True
        print(f"✅ [#11] SqliteSaver checkpointer 已启用：{_ckpt_path}")
    elif CHECKPOINTER is None:
        print("ℹ️ [#11] 未启用 checkpointer，人工审核走旧内存两阶段降级路径")
except Exception as e:  # noqa: BLE001 - 初始化失败不阻断后端启动
    print(f"⚠️ [#11] checkpointer 初始化失败，降级为无 checkpointer 编译：{e}")
    CHECKPOINTER = None
    INTERRUPT_ENABLED = False


def get_graph_config(session_id: str = ""):
    """返回带 thread_id 的 invoke config；无 checkpointer 或无 session_id 时返回 None。"""
    if not INTERRUPT_ENABLED or not session_id:
        return None
    return {"configurable": {"thread_id": str(session_id)}}


if CHECKPOINTER is not None:
    graph = builder.compile(checkpointer=CHECKPOINTER)
else:
    # 旧编译方式（无 checkpointer），原写法保留：
    graph = builder.compile()
