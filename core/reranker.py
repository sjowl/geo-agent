# -*- coding: utf-8 -*-
"""
core/reranker.py
================
#24（用户口径 #16 推理性能）可选「检索后重排」模块。

设计原则（与 #23 存储/鉴权一致：默认关闭、显式开启、失败降级、绝不阻断主链路）：

1. RERANKER_ENABLED 默认 false；关闭时 core.rag 不会调用本模块，检索输出与旧版一致。
2. 两种后端（由 RERANKER_HTTP_URL 是否配置决定）：
   - local（默认）：sentence-transformers CrossEncoder（主镜像已含 sentence-transformers 2.7.0，
     无需在 requirements.optional.txt 重复 pin）；模型名由 RERANKER_MODEL 配置，
     缓存目录由 RERANKER_CACHE_DIR 配置（容器内默认走 /root/.cache/huggingface 挂载）。
   - http：OpenAI/TEI 风格的 /rerank 接口（RERANKER_HTTP_URL / RERANKER_HTTP_MODEL），
     使用主清单已有的 requests（镜像不含 httpx，故不引入新 HTTP 依赖）。
3. 模型下载/加载失败、HTTP 不可达/鉴权失败/响应结构异常：捕获异常并标记
   reranker_degraded=true，返回原始文档顺序，由 core.rag 在检索元数据中透传，请求仍正常返回。
4. 本模块只负责「打分 + 排序」，不做删除/重建向量库等危险操作。

最小 HTTP 请求/响应映射（不同厂商字段可能不同，启用时按实际服务调整）：
    POST {RERANKER_HTTP_URL}
    Header: Content-Type: application/json
    Body:   {"model": "<RERANKER_HTTP_MODEL>", "query": "<query>", "documents": ["...", "..."]}
    Resp:   {"results": [{"index": 0, "relevance_score": 0.91}, ...]}
"""

import os
import time
from typing import List, Tuple, Dict, Any, Optional

from dotenv import load_dotenv

# 与 core/rag.py、core/agent.py 一致：从项目根目录加载 .env
load_dotenv()

# ===== #24 Reranker 配置（全部默认关闭/默认值，不配置即旧行为）=====
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# 本地 cross-encoder 模型名（BGE reranker 系列为常用选择；离线环境需提前把模型放入缓存）
RERANKER_MODEL = os.getenv("RERANKER_MODEL", "BAAI/bge-reranker-v2-m3").strip()
# 可选：本地模型缓存目录（留空用 sentence-transformers 默认缓存，容器内即 /root/.cache/huggingface）
RERANKER_CACHE_DIR = os.getenv("RERANKER_CACHE_DIR", "").strip()
# HTTP rerank 服务地址（如 http://127.0.0.1:8080/rerank；配置后优先于本地后端）
RERANKER_HTTP_URL = os.getenv("RERANKER_HTTP_URL", "").strip().rstrip("/")
RERANKER_HTTP_MODEL = os.getenv("RERANKER_HTTP_MODEL", "").strip()
RERANKER_TIMEOUT = float(os.getenv("RERANKER_TIMEOUT", "30") or "30")

# 单例（惰性初始化，import 本模块不加载模型/不发请求）
_reranker_instance: Optional["RerankerManager"] = None


def is_enabled() -> bool:
    """供 core.rag 门控：仅 RERANKER_ENABLED=true 时才接入重排。"""
    return RERANKER_ENABLED


class _LocalCrossEncoderReranker:
    """本地 sentence-transformers CrossEncoder 后端。"""

    backend = "local"

    def __init__(self, model_name: str, cache_dir: Optional[str]):
        # 延迟导入：未启用 reranker 时不要求 sentence-transformers 之外的额外成本
        from sentence_transformers import CrossEncoder

        # 兼容 sentence-transformers 2.7.0：CrossEncoder 首参为 model_name（非 model_name_or_path），
        # 且该版本构造函数不接受 cache_folder；缓存目录通过 HF 环境变量指定。
        if cache_dir:
            os.environ.setdefault("HF_HOME", cache_dir)
            os.environ.setdefault("HUGGINGFACE_HUB_CACHE", os.path.join(cache_dir, "hub"))
        self.model = CrossEncoder(model_name, device="cpu")
        self.model_name = model_name

    def predict_scores(self, query: str, docs: List[Any]) -> List[float]:
        pairs = [(query, d.page_content) for d in docs]
        scores = self.model.predict(pairs)
        return [float(s) for s in scores]


