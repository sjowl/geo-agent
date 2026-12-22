# -*- coding: utf-8 -*-
"""
core/vision.py
==============
#14 视觉可选后端（零重型依赖：不下载/不加载任何本地视觉模型）。

设计原则：
    1. 默认完全关闭：未配置 VISION_MODEL 或密钥时，vision_enabled()=False，
       /chat 走纯文本流程，并通过 SSE 推送 event: vision_unavailable 友好提示；
    2. 仅当显式配置 VISION_MODEL 且（VISION_API_KEY 或 API_KEY）存在时启用，
       使用 langchain-openai 的 ChatOpenAI 以 OpenAI 兼容 image_url(data URI)
       方式调用远端视觉模型，理解结果以文本形式并入用户 query 后再走 LangGraph；
    3. DeepSeek deepseek-chat 为纯文本模型，本模块不做任何“假装支持图像”的处理：
       若用户把 VISION_MODEL 配成 deepseek-chat，调用会由远端返回错误，
       本模块捕获后返回 ok=False，由上层推送 vision_unavailable/vision_error；
    4. 不向镜像塞入 torch/transformers 等重型视觉依赖。

环境变量（.env.example 仅追加占位键，不写真实值）：
    VISION_MODEL   视觉模型名（如 gpt-4o-mini / qwen-vl-max 等），留空=关闭
    VISION_API_KEY 视觉模型 Key（留空时回退使用 API_KEY）
    VISION_BASE_URL 可选，OpenAI 兼容基址，默认 https://api.openai.com/v1
"""

import os
import base64
from typing import Any, Dict

DEFAULT_VISION_BASE_URL = "https://api.openai.com/v1"

# 视觉理解默认提示词：聚焦旅游场景信息提取
DEFAULT_VISION_PROMPT = (
    "请简要描述这张图片的内容；若包含旅游相关信息（景点、美食、菜单、路线、"
    "文字标识、价格、营业时间等）请重点提取，并用中文输出可用于导游问答的要点。"
)


def vision_config() -> Dict[str, str]:
    """读取视觉配置（不打印密钥）。"""
    return {
        "model": (os.getenv("VISION_MODEL") or "").strip(),
        "api_key": (os.getenv("VISION_API_KEY") or "").strip()
        or (os.getenv("API_KEY") or "").strip(),
        "base_url": (os.getenv("VISION_BASE_URL") or "").strip() or DEFAULT_VISION_BASE_URL,
    }


def vision_enabled() -> bool:
    """启用条件：VISION_MODEL 非空 且（VISION_API_KEY 或 API_KEY）存在。"""
    cfg = vision_config()
    return bool(cfg["model"]) and bool(cfg["api_key"])


def interrupt_enabled() -> bool:
    """#11 真中断是否可用（延迟导入 core.agent，避免循环依赖）。"""
    try:
        from core import agent as _agent
        return bool(getattr(_agent, "INTERRUPT_ENABLED", False))
    except Exception:
        return False


def capabilities() -> Dict[str, Any]:
    """GET /config/capabilities 返回体。"""
    # 服务端 ASR：延迟导入避免循环依赖
    try:
        from core import asr as _asr
        asr_enabled = bool(_asr.asr_enabled())
    except Exception:
        asr_enabled = False
    return {
        "vision_enabled": vision_enabled(),
        "voice_enabled": True,   # 浏览器原生语音（Edge）始终可用
        "asr_enabled": asr_enabled,  # 服务端语音识别（任意浏览器）
        "memory_enabled": True,
        "interrupt_enabled": interrupt_enabled(),
    }


def _normalize_data_uri(image_base64: str) -> str:
    """把可能带 data:image/...;base64, 前缀的输入统一成 data URI；返回 (mime, b64)。"""
    raw = (image_base64 or "").strip()
    mime = "image/png"
    if raw.startswith("data:"):
        head, _, rest = raw.partition(",")
        # head 形如 data:image/jpeg;base64
        if ";" in head:
            mime = head[5:].split(";")[0] or mime
        raw = rest
    return mime, raw


def describe_image(image_base64: str, prompt: str = DEFAULT_VISION_PROMPT) -> Dict[str, Any]:
    """调用远端视觉模型理解图片。

    返回：
        成功 {"ok": True, "text": str, "model": str}
        未配置 {"ok": False, "code": "vision_disabled", "message": str}
        非法图片 {"ok": False, "code": "bad_image", "message": str}
        调用失败 {"ok": False, "code": "vision_error", "message": str}
    """
    if not vision_enabled():
        return {
            "ok": False,
            "code": "vision_disabled",
            "message": (
                "当前未配置视觉模型（VISION_MODEL / VISION_API_KEY），已按纯文本流程处理。"
                "如需图片理解，请在 .env 中设置 VISION_MODEL、VISION_API_KEY（或 API_KEY）、"
                "VISION_BASE_URL（可选）后重启 api 服务。"
            ),
        }
    try:
        cfg = vision_config()
        mime, b64 = _normalize_data_uri(image_base64)
        if not b64:
            return {"ok": False, "code": "bad_image", "message": "image_base64 为空。"}
        # 仅做轻量 base64 合法性校验（不整段解码，避免大图占用）
        try:
            probe = b64[:2048]
            base64.b64decode(probe + "=" * (-len(probe) % 4), validate=False)
        except Exception:
            return {"ok": False, "code": "bad_image", "message": "image_base64 不是合法的 base64 图片数据。"}

        # 延迟导入，未配置视觉时不依赖 langchain-openai 的图像能力
        from langchain_openai import ChatOpenAI
        from langchain_core.messages import HumanMessage

        llm = ChatOpenAI(
            model=cfg["model"],
            api_key=cfg["api_key"],
            base_url=cfg["base_url"],
            temperature=0,
        )
        data_uri = f"data:{mime};base64,{b64}"
        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ])
        resp = llm.invoke([message])
        text = getattr(resp, "content", "") or ""
        if isinstance(text, list):
            parts = []
            for seg in text:
                if isinstance(seg, dict):
                    parts.append(seg.get("text", "") or "")
                else:
                    parts.append(str(seg))
            text = "".join(parts)
        text = (text or "").strip()
        if not text:
            return {"ok": False, "code": "vision_error", "message": "视觉模型返回为空。"}
        return {"ok": True, "text": text, "model": cfg["model"]}
    except Exception as e:
        return {"ok": False, "code": "vision_error", "message": f"视觉理解调用失败：{e}"}
