# -*- coding: utf-8 -*-
"""
core/rewrite.py
================
多轮对话「指代消解 / 问题改写」模块（新增，不改动原有图流程）。

解决的问题：
    第一轮：服务大楼的冷面在哪里？
    第二轮：那他的人均多少钱？
    第二轮单独看没有实体，路由 / 工具 / RAG 都不知道“他”指谁。
    本模块在进入 LangGraph 之前，结合最近几轮对话，把当前这句改写成
    「不依赖上下文也能看懂」的独立问题，例如：
        那他的人均多少钱？  ->  服务大楼的冷面人均多少钱？

设计原则（稳妥优先）：
    1. 只在“确实有上文 + 当前句疑似省略/指代”时才调用大模型，省 token、降延迟；
    2. 大模型异常、返回空、返回过长时，一律回退为原始 query，绝不阻断主流程；
    3. 改写只用于下游检索/路由/工具，不影响前端展示的原始提问；
    4. 不依赖 LangGraph，可独立 import / 单测。
"""

import os
import re
from typing import List, Dict, Optional

from dotenv import load_dotenv

# 与 core/agent.py 保持一致：从项目根目录加载 .env
load_dotenv()

# 延迟初始化 LLM，避免模块被 import 时就强制创建客户端（也方便单测 mock）
_rewrite_llm = None


def _get_rewrite_llm():
    """惰性创建 DeepSeek 客户端（temperature=0，改写要求稳定、不发挥）。"""
    global _rewrite_llm
    if _rewrite_llm is None:
        from langchain_openai import ChatOpenAI
        _rewrite_llm = ChatOpenAI(
            model="deepseek-chat",
            api_key=os.getenv("DEEPSEEK_API_KEY"),
            base_url=os.getenv("DEEPSEEK_BASE_URL"),
            temperature=0,
        )
    return _rewrite_llm


# ----------------------------------------------------------------------
# 1) 触发判断：当前句是否“看起来需要结合上文”
# ----------------------------------------------------------------------
# 指代/省略信号词：他/她/它/这/那/该/此/其/上面/刚才/前面/之前/那家/这家/那里/这儿 等
_ANAPHORA_RE = re.compile(
    r"(他|她|它|它们|他们|她们|这个|那个|这家|那家|这里|那里|这儿|那儿|"
    r"该店|该餐厅|该景点|此店|此餐厅|上面|刚才|前面|之前|上一句|刚才说的|"
    r"还是|呢|对吧|是吗|怎么样|如何|多少|人均|价格|价位|多少钱|评分|地址|在哪|怎么走)"
)
# 明显的“承接短句”：很短（<=14 个字符）且没有完整地名/主体时，也认为需要改写
_SHORT_FOLLOWUP_LEN = 14

# 完整问题特征：句中已出现明确的地点/店铺主体（含“延吉/延边/服务大楼/帽儿山/民俗园”等
# 或“XX的XX”结构），即便带“多少”也通常无需改写，避免把完整句误改坏。
# 这里只做保守判断：如果句子里已经有“的”字结构且长度较长，倾向不改写。
_COMPLETE_HINT_RE = re.compile(r"(延吉|延边|服务大楼|帽儿山|民俗园|恐龙|博物馆|大学城|西站|机场|市场|公园|景区|酒店|饭店|餐厅|冷面|烤肉|火锅|咖啡)")


def _has_prior_user_turn(history: Optional[List[Dict]]) -> bool:
    """历史里至少有一轮用户发言，才存在可消解的上文。"""
    if not history:
        return False
    for m in history:
        if isinstance(m, dict) and str(m.get("role", "")).lower() in ("user", "human"):
            return True
    return False