class _HttpReranker:
    """HTTP rerank 后端（requests 同步实现，与检索链路同步调用一致）。"""

    backend = "http"

    def __init__(self, url: str, model: str, timeout: float):
        if not url:
            raise RuntimeError("RERANKER_ENABLED=true 且选择 HTTP 后端，但 RERANKER_HTTP_URL 未配置")
        if not model:
            raise RuntimeError("RERANKER_ENABLED=true 且选择 HTTP 后端，但 RERANKER_HTTP_MODEL 未配置")
        self.url = url
        self.model = model
        self.timeout = timeout

    def predict_scores(self, query: str, docs: List[Any]) -> List[float]:
        import requests  # 主清单 requirements.txt 已含 requests==2.34.2

        payload = {
            "model": self.model,
            "query": query,
            "documents": [d.page_content for d in docs],
        }
        resp = requests.post(
            self.url,
            json=payload,
            timeout=self.timeout,
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP rerank 服务返回 HTTP {resp.status_code}：{resp.text[:300]}")
        try:
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"HTTP rerank 响应不是合法 JSON：{e!r}; body={resp.text[:300]}") from e
        results = data.get("results")
        if not isinstance(results, list) or len(results) != len(docs):
            raise RuntimeError(
                f"HTTP rerank 响应结构异常：期望 results 长度 {len(docs)}，实际 {type(results).__name__}"
            )
        scores: List[Optional[float]] = [None] * len(docs)
        for item in results:
            try:
                idx = int(item["index"])
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"HTTP rerank 结果缺少合法 index：{item!r}") from e
            if not (0 <= idx < len(docs)):
                raise RuntimeError(f"HTTP rerank index 越界：{idx}（共 {len(docs)} 条）")
            scores[idx] = float(item.get("relevance_score", item.get("score", 0.0)))
        if any(s is None for s in scores):
            raise RuntimeError("HTTP rerank 响应缺少部分 index 的分数")
        return [float(s) for s in scores]


class RerankerManager:
    """重排管理器：初始化失败/打分失败均降级，不向调用方抛异常。"""

    def __init__(self):
        self._inner: Optional[Any] = None
        self._init_error: Optional[str] = None
        self.backend: Optional[str] = None
        self.model_name: Optional[str] = None
        try:
            if RERANKER_HTTP_URL:
                self._inner = _HttpReranker(RERANKER_HTTP_URL, RERANKER_HTTP_MODEL, RERANKER_TIMEOUT)
                self.backend = "http"
                self.model_name = RERANKER_HTTP_MODEL
            else:
                self._inner = _LocalCrossEncoderReranker(RERANKER_MODEL, RERANKER_CACHE_DIR or None)
                self.backend = "local"
                self.model_name = RERANKER_MODEL
        except Exception as e:  # noqa: BLE001 - 初始化失败必须被捕获并降级
            self._init_error = repr(e)
            self._inner = None
            self.backend = None
            self.model_name = None

    @property
    def degraded(self) -> bool:
        return self._inner is None

    def rerank_documents(
        self, query: str, docs: List[Any], top_n: Optional[int] = None
    ) -> Tuple[List[Any], Dict[str, Any]]:
        """返回 (重排后文档列表, 元数据)。任何失败都返回原顺序文档并标记 reranker_degraded=true。"""
        meta: Dict[str, Any] = {
            "reranker_enabled": True,
            "backend": self.backend,
            "model": self.model_name,
            "n_in": len(docs),
            "reranker_degraded": False,
        }
        if self._inner is None:
            meta.update({"reranker_degraded": True, "reason": f"init_failed:{self._init_error}",
                        "n_out": len(docs)})
            return list(docs), meta
        try:
            t0 = time.perf_counter()
            scores = self._inner.predict_scores(query, docs)
            ranked = sorted(zip(docs, scores), key=lambda x: x[1], reverse=True)
            out_docs = [d for d, _ in ranked]
            meta.update(
                {
                    "rerank_latency_s": round(time.perf_counter() - t0, 4),
                    "scores": [round(s, 6) for _, s in ranked],
                    "n_out": len(out_docs),
                }
            )
            if top_n and top_n > 0:
                out_docs = out_docs[:top_n]
                meta["n_out"] = len(out_docs)
            return out_docs, meta
        except Exception as e:  # noqa: BLE001 - 打分失败降级到基础检索顺序
            meta.update({"reranker_degraded": True, "reason": f"predict_failed:{e!r}"})
            return list(docs), meta


def get_reranker() -> RerankerManager:
    """单例获取管理器（首次调用时惰性初始化；失败结果也缓存，避免每次请求重复加载/连接）。"""
    global _reranker_instance
    if _reranker_instance is None:
        _reranker_instance = RerankerManager()
    return _reranker_instance
