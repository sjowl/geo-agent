# -*- coding: utf-8 -*-
"""
core/routing.py
================
模块 3：双轨路由机制（规则前置 + 大模型兜底）

设计思路（对应面试话术）：
- 高频简单意图（问候、致谢、告别、天气）走「白名单 + 正则」本地规则通道，
  不调用大模型做意图分类，路由耗时通常在毫秒级（设计目标 < 300ms）。
- 规则未命中的复杂问题，再交给 LangGraph / LLM 动态编排（大模型兜底）。

本模块只依赖标准库（re / time / datetime），不加载任何模型，可独立单元测试。
"""

import re
import time
from datetime import datetime, timedelta

# ----------------------------------------------------------------------
# 1) 精确白名单：归一化（去空格/标点、转小写）后完全相等才命中
#    key 统一小写，中文不受影响；value 为直接返回的固定话术
# ----------------------------------------------------------------------
WHITELIST = {
    "你好": "您好！我是延吉文旅智能导游，想去哪玩、吃什么、天气如何都可以问我～",
    "您好": "您好！我是延吉文旅智能导游，很高兴为您服务～",
    "hi": "Hi！我是延吉文旅智能导游，请问想了解延吉的什么？",
    "hello": "Hello！我是延吉文旅智能导游，请问想了解延吉的什么？",
    "嗨": "嗨！我是延吉文旅智能导游，请问想了解延吉的什么？",
    "哈喽": "哈喽！我是延吉文旅智能导游，请问想了解延吉的什么？",
    "在吗": "我在的，请问有什么可以帮您？",
    "在么": "我在的，请问有什么可以帮您？",
    "谢谢": "不客气，祝您在延吉玩得开心！",
    "感谢": "不客气，祝您旅途愉快！",
    "多谢": "不客气，祝您旅途愉快！",
    "再见": "再见！欢迎下次再来延吉～",
    "拜拜": "拜拜！期待您再次光临延吉～",
}

# 强文旅/检索词：即使句子里出现“天气”等词，只要同时出现这些词，就不拦截，交给 RAG/LLM
# 例：“延吉天气好的景点推荐” 主体是景点推荐，不能被天气规则抢走
RAG_HINT_WORDS = (
    "景点", "攻略", "推荐", "美食", "好玩", "路线", "行程",
    "怎么去", "门票", "住宿", "酒店", "打卡", "玩法",
)

# ----------------------------------------------------------------------
# 2) 正则规则：(编译后的正则, 意图)
#    weather      -> 走天气工具节点（不进大模型分类）
#    chat_direct  -> 命中纯寒暄，直接用白名单话术回复
# ----------------------------------------------------------------------
RULE_PATTERNS = [
    # 天气 / 气温 / 穿衣：命中后交给 get_weather 工具，不调用 LLM
    (re.compile(r"(天气|气温|多少度|冷不冷|热不热|下雨|会不会下|穿什么|几度)"), "weather"),
    # 纯问候/寒暄短句（整句就是问候，允许末尾标点/语气词）
    (re.compile(r"^(你好|您好|hi|hello|嗨|哈喽|在吗|在么|谢谢|感谢|多谢|再见|拜拜)[!！。.~～\s呀啊哦呢吧嘛]*$", re.IGNORECASE), "chat_direct"),
]

# 天气日期词（与 agent.py 原有逻辑保持一致：今天/明天/后天）
_DATE_WORDS = {
    "今天": 0, "今日": 0,
    "明天": 1, "明日": 1,
    "后天": 2,
}


def _normalize(query: str) -> str:
    """归一化：去首尾空白、转小写、去掉首尾标点，便于白名单精确匹配。"""
    if query is None:
        return ""
    s = str(query).strip().lower()
    s = re.sub(r"^[\s!！。.?？~～,，、]+|[\s!！。.?？~～,，、]+$", "", s)
    return s


def _parse_query_date(query: str):
    """从天气问句里解析 今天/明天/后天，返回 YYYY-MM-DD；没有则返回 None。"""
    for word, offset in _DATE_WORDS.items():
        if word in query:
            return (datetime.now() + timedelta(days=offset)).strftime("%Y-%m-%d")
    return None


# ----------------------------------------------------------------------
# ③ #18 交通意图信号（纯规则、可解释；不写死城市名 / 问句黑名单）
# ----------------------------------------------------------------------
# 背景（真实 badcase）：
#   - id6「从延吉开车到四平市怎么走？」被 agent.py 中 poi_location 正则里的
#     “怎么走”抢走，判成单点定位，未进 tool_route；路线工具失败后直接兜底、
#     未经过 review_pause（FN 漏拦）。
#   - id14「从延吉坐高铁到长春大概多久？」被 LLM 派到驾车工具，按驾车约 4.7h
#     套用 long_drive 阈值误触发审核（FP 误拦）。
# 思路：在 poi 正则 / LLM 分类之前，用“方式词 + 起终点结构 + 路程诉求词”做
# 通用交通意图前置判定；公共交通方式词优先级高于驾车词与路程词，避免被“多久/路线”劫持。
#
# 公共交通 / 非驾车方式词：命中后走 tool_transit 回答链，严禁套用驾车 long_drive 时长阈值。
# 覆盖轨道交通、航空、道路客运、城市公共交通、慢行与水运（均为通用交通方式，非城市名）。
TRANSIT_MODE_WORDS = (
    "高铁", "火车", "动车", "列车", "城际", "轻轨", "地铁",
    "飞机", "航班", "客机",
    "大巴", "客运", "长途汽车", "班车",
    "公交", "公交车",
    "步行", "走路", "骑行", "自行车",
    "轮渡", "渡船", "游船",
)
# 驾车 / 机动车方式词：明确驾驶意图，优先进入驾车路线链（与公共交通词互斥）。
DRIVE_MODE_WORDS = (
    "开车", "自驾", "驾车", "驾驶", "打车", "出租车", "网约车",
)
# 路线 / 路程诉求词：与“从…到…”起终点结构或方式词共现时，判定为路线规划。
ROUTE_REQUEST_WORDS = (
    "路线", "怎么走", "怎么去", "怎么到达", "多久", "多长时间", "几小时",
    "车程", "距离", "多远", "多少公里", "高速", "国道", "省道",
)
# 起终点结构：从<地点>到<地点>（地点允许中英文/数字/间隔号，非贪婪匹配，避免跨句吞字）。
_OD_PATTERN = re.compile(r"从[\u4e00-\u9fa5A-Za-z0-9·]{1,24}?到[\u4e00-\u9fa5A-Za-z0-9·]{1,24}?")
# 纯单点定位后缀：出现这些词且没有起终点 / 路程诉求时，仍交给 poi_location 分支，
# 避免“公交站在哪 / 自驾停车场位置”这类地点查询被交通规则误抢。
_POI_ONLY_PATTERN = re.compile(r"(在哪|在哪里|位置|地址)")


