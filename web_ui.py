import streamlit as st
import requests
import json
import uuid
import os
import base64
import mimetypes

# 后端地址：容器内由 docker-compose 注入 API_BASE_URL=http://api:8000；
# 本地直接运行 web_ui.py 时默认 http://127.0.0.1:8000，行为与原来一致
API_BASE_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

# ============================================================================
# #13 偏好记忆闭环 / #14 浏览器语音与可选视觉上传 —— 前端常量
# 说明：以下后端接口由后端代理 A 并行实现；接口未就绪时全部 try/except 降级，
#       绝不白屏。字段若与 A 最终契约微调，以 A 回报为准，此处按契约防御式编码。
# ============================================================================
# 本地静态组件目录（core 已 bind-mount 到前端容器 /app/core）。
# 用 __file__ 绝对解析，避免容器 CWD 不同导致相对路径找不到组件。
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VOICE_COMPONENT_PATH = os.path.join(_BASE_DIR, "core", "web_components", "voice_input")
# 记忆接口 / 能力接口超时（秒），避免后端未就绪时拖慢页面
API_TIMEOUT_SHORT = 6
# 视觉上传允许的图片类型
VISION_ACCEPT_TYPES = ["png", "jpg", "jpeg", "webp"]
# 记忆区块中需要展示的可读偏好键（按契约 merged 中可能出现的字段，做存在性过滤）
# 2026-12-17 联调：A 真实 merged 顶层为 companion/physical/preference/budget/history_note，
# physical 内为 can_climb/walk_level/motion_sickness，preference 内为 like_poi_type 等。
MEMORY_PREFERRED_KEYS = [
    "companion", "companions", "同行人", "同伴",
    "physical", "physical_condition", "身体状况", "体力", "老人", "儿童",
    "can_climb", "walk_level", "motion_sickness",
    "diet", "food_preference", "口味", "饮食", "美食偏好", "忌口",
    "preference", "like_poi_type", "dislike_poi_type", "dislike_food", "favor_style",
    "pace", "rhythm", "节奏", "行程节奏", "不要太赶",
    "budget", "预算", "daily_max", "history_note",
    "interest", "interests", "兴趣", "偏好",
    "accommodation", "住宿", "transport", "交通", "language", "语言",
]
# 记忆键的中文展示名（命中即替换，未命中则原样展示）
MEMORY_KEY_LABELS = {
    "companion": "同行人", "companions": "同行人", "同行人": "同行人", "同伴": "同行人",
    "physical": "身体状况", "physical_condition": "身体状况", "身体状况": "身体状况",
    "can_climb": "可登高爬山", "walk_level": "步行强度", "motion_sickness": "易晕车/晕船",
    "体力": "体力", "老人": "同行老人", "儿童": "同行儿童",
    "diet": "饮食口味", "food_preference": "饮食口味", "口味": "饮食口味",
    "饮食": "饮食口味", "美食偏好": "美食偏好", "忌口": "忌口",
    "preference": "偏好", "like_poi_type": "喜欢的景点类型",
    "dislike_poi_type": "不喜欢的景点类型", "dislike_food": "忌口食物", "favor_style": "偏好风格",
    "pace": "行程节奏", "rhythm": "行程节奏", "节奏": "行程节奏", "行程节奏": "行程节奏",
    "不要太赶": "节奏偏好",
    "budget": "预算", "预算": "预算", "daily_max": "每日预算上限(元)", "history_note": "历史备注",
    "interest": "兴趣偏好", "interests": "兴趣偏好", "兴趣": "兴趣偏好", "偏好": "偏好",
    "accommodation": "住宿偏好", "住宿": "住宿偏好",
    "transport": "交通偏好", "交通": "交通偏好",
    "language": "语言", "语言": "语言",
}
# 记忆枚举值的中文展示（按叶子键匹配，未命中则原样展示，防御式）
MEMORY_VALUE_LABELS = {
    "companion": {
        "alone": "独自出行", "solo": "独自出行", "couple": "两人同行",
        "family": "家庭亲子", "friends": "朋友结伴", "group": "多人团体",
        "elder": "带老人", "senior": "带老人", "with_elder": "带老人",
        "child": "带儿童", "kids": "带儿童", "with_child": "带儿童",
    },
    "walk_level": {
        "easy": "轻松", "normal": "适中", "moderate": "中等",
        "strenuous": "强度较大", "hard": "较累",
    },
}
# 人工审核 reason 码的中文说明（A 真实返回 long_drive）
REVIEW_REASON_LABELS = {
    "long_drive": "长途自驾（预计驾驶超过 3 小时，需人工确认）",
}

#页面基础配置 + CSS美化
st.set_page_config(layout="wide", page_title="延吉文旅智能导游", page_icon="🚩")

# 语音输入本地组件：在 set_page_config 之后注册（declare_component 本身无网络依赖）。
# 组件目录缺失等异常时降级为 None，侧边栏开关开启时仅显示文字输入提示，不白屏。
try:
    _voice_component = st.components.v1.declare_component(
        "voice_input", path=VOICE_COMPONENT_PATH
    )
except Exception as _voice_declare_err:
    _voice_component = None
    st.warning(f"语音组件加载失败，已降级为纯文字输入：{_voice_declare_err}")

# 自定义 CSS：美化聊天气泡，固定底部输入框
st.markdown("""
<style>
    /* 隐藏顶部默认横条 */
    [data-testid="stHeader"] { background-color: #ffffff00; }
    /* 调整主容器边距 */
    .block-container { padding-top: 2rem; padding-bottom: 5rem; }
    /* 标题样式 */
    .title-box {
        display: flex; align-items: center; gap: 10px;
        font-size: 28px; font-weight: bold; color: #1f3a8a;
        margin-bottom: 20px;
    }
    /* 聊天气泡美化 */
    [data-testid="stChatMessage"] {
        background-color: #f8f9fa;
        border-radius: 15px;
        padding: 10px 15px;
        margin-bottom: 10px;
        box-shadow: 0 2px 5px rgba(0,0,0,0.05);
    }
</style>
""", unsafe_allow_html=True)

#会话状态初始化
if "sessions" not in st.session_state:
    st.session_state.sessions = []
if "current_session_id" not in st.session_state:
    st.session_state.current_session_id = None
if "map_url" not in st.session_state:
    st.session_state.map_url = ""
