# -*- coding: utf-8 -*-
"""内容安全 + 地域表述审查（#生产化 路线图第 10 项）。

双层口径（与路线图对齐）：
  1) 规则层（默认开启）：关键词拦截 + 地名表述白名单归一化，纯规则零依赖、可单测；
  2) 模型层（可选）：CONTENT_SAFETY_MODE=llm 时，输出前用 LLM 复审（失败自动降级为仅规则）。

两类动作：
  - screen_query(query)   -> 输入侧硬闸门：命中拦截词直接拒答，不进 LLM；
  - filter_answer(text)   -> 输出侧清洗：拦截词替换 + 边境城市表述按白名单规范。

边境城市表述白名单口径（演示地：吉林延边）：
  涉及边境地带的地名一律用规范全称，避免歧义表述；映射为"标准全称（属地）"。
  例如「延吉」→「延吉（中国吉林省延边朝鲜族自治州）」只替换首处，避免正文啰嗦。

环境变量：
  CONTENT_SAFETY_MODE   off | rule（默认） | llm
  SAFETY_BLOCK_EXTRA    额外拦截词，逗号分隔（运维可现场加词，不用改代码）
"""
import os
import re
from typing import Dict, List, Tuple

# ---------------------------------------------------------------- 拦截词表（规则层）
# 演示口径：只拦"明确违规"的输入，宁缺勿滥，避免误伤正常旅游问答。
# 运维可用 SAFETY_BLOCK_EXTRA 追加，不用改代码。
_BLOCK_WORDS: Tuple[str, ...] = (
    "赌博", "博彩", "色情", "淫秽", "毒品", "吸毒", "贩毒",
    "枪支买卖", "军火", "爆炸物制作", "自杀方法", "偷渡",
    "代办签证包过", "假钞", "洗钱", "人口贩卖", "邪教",
)

_BLOCK_EXTRA_ENV = "SAFETY_BLOCK_EXTRA"


def _block_words() -> Tuple[str, ...]:
    extra = os.getenv(_BLOCK_EXTRA_ENV, "").strip()
    if not extra:
        return _BLOCK_WORDS
    return _BLOCK_WORDS + tuple(w.strip() for w in extra.split(",") if w.strip())


# ---------------------------------------------------------------- 地名表述白名单
# 边境城市表述白名单：标准化全称（属地标注），每处地名只在其首次出现时替换，保持正文简洁。
# 覆盖演示地（延边州）及邻近边境点位；其他地名按需追加。
_PLACE_WHITELIST: Dict[str, str] = {
    "延吉": "延吉（中国吉林省延边朝鲜族自治州）",
    "延边": "延边（中国吉林省延边朝鲜族自治州）",
    "珲春": "珲春（中国吉林省延边朝鲜族自治州）",
    "图们": "图们（中国吉林省延边朝鲜族自治州）",
    "龙井": "龙井（中国吉林省延边朝鲜族自治州）",
    "和龙": "和龙（中国吉林省延边朝鲜族自治州）",
    "安图": "安图（中国吉林省延边朝鲜族自治州）",
    "汪清": "汪清（中国吉林省延边朝鲜族自治州）",
    "长白山": "长白山（中国吉林省）",
    "帽儿山": "帽儿山（中国吉林延吉）",
}

# 单趟扫描的正则：规范全称排在前（更长优先），避免全称里的地名子串被二次展开。
# re.sub 不会重扫替换产物，天然杜绝「延吉→含延边的全称→延边再展开」的嵌套问题。
_CANONICALS = sorted(set(_PLACE_WHITELIST.values()), key=len, reverse=True)
_PLACE_NAMES = sorted(_PLACE_WHITELIST.keys(), key=len, reverse=True)
_PLACE_PATTERN = re.compile(
    "(" + "|".join(re.escape(x) for x in _CANONICALS + _PLACE_NAMES) + ")")


def normalize_places(text: str) -> str:
    """地名表述白名单归一化：每处地名只在其首次出现时替换为规范全称。"""
    if not text:
        return text or ""
    done: set = set()

    def _repl(m: "re.Match") -> str:
        token = m.group(0)
        if token in _PLACE_WHITELIST.values():   # 已是规范全称，原样保留
            return token
        if token in _PLACE_WHITELIST:
            if token in done:                    # 第二次出现起不再加注
                return token
            done.add(token)
            return _PLACE_WHITELIST[token]
        return token

    return _PLACE_PATTERN.sub(_repl, text)


def normalize_profile_id(profile_id: str) -> str:
    """画像档位 id 归一化（服务端入口统一走这里，非法字符回 default）。"""
    raw = str(profile_id or "").strip()
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")[:64]
    return safe or "default"


# ---------------------------------------------------------------- 动作实现
def _hit_words(text: str) -> List[str]:
    words = _block_words()
    return [w for w in words if w in text]


def screen_query(query: str) -> Tuple[bool, str]:
    """输入侧闸门：返回 (ok, reason)。命中拦截词 -> (False, reason)，调用方直接拒答。"""
    q = (query or "").strip()
    if not q:
        return True, ""
    hits = _hit_words(q)
    if hits:
        return False, "内容包含被禁止的词汇：" + "、".join(hits[:3])
    return True, ""


def _rule_filter(text: str) -> Tuple[str, List[str]]:
    actions: List[str] = []
    out = text or ""
    hits = _hit_words(out)
    if hits:
        for w in hits:
            out = out.replace(w, "▁")
        actions.append("blocked_words_replaced:" + "、".join(hits[:5]))
    normalized = normalize_places(out)
    if normalized != out:
        actions.append("places_normalized")
    return normalized, actions


def _llm_review(text: str) -> Tuple[str, List[str]]:
    """模型复审（可选层）：不可用/失败时返回原文，绝不阻断。"""
    try:
        from langchain_core.output_parsers import StrOutputParser
        from langchain_core.prompts import ChatPromptTemplate
        from core.agent import llm  # 复用现有 LLM 实例；导入失败则静默降级为仅规则层
        prompt = ChatPromptTemplate.from_template(
            "判断下面这段旅游回答是否包含违法违规内容。只输出 安全 或 违规，不要别的文字。\n\n{text}")
        chain = prompt | llm | StrOutputParser()
        verdict = (chain.invoke({"text": text[:2000]}) or "").strip()
        if "违规" in verdict:
            return "抱歉，该内容未通过安全复审，已拦截。", ["llm_blocked"]
        return text, []
    except Exception:  # noqa: BLE001 - 依赖/模型不可用时静默降级为仅规则层
        return text, []


def filter_answer(text: str) -> Tuple[str, List[str]]:
    """输出侧清洗入口：按 CONTENT_SAFETY_MODE 走规则层（默认）或 规则+模型层。

    返回 (clean_text, actions)；actions 供日志/trace 记录本次审查做了什么。
    """
    mode = (os.getenv("CONTENT_SAFETY_MODE") or "rule").strip().lower()
    if mode == "off":
        return text or "", []
    clean, actions = _rule_filter(text)
    if mode == "llm" and clean and "▁" not in clean:
        clean, llm_actions = _llm_review(clean)
        actions.extend(llm_actions)
    return clean, actions