def detect_transport_mode(query: str) -> str | None:
    """返回命中的交通方式词（公共交通优先于驾车）；未命中返回 None。"""
    q = query or ""
    for w in TRANSIT_MODE_WORDS:
        if w in q:
            return w
    for w in DRIVE_MODE_WORDS:
        if w in q:
            return w
    return None


def detect_transport_intent(query: str):
    """
    ③ #18 交通意图前置判定（规则通道，不调用 LLM、不联网）。

    返回：
        None -> 非交通类问句，调用方继续走 poi 正则 / LLM 分类（旧逻辑原样保留）；
        {"intent": "tool_transit", "mode": str} -> 公共交通 / 非驾车意图；
        {"intent": "tool_route",   "mode": str | None} -> 驾车 / 路线规划意图。

    优先级（互斥，可解释）：
        1) 公共交通方式词（高铁/火车/飞机/公交/地铁/步行/骑行/轮渡…）最高，
           即使句中含“多久/距离/路线”等驾车易混词也不被劫持（修复 id14 误拦）；
        2) 驾车方式词（开车/自驾/驾车/打车…）或“从…到…”起终点 + 路线诉求词，
           进入驾车路线链，且先于 poi_location 的“怎么走/怎么去”正则（修复 id6 漏拦）；
        3) 仅当句子是“XX 在哪/位置/地址”且无起终点、无路程诉求时不拦截，
           保留 poi_location 单点定位能力（如“公交站在哪”）。
    """
    q = query or ""
    if not q:
        return None
    # 纯地点查询保护：有“在哪/位置/地址”且无起终点结构、无路程诉求词时放行给旧路由
    poi_only = bool(_POI_ONLY_PATTERN.search(q)) and not _OD_PATTERN.search(q) \
        and not any(w in q for w in ROUTE_REQUEST_WORDS)
    # 1) 公共交通 / 非驾车方式（最高优先级，与驾车词互斥）
    for w in TRANSIT_MODE_WORDS:
        if w in q and not poi_only:
            return {"intent": "tool_transit", "mode": w}
    # 2) 驾车 / 路线规划意图
    for w in DRIVE_MODE_WORDS:
        if w in q and not poi_only:
            return {"intent": "tool_route", "mode": w}
    if not poi_only and _OD_PATTERN.search(q) and any(w in q for w in ROUTE_REQUEST_WORDS):
        return {"intent": "tool_route", "mode": None}
    return None


def rule_route(query: str):
    """
    规则前置路由。

    返回：
        None -> 规则未命中，调用方继续走 LLM 分类 / LangGraph。
        dict -> 命中规则：
            {
              "intent": "chat" | "weather",
              "direct_reply": str | None,  # chat 类可直接回复的话术（不调 LLM）
              "query_date": str | None,    # weather 类解析出的日期
              "rule": str,                  # 命中的规则名，便于日志/评测
              "elapsed_ms": float,          # 路由耗时（毫秒）
            }
    """
    t0 = time.perf_counter()
    raw = query or ""
    norm = _normalize(raw)
    if not norm:
        return None

    # 1) 精确白名单（最高优先级，短句直接返回）
    if norm in WHITELIST:
        return {
            "intent": "chat",
            "direct_reply": WHITELIST[norm],
            "query_date": None,
            "rule": "whitelist",
            "elapsed_ms": (time.perf_counter() - t0) * 1000,
        }

    # 2) 正则规则
    for pattern, intent in RULE_PATTERNS:
        if pattern.search(raw):
            # 天气规则需要排除“天气好的景点推荐”这类强检索句
            if intent == "weather" and any(w in raw for w in RAG_HINT_WORDS):
                continue
            if intent == "weather":
                return {
                    "intent": "weather",
                    "direct_reply": None,
                    "query_date": _parse_query_date(raw),
                    "rule": "regex_weather",
                    "elapsed_ms": (time.perf_counter() - t0) * 1000,
                }
            if intent == "chat_direct":
                # 取命中的问候词，回退到白名单话术
                m = pattern.search(raw)
                key = m.group(1).lower() if m and m.lastindex else norm
                reply = WHITELIST.get(key, WHITELIST.get(norm, "您好！我是延吉文旅智能导游，请问想了解什么？"))
                return {
                    "intent": "chat",
                    "direct_reply": reply,
                    "query_date": None,
                    "rule": "regex_chat",
                    "elapsed_ms": (time.perf_counter() - t0) * 1000,
                }

    # 3) 未命中，交给大模型
    return None