# 人工审核：记录用户点击【确认/取消】后待发送的二次请求
if "review_action" not in st.session_state:
    st.session_state.review_action = None
# ===== #13 记忆闭环相关状态 =====
if "memory_data" not in st.session_state:
    st.session_state.memory_data = None          # 最近一次 GET /memory 的结果
if "memory_loaded_session" not in st.session_state:
    st.session_state.memory_loaded_session = None  # 已加载记忆的会话 id，用于切换会话时刷新
if "memory_reset_confirm" not in st.session_state:
    st.session_state.memory_reset_confirm = False   # 重置本会话记忆的两步确认
# ===== #14 语音相关状态 =====
if "voice_input_enabled" not in st.session_state:
    st.session_state.voice_input_enabled = False   # 侧边栏「语音输入」总开关，默认关
if "tts_enabled" not in st.session_state:
    st.session_state.tts_enabled = False           # 侧边栏「语音播报」开关，默认关
if "voice_send_mode" not in st.session_state:
    st.session_state.voice_send_mode = "fill"      # 语音识别结果行为：fill=填入输入框 / send=直接发送
if "voice_engine" not in st.session_state:
    st.session_state.voice_engine = "browser"      # 识别方式：browser=浏览器原生 / server=服务端识别
if "voice_text" not in st.session_state:
    st.session_state.voice_text = ""               # 本地组件回传的识别文本
if "voice_consumed" not in st.session_state:
    st.session_state.voice_consumed = False        # 本轮语音文本是否已被消费，避免重复发送
# ===== #14 可选视觉上传相关状态 =====
if "capabilities" not in st.session_state:
    st.session_state.capabilities = None           # GET /config/capabilities 结果
if "capabilities_loaded" not in st.session_state:
    st.session_state.capabilities_loaded = False
if "pending_image" not in st.session_state:
    st.session_state.pending_image = None          # 待发送图片：{"data_uri","base64","mime","name"}
if "vision_unavailable_notice" not in st.session_state:
    st.session_state.vision_unavailable_notice = False  # 本轮 SSE 是否收到 vision_unavailable


# ============================================================================
# #13 记忆可视化与重置 —— 工具函数（全部防御式降级，接口未就绪不白屏）
# ============================================================================
def _safe_get_json(url, params=None, timeout=API_TIMEOUT_SHORT):
    """GET 一个 JSON 接口；任何异常返回 None，由调用方友好降级。"""
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


def _safe_post_json(url, payload, timeout=API_TIMEOUT_SHORT):
    """POST 一个 JSON 接口；返回 (ok: bool, data_or_error: dict)。"""
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text[:300]}
        if resp.status_code == 200 and isinstance(data, dict) and data.get("ok", True) is not False:
            return True, data
        return False, data
    except Exception as e:
        return False, {"error": str(e)}


def fetch_memory(session_id):
    """按当前会话拉取记忆；失败返回 None（侧边栏显示友好提示，不影响聊天）。"""
    if not session_id:
        return None
    return _safe_get_json(f"{API_BASE_URL}/memory", params={"session_id": session_id})


def reset_session_memory(session_id):
    """重置本会话记忆（scope=session）。返回 (ok, data)。"""
    if not session_id:
        return False, {"error": "缺少 session_id"}
    return _safe_post_json(
        f"{API_BASE_URL}/memory/reset",
        {"session_id": session_id, "scope": "session"},
    )


def _flatten_memory_items(obj, prefix=""):
    """把 merged 记忆（dict/list/标量）拍平成 [(中文键, 可读值)]，用于 chip/键值对展示。
    只取标量与短列表，避免把整段 JSON 塞进 chip；原始 JSON 另放 expander。"""
    items = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                items.extend(_flatten_memory_items(v, key))
            else:
                items.append((key, v))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            key = f"{prefix}[{idx}]"
            if isinstance(v, (dict, list)):
                items.extend(_flatten_memory_items(v, key))
            else:
                items.append((key, v))
    return items


