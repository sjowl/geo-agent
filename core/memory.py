# -*- coding: utf-8 -*-
"""跨会话偏好记忆（MEMORY 节点）：画像持久化 + 与当前问题相关的偏好召回。

设计要点：
  1) **跨会话**：画像存 store（SQLite 表 memory_profile / Postgres 同名表），只保留一行
     profile_id='default'，与 session 无关；旧 memory.json（单机文件）作为回退数据源，
     保证老用户升级后偏好不丢；
  2) **召回而非全量灌**：不是把整份画像塞进 prompt，而是按当前问题做关键词×字段匹配，
     只把"和这次问的东西有关"的偏好作为「相关记忆」注入，并给出命中理由（可解释），
     全部召回结果写进 state["memory_hits"]，前端/评测可直接看；
  3) **可降级**：store 不可用时退回 memory.json；再不行返回空画像，绝不阻断问答。

字段口径沿用 memory_extract_node 抽取的结构：
  physical.can_climb / physical.walk_level / physical.motion_sickness
  preference.like_poi_type / dislike_poi_type / dislike_food
  budget.daily_max / companion
"""
from typing import Any, Dict, List, Tuple

import os

try:  # 允许在无 store（如单测）时独立使用
    from core import store as _store
except Exception:  # noqa: BLE001
    _store = None

try:
    from core.tools import load_memory
except Exception:  # noqa: BLE001
    def load_memory():
        return {}


# 规则表：(字段路径, 匹配关键词, 命中后注入 prompt 的话术模板)
# 关键词只用来判断"这句话和该类偏好是否有关系"，不做语义理解，保证确定性与可测性。
_RULES: List[Tuple[str, Tuple[str, ...], str]] = [
    ("preference.dislike_food", ("吃", "美食", "餐", "饭", "冷面", "烤肉", "拌饭", "汤",
                                 "辣", "忌口", "小吃", "市场"),
     "饮食忌口：{value}（推荐餐饮时主动避开，或提示可免辣/免忌口）"),
    ("physical.motion_sickness", ("车", "自驾", "打车", "出行", "路线", "怎么去", "晕"),
     "易晕车（优先公共交通/短途，避免长时间自驾）"),
    ("physical.can_climb", ("山", "爬", "徒步", "帽儿山", "户外", "体力"),
     "体力约束 can_climb={value}（不宜安排爬山/长距离徒步）"),
    ("physical.walk_level", ("走", "步行", "累", "轻松", "节奏", "一天", "行程"),
     "步行强度偏好 walk_level={value}"),
    ("preference.like_poi_type", ("景点", "玩", "去哪", "推荐", "逛", "博物馆", "公园", "拍照"),
     "喜欢的类型：{value}（推荐时优先考虑）"),
    ("preference.dislike_poi_type", ("景点", "玩", "去哪", "推荐", "逛", "博物馆", "公园"),
     "不感兴趣的类型：{value}（避免推荐）"),
    ("budget.daily_max", ("预算", "多少钱", "贵", "便宜", "人均", "花费", "省钱"),
     "每日预算上限约 {value} 元"),
    ("companion", ("老人", "孩子", "家人", "朋友", "情侣", "带", "一个人", "同行"),
     "同行人：{value}（推荐节奏与项目需适配）"),
]

# 问题里出现这些词时，视为"在问吃"，用于加重饮食类偏好权重（当前实现用于 reason 说明）
_TOP_FIELDS = ("preference.dislike_food",)


def _get_path(profile: Dict[str, Any], path: str) -> Any:
    cur: Any = profile or {}
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _fmt(value: Any) -> str:
    if isinstance(value, (list, tuple, set)):
        return "、".join(str(v) for v in value)
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _norm_user(user_id: Any) -> str:
    """与 store.normalize_user_id 保持同一口径（无 store 时也能独立降级）。"""
    if _store is not None:
        try:
            return _store.normalize_user_id(user_id)
        except Exception:  # noqa: BLE001
            pass
    raw = str(user_id or "").strip()
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")[:64]
    return safe or "default"


# 画像档位 id：同一 user_id 下可有多套画像（如 family / solo / accessibility），
# 与 store.user_profile 的 (user_id, profile_id) 主键对齐；默认 default，行为与旧版一致。
def _norm_profile(profile_id: Any) -> str:
    raw = str(profile_id or "").strip()
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")[:64]
    return safe or "default"


def load_profile(user_id: str = "default", profile_id: str = "default") -> Dict[str, Any]:
    """读取某用户某档画像：store 优先，缺失时（仅 default 用户 + default 档）回退 memory.json。

    #P1 多用户：memory.json 是单机文件，只代表"本机默认用户"，其他 user_id 不回退，
    避免 A 用户读到 B 用户（历史单机数据）的偏好。
    #生产化：profile_id 支持一人多档画像（请求带 profileId），非 default 档不回退 memory.json。
    """
    user_id = _norm_user(user_id)
    profile_id = _norm_profile(profile_id)
    profile: Dict[str, Any] = {}
    if _store is not None:
        try:
            got = _store.get_memory_profile(user_id=user_id, profile_id=profile_id) or {}
            if got:
                profile = {k: v for k, v in got.items() if not k.startswith("_")}
                profile["_meta"] = {
                    "source": "store",
                    "updated_at": got.get("_updated_at", ""),
                    "source_session": got.get("_source_session", ""),
                    "user_id": user_id,
                    "profile_id": profile_id,
                }
                return profile
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [MEMORY] 读取 store 画像失败（user={user_id} profile={profile_id}），"
                  f"回退 memory.json：{e}")
    if user_id != "default" or profile_id != "default":
        return profile
    try:
        legacy = load_memory() or {}
        if legacy:
            profile = dict(legacy)
            profile["_meta"] = {"source": "memory_json", "updated_at": "",
                                "source_session": "", "user_id": user_id}
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [MEMORY] 读取 memory.json 失败，按空画像处理：{e}")
    return profile


