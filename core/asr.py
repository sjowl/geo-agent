# -*- coding: utf-8 -*-
"""
core/asr.py
===========
#14-voice 服务端语音识别（ASR）可选后端。

设计原则（与 core/vision.py 保持一致）：
    1. 默认零依赖、完全降级：未配置 ASR_API_KEY（或复用 VISION_API_KEY）时
       asr_enabled()=False，前端仍可用浏览器原生 Web Speech API（Edge 稳定）；
    2. 配置后走 OpenAI 兼容 /audio/transcriptions（默认硅基流动
       FunAudioLLM/SenseVoiceSmall，免费模型，国内直连），
       让 Chrome / 微信内嵌浏览器等无法使用浏览器原生识别的环境也能语音提问；
    3. 失败绝不抛异常到路由层，统一返回结构化 dict。

环境变量：
    ASR_MODEL     识别模型名，默认 FunAudioLLM/SenseVoiceSmall
    ASR_API_KEY   识别服务 Key（留空回退 VISION_API_KEY）
    ASR_BASE_URL  OpenAI 兼容基址，默认 https://api.siliconflow.cn/v1
"""

import os
from typing import Any, Dict

DEFAULT_ASR_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"

# 上传音频大小上限（25MB，硅基流动/主流兼容服务一致的量级）
MAX_AUDIO_BYTES = 25 * 1024 * 1024


def asr_config() -> Dict[str, str]:
    """读取 ASR 配置（不打印密钥）。"""
    return {
        "model": (os.getenv("ASR_MODEL") or "").strip() or DEFAULT_ASR_MODEL,
        "api_key": (os.getenv("ASR_API_KEY") or "").strip()
        or (os.getenv("VISION_API_KEY") or "").strip(),
        "base_url": (os.getenv("ASR_BASE_URL") or "").strip().rstrip("/")
        or DEFAULT_ASR_BASE_URL,
    }


def asr_enabled() -> bool:
    """启用条件：ASR_API_KEY（或复用的 VISION_API_KEY）存在。"""
    return bool(asr_config()["api_key"])


def transcribe(audio_bytes: bytes, filename: str = "recording.wav",
               mime: str = "audio/wav") -> Dict[str, Any]:
    """把音频字节流传给远端 ASR，返回：

        成功   {"ok": True,  "text": str, "model": str}
        未配置 {"ok": False, "code": "asr_disabled", "message": str}
        空/超大 {"ok": False, "code": "bad_audio",  "message": str}
        失败   {"ok": False, "code": "asr_error",   "message": str}
    """
    if not asr_enabled():
        return {
            "ok": False,
            "code": "asr_disabled",
            "message": (
                "当前未配置服务端语音识别（ASR_API_KEY / VISION_API_KEY）。"
                "可继续使用浏览器原生识别（Edge 浏览器稳定），"
                "或在 .env 配置 ASR_API_KEY 后重启 api 服务。"
            ),
        }
    if not audio_bytes:
        return {"ok": False, "code": "bad_audio", "message": "音频内容为空。"}
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return {"ok": False, "code": "bad_audio",
                "message": f"音频超过 {MAX_AUDIO_BYTES // (1024 * 1024)}MB 上限。"}

    cfg = asr_config()
    try:
        # 延迟导入：未配置 ASR 时不引入任何网络库依赖
        import requests

        resp = requests.post(
            f"{cfg['base_url']}/audio/transcriptions",
            headers={"Authorization": f"Bearer {cfg['api_key']}"},
            files={"file": (filename or "recording.wav", audio_bytes, mime or "audio/wav")},
            data={"model": cfg["model"]},
            timeout=60,
        )
        if resp.status_code != 200:
            return {
                "ok": False,
                "code": "asr_error",
                "message": f"ASR 服务返回 {resp.status_code}：{resp.text[:200]}",
            }
        data = resp.json()
        text = (data.get("text") or "").strip()
        if not text:
            return {"ok": False, "code": "asr_error", "message": "识别结果为空（可能没有说话或音频损坏）。"}
        return {"ok": True, "text": text, "model": cfg["model"]}
    except Exception as e:  # noqa: BLE001 - 上层路由统一兜底
        return {"ok": False, "code": "asr_error", "message": f"语音识别调用失败：{e}"}