def _memory_value_to_text(v, leaf=""):
    """把记忆值转成适合 chip 展示的短文本。leaf 为叶子键名，用于枚举值中文化。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (list, tuple)):
        return "、".join(str(x) for x in v if x is not None)
    if isinstance(v, dict):
        # 嵌套 dict 只展示键值摘要，完整内容在 expander
        parts = [f"{k}:{x}" for k, x in list(v.items())[:4] if not isinstance(x, (dict, list))]
        return "；".join(parts)
    # 已知枚举值中文化（如 companion=alone、walk_level=normal）
    if leaf and leaf in MEMORY_VALUE_LABELS:
        mapped = MEMORY_VALUE_LABELS[leaf].get(str(v).lower())
        if mapped:
            return mapped
    return str(v)


def render_memory_panel(session_id):
    """侧边栏「已记住的偏好」区块：chip/键值对展示 merged，原始 JSON 折叠，重置按钮两步确认。"""
    st.markdown("#### 🧠 已记住的偏好")
    if not session_id:
        st.caption("当前暂无会话。")
        return

    # 切换会话时重新拉取；一轮对话结束后由主流程把 memory_loaded_session 置空触发刷新
    if st.session_state.memory_loaded_session != session_id or st.session_state.memory_data is None:
        data = fetch_memory(session_id)
        st.session_state.memory_data = data
        st.session_state.memory_loaded_session = session_id

    data = st.session_state.memory_data
    if data is None:
        st.caption("记忆接口暂不可用（后端 /memory 未就绪），对话功能不受影响。")
        return

    merged = data.get("merged") if isinstance(data, dict) else None
    if merged is None:
        # 契约外兜底：有些实现直接把记忆字段放在顶层
        merged = data if isinstance(data, dict) else {}

    # 联调事实：reset scope=session 只删除会话快照，merged 仍以全局记忆为底；
    # 当 session_memory 为空时给出说明，避免用户误以为“重置后仍显示偏好=没生效”。
    session_mem = data.get("session_memory") if isinstance(data, dict) else None
    if isinstance(session_mem, dict) and not session_mem:
        st.caption("当前会话暂无独立记忆快照，以下为全局偏好；重置本会话不会清除全局偏好。")

    flat = _flatten_memory_items(merged)
    # 过滤空值，优先展示契约中约定的可读偏好键
    readable = []
    for raw_key, raw_val in flat:
        leaf = raw_key.split(".")[-1].split("[")[0]
        text = _memory_value_to_text(raw_val, leaf)
        if not text:
            continue
        label = MEMORY_KEY_LABELS.get(leaf) or MEMORY_KEY_LABELS.get(raw_key) or leaf
        # 优先键排前面
        priority = 0 if leaf in MEMORY_PREFERRED_KEYS or raw_key in MEMORY_PREFERRED_KEYS else 1
        readable.append((priority, label, text, raw_key))
    readable.sort(key=lambda x: x[0])

    if not readable:
        st.caption("本会话还没有沉淀偏好，多聊几句后会自动记住。")
    else:
        # 以 chip 形式展示可读偏好（每行 1~2 个，避免侧边栏过宽）
        for _p, label, text, _raw in readable[:12]:
            st.markdown(f"`{label}`：{text}")

    # 原始 JSON 折叠展示，便于排查字段
    with st.expander("查看记忆原始 JSON", expanded=False):
        try:
            st.json(data)
        except Exception:
            st.code(json.dumps(data, ensure_ascii=False, indent=2), language="json")

    # 手动刷新记忆（一轮对话后也会自动刷新）
    if st.button("🔄 刷新记忆", key="mem_refresh_btn", use_container_width=True):
        st.session_state.memory_data = None
        st.session_state.memory_loaded_session = None
        st.rerun()

    # 重置本会话记忆：两步确认，避免误点
    if st.session_state.memory_reset_confirm:
        st.warning("确认清空本会话的记忆偏好？此操作仅作用于当前会话（scope=session），全局偏好仍会保留。")
        c_yes, c_no = st.columns(2)
        if c_yes.button("✅ 确认清空", key="mem_reset_yes", use_container_width=True, type="primary"):
            ok, resp = reset_session_memory(session_id)
            if ok:
                st.session_state.memory_reset_confirm = False
                st.session_state.memory_data = None
                st.session_state.memory_loaded_session = None
                st.toast("已重置本会话记忆快照（全局偏好保留）。")
                st.rerun()
            else:
                err_msg = (resp or {}).get("error") or (resp or {}).get("detail") or "未知错误"
                st.error(f"重置失败：{err_msg}，请稍后重试。")
        if c_no.button("取消", key="mem_reset_no", use_container_width=True):
            st.session_state.memory_reset_confirm = False
            st.rerun()
    else:
        if st.button("🗑️ 重置本会话记忆", key="mem_reset_btn", use_container_width=True):
            st.session_state.memory_reset_confirm = True
            st.rerun()


# ============================================================================
# #14 能力探测 / 视觉上传 / TTS 播报 —— 工具函数
# ============================================================================
def fetch_capabilities():
    """进入页面时探测后端能力；失败默认全部降级（vision=false）。"""
    if st.session_state.capabilities_loaded:
        return st.session_state.capabilities
    data = _safe_get_json(f"{API_BASE_URL}/config/capabilities")
    if not isinstance(data, dict):
        data = {"vision_enabled": False, "voice_enabled": True, "memory_enabled": True,
                "interrupt_enabled": False, "_unavailable": True}
    # 防御式补全字段
    data.setdefault("vision_enabled", False)
    data.setdefault("voice_enabled", True)
    data.setdefault("asr_enabled", False)
    data.setdefault("memory_enabled", True)
    data.setdefault("interrupt_enabled", False)
    st.session_state.capabilities = data
    st.session_state.capabilities_cache = data
    st.session_state.capabilities_loaded = True
    return data


def encode_uploaded_image(uploaded_file):
    """把 st.file_uploader 的文件编码为纯 base64（契约默认 image_base64 字段）。
    返回 {"base64":..., "data_uri":..., "mime":..., "name":...}。"""
    raw = uploaded_file.getvalue()
    mime = uploaded_file.type or mimetypes.guess_type(uploaded_file.name)[0] or "image/png"
    b64 = base64.b64encode(raw).decode("ascii")
    return {
        "base64": b64,
        "data_uri": f"data:{mime};base64,{b64}",
        "mime": mime,
        "name": uploaded_file.name,
        "size": len(raw),
        "bytes": raw,  # 仅用于本会话内预览，不进入请求体
    }


def render_tts_button(text, key_prefix):
    """在每条助手回答旁注入「播报」按钮：用 components.v1.html 注入 speechSynthesis。
    - lang='zh-CN'，rate=1.0；
    - 不支持 speechSynthesis 时静默降级（按钮点击后浏览器侧不发声，Python 侧给出提示）。
    注意：st.components.v1.html 每次渲染都是独立 iframe，按钮通过 iframe 内 JS 自播，
    不依赖 Streamlit 回传，因此无需额外组件值。"""
    if not text:
        return
    # 转义后再嵌入 JS 字符串，避免引号/换行破坏脚本；用 json.dumps 保证合法 JS 字符串；
    # 额外转义 </ 防止回答文本中的 </script> 提前闭合 iframe 内脚本
    safe_text = json.dumps(text, ensure_ascii=False).replace("</", "<\\/")
    html = f"""
    <div style="display:flex;align-items:center;gap:8px;margin:2px 0 6px 0;">
      <button id="tts_{key_prefix}" type="button"
        style="cursor:pointer;border:1px solid #dadce0;background:#fff;color:#1f3a8a;
               border-radius:16px;padding:3px 12px;font-size:13px;">🔊 播报</button>
      <span id="tts_state_{key_prefix}" style="font-size:12px;color:#5f6368;"></span>
    </div>
    <script>
    (function () {{
      var btn = document.getElementById("tts_{key_prefix}");
      var state = document.getElementById("tts_state_{key_prefix}");
      if (!btn) return;
      if (!("speechSynthesis" in window) || !window.SpeechSynthesisUtterance) {{
        btn.disabled = true;
        btn.style.opacity = "0.5";
        state.textContent = "当前浏览器不支持语音播报";
        return;
      }}
      btn.addEventListener("click", function () {{
        try {{
          window.speechSynthesis.cancel();
          var u = new SpeechSynthesisUtterance({safe_text});
          u.lang = "zh-CN";
          u.rate = 1.0;
          u.pitch = 1.0;
          u.volume = 1.0;
          // 优先挑选中文语音（若系统提供）
          var voices = window.speechSynthesis.getVoices() || [];
          var zh = voices.find(function (v) {{ return v.lang && v.lang.toLowerCase().indexOf("zh") === 0; }});
          if (zh) u.voice = zh;
          u.onstart = function () {{ state.textContent = "正在播报…"; btn.textContent = "⏸ 停止"; }};
          u.onend = function () {{ state.textContent = ""; btn.textContent = "🔊 播报"; }};
          u.onerror = function () {{ state.textContent = "播报失败，请改用文字阅读"; btn.textContent = "🔊 播报"; }};
          window.speechSynthesis.speak(u);
        }} catch (e) {{
          state.textContent = "播报不可用：" + (e && e.message ? e.message : String(e));
        }}
      }});
      // 部分浏览器语音列表异步加载
      if (window.speechSynthesis.onvoiceschanged !== undefined) {{
        window.speechSynthesis.onvoiceschanged = function () {{}};
      }}
    }})();
    </script>
    """
    st.components.v1.html(html, height=44, scrolling=False)


def render_voice_component():
    """渲染本地 ASR 组件并处理回传文本。
    返回本轮待处理的语音文本（已消费则返回空串），由主流程决定填入输入框还是直接发送。"""
    if _voice_component is None:
        st.caption("语音组件未加载（组件目录缺失），请使用文字输入。")
        return ""
    try:
        value = _voice_component(key="voice_input_mic", default=None)
    except Exception as e:
        st.caption(f"语音组件渲染失败，已降级文字输入：{e}")
        return ""

    # 组件回传字符串（识别最终文本）。Streamlit 仅在值变化时返回新值。
    if isinstance(value, str) and value.strip():
        # 与上一次已消费文本去重，避免 rerun 重复触发
        if value.strip() != st.session_state.voice_text:
            st.session_state.voice_text = value.strip()
            st.session_state.voice_consumed = False
    if st.session_state.voice_text and not st.session_state.voice_consumed:
        text = st.session_state.voice_text
        st.session_state.voice_consumed = True
        return text
    return ""


def render_server_asr():
    """#14-voice 服务端语音识别：st.audio_input 录音 → POST /asr/transcribe → 文本。

    与浏览器原生组件（render_voice_component）产出同一消费流程：
    返回本轮待处理的语音文本（已消费则返回空串），由主流程决定填入输入框还是直接发送。
    """
    caps = st.session_state.get("capabilities_cache") or {}
    if not caps.get("asr_enabled"):
        st.caption(
            "服务端识别未配置：在 .env 设置 ASR_API_KEY（或直接复用 VISION_API_KEY）"
            "后任意浏览器可用；当前可切回「浏览器原生」（Edge 稳定）。"
        )
        return ""
    audio = st.audio_input("🎙️ 点击录音，说完自动上传识别", key="server_asr_input")
    if audio is None:
        return ""
    # 防止同一段录音在 rerun 时重复上传：用文件 id（缺省用字节哈希）去重
    fid = getattr(audio, "id", None) or f"{audio.name}_{len(audio.getvalue())}"
    if fid == st.session_state.get("server_asr_last_id"):
        return ""
    try:
        with st.spinner("服务端识别中..."):
            resp = requests.post(
                f"{API_BASE_URL}/asr/transcribe",
                files={"file": (audio.name or "recording.wav", audio.getvalue(),
                                audio.type or "audio/wav")},
                timeout=60,
            )
        if resp.status_code != 200:
            st.warning(f"服务端识别失败：{resp.status_code} {resp.text[:120]}，可切回浏览器原生方式（Edge 稳定）。")
            return ""
        text = (resp.json().get("text") or "").strip()
    except Exception as e:
        st.warning(f"服务端识别不可用（{e}），可切回浏览器原生方式（Edge 稳定）。")
        return ""
    if not text:
        st.warning("未识别到语音内容，请靠近麦克风重试。")
        st.session_state.server_asr_last_id = fid
        return ""
    st.session_state.server_asr_last_id = fid
    st.session_state.voice_text = text
    st.session_state.voice_consumed = False
    # 与浏览器原生组件一致的消费逻辑：未消费则本轮返回，由主流程 fill/send
    if st.session_state.voice_text and not st.session_state.voice_consumed:
        st.session_state.voice_consumed = True
        return st.session_state.voice_text
    return ""


def render_vision_upload(capabilities):
    """#14 可选视觉上传区（配置驱动）。
    - vision_enabled=true：显示 file_uploader、缩略图预览与「发送图片」按钮，
      图片编码为纯 base64 存入 st.session_state.pending_image，随下一条 /chat 请求体发送；
    - vision_enabled=false：灰色提示，不渲染上传控件。
    返回当前待发送图片 dict（无则 None）。
    """
    vision_enabled = bool((capabilities or {}).get("vision_enabled"))
    if not vision_enabled:
        st.caption(
            "🖼️ 视觉模型未配置：在 .env 设置 VISION_MODEL / VISION_API_KEY / VISION_BASE_URL 后可用。"
        )
        return None

    with st.container(border=True):
        st.markdown("**🖼️ 图片提问（可选）**")
        # 不使用 key：避免控件实例化后再写 session_state 触发 Streamlit 异常；
        # 文件选择由控件自身维护，待发图片由 pending_image 单独管理。
        up = st.file_uploader(
            "上传图片（PNG / JPG / JPEG / WebP）",
            type=VISION_ACCEPT_TYPES,
        )
        if up is not None:
            try:
                img = encode_uploaded_image(up)
                st.image(up, width=180)
                st.caption(f"已选择：{img['name']}（约 {img['size'] / 1024:.1f} KB）")
                if st.button("📤 发送图片（随下一条问题一起提交）", key="vision_send_btn",
                             use_container_width=True):
                    st.session_state.pending_image = img
                    st.toast("图片已就绪，请在下方输入问题后发送。")
                    st.rerun()
            except Exception as e:
                st.error(f"图片读取失败：{e}，请更换图片重试。")

        pending = st.session_state.get("pending_image")
        if pending:
            # 预览优先用原始字节，避免 data URI 字符串在 st.image 中不被识别
            st.image(pending.get("bytes") or pending.get("data_uri"), width=180)
            cc1, cc2 = st.columns([3, 1])
            cc1.caption(f"待发送图片：{pending.get('name', '')}")
            if cc2.button("移除图片", key="vision_clear_btn", use_container_width=True):
                st.session_state.pending_image = None
                st.rerun()
    return st.session_state.get("pending_image")


def _send_voice_draft():
    """语音草稿框「发送」回调：在控件实例化前读取文本并写入待发队列。"""
    txt = (st.session_state.get("voice_draft_editor") or "").strip()
    if txt:
        st.session_state.pending_voice_query = txt
    st.session_state.voice_draft = ""
    st.session_state.voice_draft_editor = ""


def _clear_voice_draft():
    """语音草稿框「清空」回调。"""
    st.session_state.voice_draft = ""
    st.session_state.voice_draft_editor = ""


def create_new_session():
    new_id = str(uuid.uuid4())
    st.session_state.sessions.append({
        "id": new_id,
        "title": "新对话",
        "messages": []
    })
    st.session_state.current_session_id = new_id
    st.session_state.map_url = ""
    st.session_state.review_action = None
    st.session_state.vision_unavailable_notice = None
    st.rerun()


def get_current_session():
    for s in st.session_state.sessions:
        if s["id"] == st.session_state.current_session_id:
            return s
    return None


def _post_chat_stream(payload, response_box):
    """统一的 /chat SSE 调用。
    返回 dict：{full_text, map_url, review_required, review_id, review}。
    - 普通回答：逐片渲染到 response_box；
    - 人工审核第一阶段：只捕获 review 事件，不渲染正文（正文为空）。
    """
    result = {
        "full_text": "",
        "map_url": "",
        "review_required": False,
        "review_id": "",
        "review": None,
        # #14 视觉：后端未配置视觉模型时下发 vision_unavailable 事件
        "vision_unavailable": False,
        "vision_message": "",
    }
    try:
        with requests.post(
                f"{API_BASE_URL}/chat",
                json=payload,
                stream=True,
                timeout=None  # 取消读取超时限制，心跳保活
        ) as r:
            # #P2 配额拒绝：429 不是 SSE，直接给可读提示，避免界面出现"空白回答"
            if r.status_code == 429:
                try:
                    info = r.json()
                except Exception:  # noqa: BLE001
                    info = {}
                wait = info.get("retry_after")
                msg = info.get("message") or "请求过于频繁，请稍后再试"
                tip = f"⏳ {msg}" + (f"（约 {wait} 秒后可重试）" if wait else "")
                result["full_text"] = tip
                response_box.markdown(tip)
                return result
            # SSE 事件名（event: 行）。联调事实：视觉未配置时后端先推
            #   event: vision_unavailable
            #   data: {"code":"vision_disabled","message":"...",...}
            # 旧解析器只看 data: 行且只认 vision_unavailable 布尔，会漏掉该事件。
            current_event = "message"
            for line in r.iter_lines():
                if not line:
                    # 空行是 SSE 事件分隔，复位事件名
                    current_event = "message"
                    continue
                line_str = line.decode("utf-8")
                # SSE 事件行：如 "event: vision_unavailable"
                if line_str.startswith("event:"):
                    current_event = line_str.split(":", 1)[1].strip()
                    continue
                if not line_str.startswith("data:"):
                    continue
                try:
                    data = json.loads(line_str[5:].lstrip())
                except json.JSONDecodeError:
                    current_event = "message"
                    continue
                # #14 视觉不可用事件：三种识别方式互为兜底
                # 1) 独立 event: vision_unavailable 行（A 现行契约）
                # 2) data.vision_unavailable == true（旧契约）
                # 3) data.code == "vision_disabled"（A 现行 data 体）
                vision_hit = (
                    current_event == "vision_unavailable"
                    or data.get("vision_unavailable") is True
                    or data.get("code") == "vision_disabled"
                )
                if vision_hit:
                    result["vision_unavailable"] = True
                    msg = (
                        data.get("message")
                        or data.get("detail")
                        or data.get("msg")
                        or data.get("hint")
                    )
                    if not msg:
                        msg = "视觉模型未配置（vision_disabled），已按纯文本处理。"
                    result["vision_message"] = str(msg)[:400]
                    current_event = "message"
                    continue
                # 心跳包跳过
                if data.get("heartbeat") is True:
                    current_event = "message"
                    continue
                # #P1 引用帧：只带 citations，不含正文；回填到 result 由 UI 渲染"依据"
                cits = data.get("citations")
                if isinstance(cits, list) and cits:
                    result["citations"] = [c for c in cits if isinstance(c, dict)]
                    current_event = "message"
                    continue
                # 人工审核事件（可能先于 [DONE] 到达）
                # 现行契约：data 含 review_required/review_id/review{reason,title,origin,
                # destination,duration_hour,detail,suggestion}；兼容旧字段与嵌套 payload。
                if data.get("review") and isinstance(data.get("review"), dict):
                    payload_review = data.get("review") or {}
                    result["review_required"] = True
                    result["review_id"] = data.get("review_id") or payload_review.get("review_id") or ""
                    result["review"] = payload_review.get("payload") or payload_review
                    current_event = "message"
                    continue
                if data.get("review_required") and data.get("review_id"):
                    result["review_required"] = True
                    result["review_id"] = data.get("review_id", "")
                    result["review"] = data.get("review") or {}
                    current_event = "message"
                    continue
                if data.get("content") == "[DONE]":
                    result["map_url"] = data.get("map_url", "")
                    # #T1/#T2：trace_id 与流式方式（token=真流式，chunked=降级分片）
                    result["trace_id"] = data.get("trace_id") or result.get("trace_id", "")
                    result["streaming"] = data.get("streaming") or result.get("streaming", "")
                    result["first_token_ms"] = data.get("first_token_ms") or result.get("first_token_ms")
                    # #P2 用量/成本：done 帧带 usage{questions,tokens,cost_cny,...}
                    if isinstance(data.get("usage"), dict):
                        result["usage"] = data["usage"]
                    if data.get("review_required"):
                        result["review_required"] = True
                        result["review_id"] = data.get("review_id") or result["review_id"]
                        result["review"] = data.get("review") or result["review"]
                    if data.get("vision_unavailable") is True:
                        result["vision_unavailable"] = True
                        result["vision_message"] = data.get("message") or result["vision_message"]
                    current_event = "message"
                    break
                # 普通正文分片
                piece = data.get("content", "")
                if piece:
                    result["full_text"] += piece
                    response_box.markdown(result["full_text"] + "▌")
                current_event = "message"
    except requests.exceptions.Timeout:
        result["full_text"] = "⚠️ 请求超时，请稍后再试。"
    except Exception as e:
        result["full_text"] = f"请求出错：{str(e)}"
    return result


def _render_citations(cits):
    """#P1 渲染"依据"：来源 / 文件 / 名称 / 相似度 / 片段；无引用时不渲染任何东西。"""
    if not cits:
        return
    with st.expander(f"📚 依据（{len(cits)} 条知识片段）", expanded=False):
        for c in cits:
            if not isinstance(c, dict):
                continue
            head = f"**{c.get('rank', '')}. {c.get('source') or '未知来源'}"
            if c.get("name"):
                head += f" · {c['name']}"
            if c.get("file"):
                head += f" · {c['file']}"
            head += "**"
            sim = c.get("cosine_sim")
            if isinstance(sim, (int, float)):
                head += f"　相似度 {sim:.3f}"
            st.markdown(head)
            if c.get("snippet"):
                st.caption(c["snippet"])
        st.caption("相似度由向量检索的 L2 距离换算（1 - distance/2，仅作相对参考）。")