def needs_rewrite(query: str, history: Optional[List[Dict]]) -> bool:
    """
    判断当前 query 是否需要做指代消解改写。
    - 没有历史 / 没有上文用户句：不需要；
    - 命中指代/省略信号词：需要；
    - 句子很短（<=14字）且没有明显完整主体：需要；
    - 其余（句子完整、无指代）：不需要，直接用原句。
    """
    q = (query or "").strip()
    if not q or not _has_prior_user_turn(history):
        return False
    if _ANAPHORA_RE.search(q):
        return True
    # 短句承接（如“那呢”“人均呢”“怎么走”），且没有明显实体词时才触发
    if len(q) <= _SHORT_FOLLOWUP_LEN and not _COMPLETE_HINT_RE.search(q):
        return True
    return False


# ----------------------------------------------------------------------
# 2) 历史裁剪与格式化
# ----------------------------------------------------------------------
def _format_history(history: Optional[List[Dict]], max_turns: int = 6) -> str:
    """
    把前端传入的 [{role, content}, ...] 裁剪成最近 max_turns 条并拼成文本。
    兼容 role 取值：user/human、assistant/ai；非法条目跳过。
    """
    if not history:
        return ""
    # 只保留最近 max_turns 条，避免 token 膨胀
    recent = history[-max_turns:]
    lines = []
    for m in recent:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role", "")).lower()
        content = str(m.get("content", "")).strip()
        if not content:
            continue
        if role in ("user", "human"):
            lines.append(f"用户：{content}")
        elif role in ("assistant", "ai"):
            lines.append(f"助手：{content}")
        # 其它角色（system 等）不参与指代消解
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 3) 核心改写函数
# ----------------------------------------------------------------------
_REWRITE_PROMPT = """你是中文多轮对话的「问题改写器」。请结合对话历史，把用户最新一句话改写成一个【脱离上下文也能独立理解】的完整问题，用于后续检索和工具调用。

规则：
1. 只补全指代和省略（他/她/它/这个/那家/那里/上面说的/人均/多少钱 等），把指代对象替换成历史中出现的具体人、店、景点或事物；
2. 不要新增历史里没有的信息，不要回答问题，不要解释，不要加标点之外的内容；
3. 如果最新这句话本身已经完整、不依赖上文，就原样输出；
4. 只输出改写后的那一句话，不要任何引号、前缀或说明。

对话历史：
{history}

用户最新一句话：{query}

改写后的独立问题："""


def rewrite_query(query: str, history: Optional[List[Dict]] = None) -> str:
    """
    结合历史把当前 query 改写为独立问题。

    返回：
        str：改写后的问题；任何不需要改写 / 异常情况都返回原始 query。
    """
    original = (query or "").strip()
    if not original:
        return original
    # 不需要改写：直接返回原句，省一次大模型调用
    if not needs_rewrite(original, history):
        return original

    history_text = _format_history(history)
    if not history_text:
        return original

    try:
        llm = _get_rewrite_llm()
        resp = llm.invoke(_REWRITE_PROMPT.format(history=history_text, query=original))
        rewritten = (getattr(resp, "content", "") or "").strip()
        # 清洗：去掉可能的引号、首尾空白、多余换行
        rewritten = rewritten.strip("「」\"'“” \n\r\t")
        # 安全校验：空结果 / 过长（疑似模型发挥）/ 明显不是一句话时回退
        if not rewritten:
            print(f"⚠️ [指代消解] 改写结果为空，回退原句：{original}")
            return original
        if len(rewritten) > 120:
            print(f"⚠️ [指代消解] 改写结果过长({len(rewritten)}字)，回退原句：{rewritten[:60]}...")
            return original
        # 若改写结果与原句一致（模型判断无需改），也直接返回
        if rewritten == original:
            return original
        print(f"🔗 [指代消解] 原句：{original}")
        print(f"🔗 [指代消解] 改写：{rewritten}")
        return rewritten
    except Exception as e:
        # 网络 / Key / 模型异常都不能影响正常问答，静默回退
        print(f"⚠️ [指代消解] 改写异常，回退原句：{e}")
        return original
