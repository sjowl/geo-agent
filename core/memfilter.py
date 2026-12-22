# -*- coding: utf-8 -*-
"""#P2-3 / #P2-4 记忆相关的前置/收尾判断（纯规则、零 LLM、无重型依赖）。

单独成模块的原因：这些函数是"该不该走某条重链路"的判据，必须能被单测快速覆盖；
如果写在 core/agent.py 里，单测 import 就会连带加载 BGE 模型与向量库（几十秒）。

三件事：
1. query_has / PLAN_KEYWORDS / RECO_KEYWORDS：决定是否走「记忆过滤→预算→时序→校验」；
2. memory_is_actionable：画像里是否存在会改变推荐结果的硬约束；
3. rule_filter_context：用规则裁剪检索上下文 + 追加"偏好约束"提示，替代原来让 LLM 重写整段。
4. MEMORY_SIGNAL_KEYWORDS：这句话里有没有值得抽取的偏好信号（没有就不调 LLM 做抽取）。
"""
from typing import Any, Dict, List, Tuple

# 规划类问题：只有这些才需要预算/时序/校验
PLAN_KEYWORDS = (
    "行程", "安排", "规划", "路线", "几天", "一日", "两日", "三日", "攻略",
    "怎么玩", "玩什么", "预算", "人均", "带老人", "带娃", "亲子", "自驾",
    "高铁", "住哪", "住宿", "酒店", "一日游", "两日游", "多日",
)

# 推荐类问题：会用到用户偏好，但不需要完整规划链
RECO_KEYWORDS = (
    "推荐", "好吃", "美食", "餐厅", "吃什么", "小吃", "景点", "去哪", "逛",
    "玩", "打卡", "咖啡", "冷面", "烤肉", "拌饭", "市场", "公园", "博物馆", "拍照",
)

# 偏好/约束信号：命中才值得调 LLM 做记忆抽取
MEMORY_SIGNAL_KEYWORDS = (
    "忌口", "不吃", "吃不了", "过敏", "素食", "辣", "香菜", "晕车", "恐高",
    "爬", "徒步", "累", "走不动", "步行", "预算", "便宜", "贵", "省钱", "人均",
    "带", "老人", "孩子", "娃", "亲子", "情侣", "一个人", "独自",
    "喜欢", "不喜欢", "讨厌", "怕", "想住", "住宿", "几天",
)

# 不能爬山时要剔除的山地/徒步点位关键词（宁少勿多，避免误删"山"字命名的室内点）
MOUNTAIN_WORDS = ("帽儿山", "磨盘山", "登山", "爬山", "徒步", "山峰", "山道")


def query_has(query: str, keywords) -> bool:
    q = query or ""
    return any(k in q for k in keywords)


def memory_is_actionable(memory: Any) -> bool:
    """画像里是否存在会改变推荐结果的硬约束（否则过滤没有意义）。"""
    if not isinstance(memory, dict) or not memory:
        return False
    pref = memory.get("preference") or {}
    phys = memory.get("physical") or {}
    if pref.get("dislike_food") or pref.get("dislike_poi_type"):
        return True
    if phys.get("can_climb") is False:
        return True
    if phys.get("motion_sickness") is True:
        return True
    if str(phys.get("walk_level") or "").lower() in ("low", "easy", "轻松", "低"):
        return True
    return False


def rule_filter_context(context: str, memory: Dict[str, Any]) -> Tuple[str, int, List[str]]:
    """规则过滤检索上下文。

    返回 (新上下文, 被剔除的行数, 约束提示列表)。
    硬排除：不能爬山 → 山地/徒步行；画像里的 dislike_poi_type → 对应行。
    软约束（不删内容，只追加提示）：忌口、晕车、步行强度、预算、同行人。
    """
    lines = str(context or "").splitlines()
    memory = memory or {}
    pref = memory.get("preference") or {}
    phys = memory.get("physical") or {}
    budget = memory.get("budget") or {}
    notes: List[str] = []

    drop_words: List[str] = []
    if phys.get("can_climb") is False:
        drop_words.extend(MOUNTAIN_WORDS)
        notes.append("用户不便爬山，山地/长距离徒步点位不要推荐。")
    if str(phys.get("walk_level") or "").lower() in ("low", "easy", "轻松", "低"):
        notes.append("用户偏好低步行强度，同一片区优先少走路、可打车的方案。")
    if phys.get("motion_sickness") is True:
        notes.append("用户易晕车，优先短途/公共交通，避免长时间盘山路。")
    for t in (pref.get("dislike_poi_type") or []):
        if isinstance(t, str) and len(t) >= 2:
            drop_words.append(t)
            notes.append("用户不感兴趣：%s。" % t)
    for f in (pref.get("dislike_food") or []):
        if isinstance(f, str) and f:
            notes.append("饮食忌口：%s（推荐餐饮时避开，或提示可免）。" % f)
    if budget.get("daily_max"):
        notes.append("每日预算上限约 %s 元，别推荐明显超预算的项目。" % budget["daily_max"])
    companion = memory.get("companion")
    if companion and companion not in ("alone", ""):
        notes.append("同行人类型：%s，节奏与项目需适配。" % companion)

    kept: List[str] = []
    dropped = 0
    for line in lines:
        if drop_words and any(w in line for w in drop_words):
            dropped += 1
            continue
        kept.append(line)
    text = "\n".join(kept)
    if notes:
        text += "\n\n【用户偏好约束（系统自动附加，请遵守）】\n" + "\n".join("- " + n for n in notes)
    return text, dropped, notes