def _render_review_card(pending):
    """渲染人工审核卡片：展示待确认路线，提供【确认继续】/【取消换方案】按钮。
    点击后把动作写入 st.session_state.review_action 并触发 rerun，由上方处理块发二次请求。"""
    review = pending.get("review") or {}
    rid = pending.get("review_id", "")
    with st.container(border=True):
        st.markdown(f"### 🛂 人工审核：{review.get('title', '需要人工确认')}")
        # A 现行契约：review.reason 为审核原因码（如 long_drive），映射为中文展示
        if review.get("reason"):
            reason_text = REVIEW_REASON_LABELS.get(review.get("reason"), review.get("reason"))
            st.caption(f"审核原因：{reason_text}")
        origin = review.get("origin", "")
        destination = review.get("destination", "")
        if origin or destination:
            st.markdown(f"**路线：** {origin} → {destination}")
        dur = review.get("duration_hour")
        if dur:
            try:
                st.markdown(f"**预计自驾时长：** 约 {float(dur):.1f} 小时（超过 3 小时阈值，需人工确认）")
            except (TypeError, ValueError):
                st.markdown(f"**预计自驾时长：** {dur} 小时")
        if review.get("detail"):
            st.info(review.get("detail"))
        if review.get("suggestion"):
            st.warning(review.get("suggestion"))
        c_ok, c_no = st.columns(2)
        if c_ok.button("✅ 确认继续自驾", key=f"rv_ok_{rid}", use_container_width=True, type="primary"):
            st.session_state.review_action = {"review_id": rid, "approved": True}
            st.rerun()
        if c_no.button("❌ 取消，换更合适方案", key=f"rv_no_{rid}", use_container_width=True):
            st.session_state.review_action = {"review_id": rid, "approved": False}
            st.rerun()