def save_profile(profile: Dict[str, Any], session_id: str = "",
                 user_id: str = "default", profile_id: str = "default") -> bool:
    """整份写回某用户画像（default 用户 default 档同时更新 memory.json，保持两条链路一致）。"""
    user_id = _norm_user(user_id)
    profile_id = _norm_profile(profile_id)
    clean = {k: v for k, v in (profile or {}).items() if not k.startswith("_")}
    ok = False
    if _store is not None:
        try:
            ok = bool(_store.upsert_memory_profile(clean, source_session=session_id,
                                                   user_id=user_id, profile_id=profile_id))
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [MEMORY] 写入 store 画像失败（user={user_id} profile={profile_id}）：{e}")
    # 生产化：memory.json 是单机文件，多 worker 部署下跨进程覆盖写有风险；
    # MEMORY_JSON_ENABLED=false 可关掉这条兼容链路（docker-compose.prod.yml 默认关）。
    if user_id == "default" and profile_id == "default" \
            and os.getenv("MEMORY_JSON_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on"):
        try:
            from core.tools import save_memory
            save_memory(clean)
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [MEMORY] 写入 memory.json 失败：{e}")
    return ok


def reset_profile(user_id: str = "default", profile_id: str = "default") -> bool:
    """清空某用户画像（default 用户 default 档连 memory.json 一起清，避免"复活"）。"""
    user_id = _norm_user(user_id)
    profile_id = _norm_profile(profile_id)
    ok = False
    if _store is not None:
        try:
            ok = bool(_store.delete_memory_profile(user_id=user_id, profile_id=profile_id))
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [MEMORY] 清空 store 画像失败（user={user_id} profile={profile_id}）：{e}")
    if user_id == "default" and profile_id == "default":
        try:
            from core.tools import save_memory
            save_memory({})
        except Exception:  # noqa: BLE001
            pass
    return ok


def relevant_items(profile: Dict[str, Any], query: str) -> List[Dict[str, Any]]:
    """按当前问题召回相关偏好条目，返回 [{field, value, reason, text}]。

    纯规则、零 LLM，保证同一输入同一输出（单元测试直接用）。
    """
    q = (query or "").strip()
    hits: List[Dict[str, Any]] = []
    if not q or not profile:
        return hits
    for path, keywords, template in _RULES:
        matched = [kw for kw in keywords if kw in q]
        if not matched:
            continue
        value = _get_path(profile, path)
        if _is_empty(value):
            continue
        # can_climb=False 才有拦截意义；True 不算有效约束
        if path == "physical.can_climb" and value is True:
            continue
        # walk_level=normal 不值得注入（避免 prompt 噪声）
        if path == "physical.walk_level" and str(value).lower() == "normal":
            continue
        reason = "问题包含「%s」" % "」「".join(matched[:3])
        hits.append({
            "field": path,
            "value": value,
            "reason": reason,
            "text": template.format(value=_fmt(value)),
        })
    return hits


def build_memory_context(profile: Dict[str, Any], query: str) -> Dict[str, Any]:
    """组装给 answer 节点用的「相关记忆」块 + 可展示的召回明细。"""
    hits = relevant_items(profile, query)
    if hits:
        prompt_text = "\n".join("- " + h["text"] for h in hits)
    else:
        prompt_text = ""
    return {
        "profile": profile or {},
        "hits": hits,
        "prompt_text": prompt_text,
        "profile_source": ((profile or {}).get("_meta") or {}).get("source", "none"),
    }


def recall(profile_override: Dict[str, Any] = None, query: str = "",
           user_id: str = "default", profile_id: str = "default") -> Dict[str, Any]:
    """MEMORY 节点入口：合并"请求自带偏好"与"该用户跨会话画像"，返回合并结果 + 召回明细。

    合并优先级：请求 user_memory > 该用户跨会话画像 > memory.json（仅 default 用户 + default 档）。
    """
    base = load_profile(user_id=user_id, profile_id=profile_id)
    meta = base.get("_meta") or {"source": "none", "updated_at": "", "source_session": ""}
    merged = _deep_merge(base, profile_override or {})
    merged["_meta"] = meta
    ctx = build_memory_context(merged, query)
    ctx["user_id"] = _norm_user(user_id)
    ctx["profile_id"] = _norm_profile(profile_id)
    return ctx


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = dict(base or {})
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        elif not _is_empty(v):
            out[k] = v
    out.pop("_meta", None)
    return out