if len(st.session_state.sessions) == 0:
    create_new_session()

current_session = get_current_session()

#侧边栏：对话列表
with st.sidebar:
    st.markdown("### 🚩 延吉文旅 Agent")
    if st.button("➕ 新建对话", use_container_width=True, type="primary"):
        create_new_session()
    st.caption("🎬 演示模式：点击对话区上方快捷问题即可开始")

    # ===== #14 语音开关（语音输入总开关 / 语音播报开关 / 识别结果行为）=====
    with st.container(border=True):
        st.markdown("#### 🎙️ 语音设置")
        st.session_state.voice_input_enabled = st.toggle(
            "语音输入（麦克风）", value=st.session_state.voice_input_enabled,
            help="开启后在对话区显示麦克风按钮，使用浏览器原生语音识别（Chrome/Edge 推荐）。",
        )
        st.session_state.tts_enabled = st.toggle(
            "语音播报（回答朗读）", value=st.session_state.tts_enabled,
            help="开启后每条助手回答旁显示「播报」按钮，使用浏览器 speechSynthesis 朗读。",
        )
        st.session_state.voice_send_mode = st.radio(
            "语音识别结果处理",
            options=["fill", "send"],
            format_func=lambda x: "填入输入框（可编辑后发送）" if x == "fill" else "直接发送",
            index=0 if st.session_state.voice_send_mode == "fill" else 1,
            horizontal=False,
            help="「填入输入框」默认；「直接发送」识别完成后立即发起提问。",
        )
        _caps_asr = bool((st.session_state.get("capabilities_cache") or {}).get("asr_enabled"))
        st.session_state.voice_engine = st.radio(
            "识别方式",
            options=["browser", "server"],
            format_func=lambda x: "浏览器原生（Edge 稳定）" if x == "browser"
            else ("服务端识别（任意浏览器可用）" if _caps_asr else "服务端识别（未配置，配 ASR_API_KEY 后可用）"),
            index=0 if st.session_state.voice_engine == "browser" else 1,
            horizontal=False,
            help=(
                "浏览器原生：走浏览器内置识别，Edge 稳定；Chrome 在大陆基本不可用。"
                "服务端识别：录音上传后端转写（SiliconFlow SenseVoice），任意浏览器可用，"
                "在 .env 配置 ASR_API_KEY（或 VISION_API_KEY）后启用。"
            ),
        )
        if not st.session_state.voice_input_enabled:
            st.caption("语音输入已关闭，对话区不显示麦克风。")

    st.divider()

    # ===== #13 已记住的偏好（记忆可视化 + 重置）=====
    render_memory_panel(st.session_state.current_session_id)

    st.divider()
    st.markdown("#### 📋 历史记录")
    for s in st.session_state.sessions:
        if st.button(s["title"], use_container_width=True, key=s["id"]):
            st.session_state.current_session_id = s["id"]
            st.session_state.map_url = ""  # 切换会话时清空地图
            st.session_state.review_action = None  # 切换会话时丢弃未完成的审核动作
            st.session_state.vision_unavailable_notice = None  # 切换会话清空视觉提示
            # #13 切换会话后强制重新拉取该会话记忆
            st.session_state.memory_loaded_session = None
            st.session_state.memory_data = None
            st.session_state.memory_reset_confirm = False
            # #14 切换会话清空待发图片与语音文本，避免串会话
            st.session_state.pending_image = None
            st.session_state.voice_text = ""
            st.session_state.voice_consumed = False
            st.rerun()

#主页面：左聊天 + 右地图 双栏布局
st.markdown('<div class="title-box">👩‍🦯 延吉文旅智能导游</div>', unsafe_allow_html=True)

# 使用 st.columns 分栏，聊天占 7，地图占 3
chat_col, map_col = st.columns([7, 3])

with chat_col:
    # 聊天记录展示
    chat_container = st.container(height=600)  # 固定高度，内部滚动
    with chat_container:
        for _msg_idx, msg in enumerate(current_session["messages"]):
            with st.chat_message(msg["role"]):
                st.write(msg["content"])
                # #P1 引用：助手回答下方可展开"依据"
                if msg.get("role") == "assistant":
                    _render_citations(msg.get("citations"))
                    # #T1/#T2 观测角标：trace_id + 流式方式 + 首字延迟（演示时可直接指给面试官看）
                    if msg.get("trace_id"):
                        _bits = [f"trace {msg['trace_id']}"]
                        if msg.get("streaming"):
                            _bits.append("真流式" if msg["streaming"] == "token" else "分片降级")
                        if msg.get("first_token_ms"):
                            _bits.append(f"首字 {msg['first_token_ms']}ms")
                        _u = msg.get("usage") or {}
                        if _u.get("tokens"):
                            _bits.append(f"{_u['tokens']} tok · ¥{_u.get('cost_cny', 0):.4f}")
                        st.caption("🧭 " + " · ".join(_bits))
                # #14 TTS：侧边栏「语音播报」开启时，每条助手回答旁显示播报按钮
                if (
                    msg.get("role") == "assistant"
                    and st.session_state.tts_enabled
                    and msg.get("content")
                ):
                    render_tts_button(
                        msg["content"],
                        f"hist_{current_session['id'][:8]}_{_msg_idx}",
                    )

    # #14 视觉不可用提示：由上一轮 SSE 写入 session_state，rerun 后在此稳定展示一次。
    # 不能只在发送块直接 st.warning：该块末尾会 st.rerun()，警告会被重跑清掉。
    if st.session_state.get("vision_unavailable_notice"):
        st.warning(st.session_state.vision_unavailable_notice)
        st.session_state.vision_unavailable_notice = None

    # #14 进入页面时探测后端能力（失败默认 vision_enabled=false 降级）
    capabilities = fetch_capabilities()

    # ===== 人工审核：处理用户点击【确认/取消】后的第二阶段请求 =====
    if st.session_state.get("review_action"):
        action = st.session_state.review_action
        pending = current_session.get("pending_review") or {}
        if action.get("review_id") and pending.get("review_id") == action.get("review_id"):
            response_box = st.empty()
            payload = {
                "session_id": current_session["id"],
                "query": pending.get("query", ""),
                "user_memory": {},
                "history": pending.get("history", []),
                "review_id": action["review_id"],
                "approved": bool(action["approved"]),
            }
            # #14 若首轮携带图片，续跑时一并回传（防御式，后端可忽略）
            if pending.get("image_base64"):
                payload["image_base64"] = pending["image_base64"]
                payload["image_mime"] = pending.get("image_mime", "")
                payload["image_name"] = pending.get("image_name", "")
            res = _post_chat_stream(payload, response_box)
            response_box.markdown(res["full_text"])
            # #14 视觉不可用事件：写入 state，由聊天列顶部在 rerun 后稳定展示
            if res.get("vision_unavailable"):
                st.session_state.vision_unavailable_notice = (
                    res.get("vision_message") or "视觉模型未配置，已按纯文本回答。"
                )
            if res["full_text"]:
                current_session["messages"].append({"role": "assistant", "content": res["full_text"], "citations": res.get("citations") or [], "trace_id": res.get("trace_id") or "", "streaming": res.get("streaming") or "", "first_token_ms": res.get("first_token_ms"), "usage": res.get("usage") or {}})
            if res.get("map_url"):
                st.session_state.map_url = res["map_url"]
            # #13 一轮对话结束后刷新侧边栏记忆区块
            st.session_state.memory_loaded_session = None
            # 审核闭环结束，清理待审状态
            current_session.pop("pending_review", None)
            st.session_state.pop("review_action", None)
            st.rerun()
        else:
            # 审核会话不匹配（已过期/切换会话），丢弃动作并刷新
            st.session_state.pop("review_action", None)
            st.rerun()

    # ===== 待审核卡片（第一阶段命中后展示，等待用户点击确认/取消）=====
    if current_session.get("pending_review"):
        _render_review_card(current_session["pending_review"])

    # 演示快捷问题（点击后自动填入并发送，不影响手动输入）
    if "pending_demo_query" not in st.session_state:
        st.session_state.pending_demo_query = ""
    # #14 语音直接发送 / 草稿发送的待发文本
    if "pending_voice_query" not in st.session_state:
        st.session_state.pending_voice_query = ""
    if "voice_draft" not in st.session_state:
        st.session_state.voice_draft = ""

    DEMO_CHIPS = [
        ("延边大学在哪？", "延边大学在哪？"),
        ("延吉必吃美食", "延吉有什么必吃美食？"),
        ("2天1晚行程规划", "帮我规划一个延吉2天1晚行程，预算1000元左右，带老人，不要太赶"),
        ("天气与穿搭", "延吉现在天气怎么样？第一次去冬天要注意什么？"),
    ]
    chip_cols = st.columns(len(DEMO_CHIPS))
    for _i, (_label, _full_q) in enumerate(DEMO_CHIPS):
        if chip_cols[_i].button(_label, key=f"demo_chip_{_i}", use_container_width=True):
            st.session_state.pending_demo_query = _full_q
            st.rerun()

    # ===== #14 语音输入（侧边栏总开关开启时才渲染；识别方式可选浏览器原生/服务端）=====
    if st.session_state.voice_input_enabled:
        if st.session_state.voice_engine == "server":
            voice_recognized = render_server_asr()
        else:
            voice_recognized = render_voice_component()
        if voice_recognized:
            if st.session_state.voice_send_mode == "send":
                # 直接发送：交给下方统一发送逻辑
                st.session_state.pending_voice_query = voice_recognized
            else:
                # 填入输入框：Streamlit 的 st.chat_input 不支持程序化赋值，
                # 因此用可编辑草稿框承接识别文本，用户确认/修改后点「发送语音文本」
                st.session_state.voice_draft = voice_recognized
                st.session_state.voice_draft_editor = voice_recognized
                st.rerun()

        # 语音草稿框（填入模式）
        if st.session_state.get("voice_draft"):
            with st.container(border=True):
                st.markdown("**🎙️ 语音识别结果（可编辑后发送）**")
                draft_text = st.text_area(
                    "语音文本", key="voice_draft_editor", height=80, label_visibility="collapsed"
                )
                d_c1, d_c2 = st.columns([3, 1])
                # 使用 on_click 回调：widget key（voice_draft_editor）只能在回调中安全改写
                d_c1.button("📤 发送语音文本", key="voice_draft_send",
                           type="primary", use_container_width=True,
                           on_click=_send_voice_draft)
                d_c2.button("清空", key="voice_draft_clear", use_container_width=True,
                            on_click=_clear_voice_draft)
                if not (draft_text or "").strip():
                    st.caption("提示：识别文本为空时可直接在上方框内手动输入。")

    # ===== #14 可选视觉上传（capabilities 驱动，未配置时仅灰色提示）=====
    render_vision_upload(capabilities)

    # 输入框
    user_input = st.chat_input("输入你的问题，例如：帽儿山怎么走、延吉美食推荐")

    # 快捷按钮触发：优先使用待发送问题（演示 chip > 语音直接发送/草稿发送）
    if not user_input and st.session_state.pending_demo_query:
        user_input = st.session_state.pending_demo_query
        st.session_state.pending_demo_query = ""
    if not user_input and st.session_state.get("pending_voice_query"):
        user_input = st.session_state.pending_voice_query
        st.session_state.pending_voice_query = ""

    if user_input:
        # 追加本轮用户消息前，先取出“此前”最近 10 条对话历史，
        # 随 /chat 发给后端做指代消解（例如“那他的人均多少钱”能补全为上一轮地点）。
        history_payload = [
            {"role": m.get("role", ""), "content": m.get("content", "")}
            for m in current_session["messages"][-10:]
            if m.get("content")
        ]

        # 新提问会取消尚未处理的人工审核，避免旧审核卡片残留
        current_session.pop("pending_review", None)
        st.session_state.pop("review_action", None)

        # #14 待发送图片（纯 base64，按契约默认字段 image_base64）
        pending_img = st.session_state.get("pending_image")

        # 追加用户提问（若带图，在消息内容后附加图片标记，便于历史展示）
        user_msg_content = user_input
        if pending_img:
            user_msg_content = f"{user_input}\n\n🖼️ [已附带图片：{pending_img.get('name', '')}]"
        current_session["messages"].append({"role": "user", "content": user_msg_content})

        # 准备接收流式回答
        response_box = st.empty()
        payload = {
            "session_id": current_session["id"],
            "query": user_input,
            "user_memory": {},
            # 多轮历史，供后端指代消解/问题改写
            "history": history_payload,
        }
        # #14 视觉：图片 base64 与 query 一起放入 /chat 请求体
        if pending_img:
            payload["image_base64"] = pending_img["base64"]
            payload["image_mime"] = pending_img.get("mime", "")
            payload["image_name"] = pending_img.get("name", "")
        res = _post_chat_stream(payload, response_box)
        response_box.markdown(res["full_text"])

        # #14 视觉不可用事件：写入 state，由聊天列顶部在 rerun 后稳定展示（避免被末尾 rerun 清掉）
        if res.get("vision_unavailable"):
            st.session_state.vision_unavailable_notice = (
                res.get("vision_message") or "视觉模型未配置，已按纯文本回答。"
            )

        # 第一阶段命中人工审核：保存待审上下文并渲染审核卡片，不追加空回答
        if res.get("review_required"):
            pending_review = {
                "review_id": res.get("review_id", ""),
                "review": res.get("review") or {},
                "query": user_input,
                "history": history_payload,
            }
            # #14 若本轮带图，把图片字段带入审核续跑请求
            if pending_img:
                pending_review["image_base64"] = pending_img["base64"]
                pending_review["image_mime"] = pending_img.get("mime", "")
                pending_review["image_name"] = pending_img.get("name", "")
            current_session["pending_review"] = pending_review
            # 图片已被审核上下文接管，清空待发区避免重复携带
            st.session_state.pending_image = None
            st.rerun()

        # 正常回答：追加助手消息、更新标题、处理地图
        if res["full_text"]:
            current_session["messages"].append({"role": "assistant", "content": res["full_text"], "citations": res.get("citations") or [], "trace_id": res.get("trace_id") or "", "streaming": res.get("streaming") or "", "first_token_ms": res.get("first_token_ms"), "usage": res.get("usage") or {}})

        # 更新标题
        if current_session["title"] == "新对话":
            title = user_input[:12] + "..." if len(user_input) > 12 else user_input
            current_session["title"] = title

        # 处理地图
        if res.get("map_url"):
            st.session_state.map_url = res["map_url"]

        # #14 本轮图片已消费，清空待发图片（上传控件自身保留文件选择，可手动移除）
        if pending_img:
            st.session_state.pending_image = None

        # #13 一轮对话 SSE 完成后自动刷新侧边栏记忆区块
        st.session_state.memory_loaded_session = None
        st.rerun()

#右侧地图区
with map_col:
    st.markdown("### 🗺️ 实时导览")
    if st.session_state.map_url:
        st.components.v1.iframe(st.session_state.map_url, height=500, scrolling=True)
    else:
        st.info("👈 请在左侧提问需要定位的地点（如：延边大学在哪），地图将在此处展示。")
        # 离线兜底占位：不依赖外网图片，避免现场断网时右侧出现裂图
        st.markdown(
            """
            <div style="
                height:300px; border-radius:12px;
                background:linear-gradient(135deg,#e8f0fe 0%,#f6f9ff 100%);
                border:1px dashed #9db8e8;
                display:flex; flex-direction:column; align-items:center; justify-content:center;
                color:#3b5b92; text-align:center; font-size:16px; line-height:1.8;">
                <div style="font-size:42px;">🗺️</div>
                <div>地图等待中</div>
                <div style="font-size:13px;color:#7a8db0;">提问地点后，这里会显示高德地图定位</div>
            </div>
            """,
            unsafe_allow_html=True,
        )
