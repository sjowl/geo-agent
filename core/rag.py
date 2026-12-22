import os
import re
import time
from contextvars import ContextVar
from typing import Optional, List, Dict, Any

import pandas as pd
import requests
from dotenv import load_dotenv

# 加载 .env 环境变量
load_dotenv()
os.environ['HF_ENDPOINT'] = 'https://hf-mirror.com'
# 指定 Chroma 使用 Python SegmentAPI 后端（本机 1.5.9 Rust 绑定段错误，已降到 1.4.1）
os.environ.setdefault('CHROMA_API_IMPL', 'chromadb.api.segment.SegmentAPI')

# ===== #24 推理性能可选能力（默认全部关闭；不配置即与旧版行为一致）=====
# MultiQuery 改写检索门控：false（默认）时 rag_search 走 base_retriever 单查询路径，
# 不调用改写 LLM；true 时启用 MultiQueryRetriever + EnsembleRetriever(RRF)。
MULTIQUERY_ENABLED = os.getenv("MULTIQUERY_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# 单次 MQ 子查询上限（默认 3；仅在 !=3 时自定义 prompt 限制，默认值沿用 LangChain 默认 prompt）
MULTIQUERY_MAX_PER_QUERY = int(os.getenv("MULTIQUERY_MAX_PER_QUERY", "3") or "3")
# 嵌入后端：local（默认，BGE 本地模型，结果不变）| http（OpenAI 兼容 /v1/embeddings，兼容 TEI）| onnx（预留）
EMBEDDING_BACKEND = os.getenv("EMBEDDING_BACKEND", "local").strip().lower()
EMBEDDING_BASE_URL = os.getenv("EMBEDDING_BASE_URL", "").strip().rstrip("/")
EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", "").strip()
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "").strip()

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_chroma import Chroma
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_core.documents import Document
from langchain_classic.retrievers import EnsembleRetriever, MultiQueryRetriever

from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

# 接入 DeepSeek 大模型
# 从环境变量读取
llm = ChatOpenAI(
    model="deepseek-chat",
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1",
    temperature=0.3
)

#本地 BGE 向量化模型配置（#24：抽成工厂，默认 local 路径参数与旧版逐字一致，结果不变）
def _build_local_embeddings():
    return HuggingFaceEmbeddings(
        model_name="BAAI/bge-small-zh-v1.5",
        model_kwargs={'device': 'cpu'},
        encode_kwargs={'normalize_embeddings': True}
    )


class HttpEmbeddings:
    """#24 HTTP 嵌入后端：OpenAI 兼容 /v1/embeddings（兼容 TEI），requests 同步实现。

    - 读取 EMBEDDING_BASE_URL / EMBEDDING_API_KEY / EMBEDDING_MODEL；
    - 校验返回条数与向量维度，连接失败/鉴权失败/模型不匹配均抛出带明确提示的 RuntimeError；
    - 实现 langchain 嵌入接口 embed_query / embed_documents，可直接传给 Chroma。
    """

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 60.0):
        if not base_url:
            raise RuntimeError(
                "[EMBEDDING_BACKEND=http] 未配置 EMBEDDING_BASE_URL（如 http://host:8080/v1 或 TEI 根地址）"
            )
        if not model:
            raise RuntimeError("[EMBEDDING_BACKEND=http] 未配置 EMBEDDING_MODEL（嵌入模型名）")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._dim: Optional[int] = None

    def _endpoint(self) -> str:
        url = self.base_url
        if not url.endswith("/embeddings"):
            url = url + "/embeddings"
        return url

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, texts: List[str]) -> List[List[float]]:
        payload = {"model": self.model, "input": texts}
        try:
            resp = requests.post(
                self._endpoint(), headers=self._headers(), json=payload, timeout=self.timeout
            )
        except requests.exceptions.RequestException as e:
            raise RuntimeError(
                f"[EMBEDDING_BACKEND=http] 连接失败 {self._endpoint()}：{e!r}；"
                f"请检查 EMBEDDING_BASE_URL、网络与代理设置。"
            ) from e
        if resp.status_code != 200:
            body = resp.text[:500]
            if resp.status_code in (401, 403):
                raise RuntimeError(
                    f"[EMBEDDING_BACKEND=http] 鉴权失败 HTTP {resp.status_code}：请检查 EMBEDDING_API_KEY。响应：{body}"
                )
            raise RuntimeError(f"[EMBEDDING_BACKEND=http] 服务返回 HTTP {resp.status_code}：{body}")
        try:
            data = resp.json()
            items = data["data"]
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"[EMBEDDING_BACKEND=http] 响应解析失败（期望 OpenAI embeddings 结构 data[].embedding）：{e!r}；"
                f"body={resp.text[:300]}"
            ) from e
        if not isinstance(items, list) or len(items) != len(texts):
            raise RuntimeError(
                f"[EMBEDDING_BACKEND=http] 返回条数 {len(items) if isinstance(items, list) else '非列表'} "
                f"与请求条数 {len(texts)} 不一致"
            )
        # OpenAI 约定按 index 排序；TEI 通常同序，这里统一兜底
        items = sorted(items, key=lambda x: x.get("index", 0))
        vectors: List[List[float]] = []
        dim: Optional[int] = None
        for it in items:
            emb = it.get("embedding")
            if not isinstance(emb, list) or not emb:
                raise RuntimeError(f"[EMBEDDING_BACKEND=http] 第 {it.get('index')} 条缺少合法 embedding 向量")
            if dim is None:
                dim = len(emb)
            elif len(emb) != dim:
                raise RuntimeError(
                    f"[EMBEDDING_BACKEND=http] 向量维度不一致：{dim} vs {len(emb)}（模型 {self.model} 可能不匹配）"
                )
            vectors.append([float(x) for x in emb])
        self._dim = dim
        return vectors

    def embed_query(self, text: str) -> List[float]:
        return self._post([text])[0]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        return self._post(list(texts))

    @property
    def model_name(self) -> str:
        return self.model

    @property
    def dimension(self) -> Optional[int]:
        return self._dim


def build_embeddings():
    """#24 嵌入后端工厂：local（默认）| http | onnx（预留）。

    - local：保持现有 BGE SentenceTransformer 路径与模型/缓存目录，结果不变；
    - http：HttpEmbeddings（OpenAI 兼容 /v1/embeddings，兼容 TEI）；
    - onnx：未安装 onnxruntime 时抛出明确 RuntimeError（含 pip 安装提示），不静默伪装 local。
    """
    backend = EMBEDDING_BACKEND
    if backend == "local":
        return _build_local_embeddings()
    if backend == "http":
        return HttpEmbeddings(EMBEDDING_BASE_URL, EMBEDDING_API_KEY, EMBEDDING_MODEL)
    if backend == "onnx":
        try:
            import onnxruntime  # noqa: F401  仅探测依赖是否存在
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "[EMBEDDING_BACKEND=onnx] 未安装 onnxruntime，无法使用 ONNX 嵌入后端。"
                "请在目标环境安装：pip install 'onnxruntime>=1.18,<2'（见 requirements.optional.txt 组 5），"
                "或改用 EMBEDDING_BACKEND=local/http。禁止在未安装时静默伪装为 local。"
            ) from e
        # 预留分支：onnxruntime 可用时的模型加载/推理逻辑待后续版本内置（当前未附带 ONNX 模型文件）。
        raise RuntimeError(
            "[EMBEDDING_BACKEND=onnx] onnxruntime 已安装，但本版本尚未内置 ONNX 嵌入模型加载逻辑，"
            "请改用 EMBEDDING_BACKEND=local 或 http。"
        )
    raise RuntimeError(f"[EMBEDDING_BACKEND] 未知值 {backend!r}，可选 local|http|onnx")


embedding = build_embeddings()

# 使用相对路径，保证在 Docker 或不同电脑上都能跑
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) # 获取 geo-agent 根目录
# 可选覆盖：仅评测/增量验证时设置 YANJI_CHROMA_DB；不设置时仍使用生产库 chroma_db_final。
PERSIST_DIR = os.getenv("YANJI_CHROMA_DB", os.path.join(BASE_DIR, "chroma_db_final"))

# 加载向量库
if os.path.exists(PERSIST_DIR) and os.listdir(PERSIST_DIR):
    print("🚀 发现本地向量库，直接加载！")
    vector_db = Chroma(
        persist_directory=PERSIST_DIR,
        embedding_function=embedding
    )
else:
    print("🔨 未发现本地向量库，开始构建...")
    all_documents = []

    # 2.1 加载 TXT 攻略
    txt_path = os.path.join(BASE_DIR, "data", "data", "yanji_travel.txt")
    if os.path.exists(txt_path):
        with open(txt_path, "r", encoding="utf-8") as f:
            doc_text = f.read()
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=500,
            chunk_overlap=80,
            separators=["\n\n", "\n", "。", "！", "？", "，", " ", ""]
        )
        txt_chunks = text_splitter.create_documents([doc_text])
        all_documents.extend(txt_chunks)
        print(f"✅ 成功加载 TXT 攻略，切分为 {len(txt_chunks)} 个块。")

    # 2.2 加载 CSV POI 数据
    csv_path = os.path.join(BASE_DIR, "data", "data", "poi_with_geo.csv")
    if os.path.exists(csv_path):
        df = pd.read_csv(csv_path)
        csv_docs = []
        for index, row in df.iterrows():
            if pd.isna(row["name"]): continue
            name = str(row["name"]).strip()
            if not name: continue

            address = str(row["address"]).strip() if not pd.isna(row["address"]) else ""
            poi_type = str(row["type"]).strip() if not pd.isna(row["type"]) else ""
            rating = str(row["rating"]).strip() if not pd.isna(row["rating"]) else ""
            cost = str(row["cost"]).strip() if not pd.isna(row["cost"]) else ""

            parts = [f"地点：{name}"]
            if poi_type: parts.append(f"类型：{poi_type}")
            if address: parts.append(f"地址：{address}")
            if rating: parts.append(f"评分：{rating}")
            if cost: parts.append(f"人均消费：{cost}元")

            content = "，".join(parts)
            doc = Document(page_content=content, metadata={"source": "高德POI", "name": name})
            csv_docs.append(doc)

        all_documents.extend(csv_docs)
        print(f"✅ 成功加载 CSV 数据，共 {len(csv_docs)} 条记录。")

    # 存入向量库
    vector_db = Chroma.from_documents(
        documents=all_documents,
        embedding=embedding,
        persist_directory=PERSIST_DIR
    )
    print("✅ 向量库构建完成！")

# ===== #24 嵌入维度校验（仅 EMBEDDING_BACKEND=http 时探测；local/onnx 跳过）=====
def _check_embedding_dimension() -> None:
    """HTTP 后端输出维度与现有 chroma 集合维度比对；不一致只告警/报错提示，禁止自动删库重建。"""
    if EMBEDDING_BACKEND != "http":
        return
    try:
        peek = vector_db._collection.peek(1)
        existing_dim = None
        # 注意：chroma 不同绑定可能返回 list 或 numpy.ndarray，禁止对其直接做布尔真值判断
        embeds = peek.get("embeddings") if isinstance(peek, dict) else None
        if embeds is not None and len(embeds) > 0:
            existing_dim = len(embeds[0])
        probe = embedding.embed_query("维度探测")
        probe_dim = len(probe)
        if existing_dim is not None and probe_dim != existing_dim:
            print(
                f"❌ [#24] EMBEDDING_BACKEND=http 输出维度 {probe_dim} 与现有 chroma 集合维度 "
                f"{existing_dim} 不一致！切换嵌入后端需先备份 chroma_db_final 并重建/重新嵌入向量库，"
                f"禁止自动删库；维度不一致时检索结果不可用。"
            )
        else:
            print(f"✅ [#24] HTTP 嵌入维度校验通过：后端 {probe_dim} 维，集合维度 {existing_dim}")
    except Exception as e:  # noqa: BLE001 - 探测失败不阻断 import，首次检索会再次暴露
        print(f"⚠️ [#24] HTTP 嵌入维度探测失败（不阻断导入，首次检索时将再次报错）：{e!r}")


_check_embedding_dimension()

#检索：基础检索 + 多路查询 + RRF 融合
base_retriever = vector_db.as_retriever(search_kwargs={"k": 8})

# #24 MultiQuery 门控：默认 MULTIQUERY_ENABLED=false，rag_search 走 base_retriever 单查询路径，
# 零改写 LLM 调用；开启时才使用下面的 MultiQueryRetriever + EnsembleRetriever（原算法与注释保留）。
# MULTIQUERY_MAX_PER_QUERY 仅在非默认值（!=3）时通过自定义 prompt 限制子查询数量；
# 默认值 3 时沿用 LangChain 默认 prompt，与 #8/#22 基线口径保持一致。
if MULTIQUERY_MAX_PER_QUERY and MULTIQUERY_MAX_PER_QUERY != 3:
    _mq_prompt = ChatPromptTemplate.from_template(
        "你是检索查询改写助手。针对用户问题生成最多 {max_n} 个不同角度的中文检索子查询，"
        "每行一个子查询，不要编号、不要解释、不要输出额外内容。\n用户问题：{question}\n子查询："
    ).partial(max_n=str(MULTIQUERY_MAX_PER_QUERY))
    multi_query_retriever = MultiQueryRetriever.from_llm(
        retriever=base_retriever,
        llm=llm,
        prompt=_mq_prompt,
    )
else:
    multi_query_retriever = MultiQueryRetriever.from_llm(
        retriever=base_retriever,
        llm=llm
    )

rrf_retriever = EnsembleRetriever(
    retrievers=[base_retriever, multi_query_retriever],
    weights=[0.5, 0.5]
)
# 保留旧模块级名字：eval/eval_retrieval_compare.py、eval/eval_generalization.py 等评测脚本
# 直接 import final_retriever 复现 MQ+RRF 基线，不受运行时开关影响。
final_retriever = rrf_retriever

# ===== #24 MultiQuery 请求级覆盖（优先级：显式参数 > 请求 ContextVar > 环境变量）=====
_mq_override: ContextVar[Optional[bool]] = ContextVar("yanji_mq_override", default=None)


def set_mq_override(flag: Optional[bool]):
    """由 fastapi_server.run_graph_sync 在图执行前设置请求级 MQ 开关；返回 token 供 reset。"""
    return _mq_override.set(flag)


def reset_mq_override(token) -> None:
    _mq_override.reset(token)


def resolve_mq_enabled(explicit: Optional[bool] = None) -> bool:
    """最终 MQ 开关：显式参数（rag_search 入参）> 请求 ContextVar（/chat 字段）> 环境变量。"""
    if explicit is not None:
        return bool(explicit)
    cv = _mq_override.get()
    if cv is not None:
        return bool(cv)
    return MULTIQUERY_ENABLED


# 最近一次检索元数据（供冒烟/观测读取；不改变 rag_search 返回字符串的旧契约）
_last_retrieval_meta: Dict[str, Any] = {}

# 引用条数上限（前端"依据"列表最多展示几条）
CITATIONS_MAX = int(os.getenv("CITATIONS_MAX", "5"))


def get_last_retrieval_meta() -> Dict[str, Any]:
    return dict(_last_retrieval_meta)


def get_last_citations() -> list:
    """最近一次检索的引用列表（结构化，供 API/前端展示）。"""
    return list(_last_retrieval_meta.get("citations") or [])


def _doc_key(doc) -> str:
    """用正文前 200 字符做引用与相似度映射的键（同一批 docs 内足够区分）。"""
    return (getattr(doc, "page_content", "") or "")[:200]


def build_citations(docs, query: Optional[str] = None, max_n: Optional[int] = None) -> list:
    """把检索到的 Document 转成结构化引用（来源 / 文件 / 名称 / 片段 / 相似度）。

    - 相似度口径如实标注：Chroma 默认返回 L2 距离（bge 向量已归一化），
      这里同时给出 distance 与余弦相似度 cosine_sim = 1 - distance/2（截断到 0~1）；
      取不到分数时字段为 None，绝不编造。
    - 任何异常都不影响主链路：引用只是展示层附加信息。
    """
    max_n = CITATIONS_MAX if max_n is None else max_n
    items = []
    scores: Dict[str, float] = {}
    if query:
        try:
            pairs = vector_db.similarity_search_with_score(query, k=max(len(docs), 8))
            for d, dist in pairs:
                scores[_doc_key(d)] = float(dist)
        except Exception as e:  # noqa: BLE001 - 相似度仅用于展示，失败不阻断
            print(f"⚠️ [引用] 相似度补算失败（不影响回答）：{e!r}")
    for i, d in enumerate(list(docs)[:max_n]):
        meta = getattr(d, "metadata", {}) or {}
        content = re.sub(r"\s+", " ", getattr(d, "page_content", "") or "").strip()
        dist = scores.get(_doc_key(d))
        file_name = meta.get("file") or ""
        # 来源标签兜底：官方文本块只带 file 字段，按文件名给出可读标签（不改变事实内容）
        source = meta.get("source") or ("官方资料" if "official" in file_name else "知识库")
        item = {
            "rank": i + 1,
            "source": source,
            "file": file_name,
            "name": meta.get("name") or "",
            "snippet": content[:100] + ("…" if len(content) > 100 else ""),
            "distance": round(dist, 4) if dist is not None else None,
            "cosine_sim": round(max(0.0, min(1.0, 1 - dist / 2)), 3) if dist is not None else None,
        }
        items.append(item)
    return items


def get_active_retriever(need_multiquery: Optional[bool] = None):
    """按最终开关返回检索器：关闭=base_retriever（单查询），开启=rrf_retriever（MQ+RRF）。"""
    return rrf_retriever if resolve_mq_enabled(need_multiquery) else base_retriever


def retrieve_documents(query: str, need_multiquery: Optional[bool] = None):
    """检索并可选后置 reranker；返回 (docs, meta)。

    - need_multiquery：单次请求显式覆盖（True/False），None 时走 ContextVar/环境变量；
    - reranker 仅在 RERANKER_ENABLED=true 时接入，任何失败都降级为基础检索顺序并标记
      reranker_degraded=true，不向调用方抛异常。
    """
    global _last_retrieval_meta
    mq_on = resolve_mq_enabled(need_multiquery)
    active = get_active_retriever(need_multiquery)
    t0 = time.perf_counter()
    docs = active.invoke(query)
    meta: Dict[str, Any] = {
        "query": query,
        "multiquery_enabled": mq_on,
        "retriever": "mq_rrf" if mq_on else "basic",
        "n_docs": len(docs),
        "retrieve_latency_s": round(time.perf_counter() - t0, 4),
        "reranker": None,
    }
    try:
        from core import reranker as _reranker_mod
        if _reranker_mod.is_enabled():
            docs, rmeta = _reranker_mod.get_reranker().rerank_documents(query, docs)
            meta["reranker"] = rmeta
    except Exception as e:  # noqa: BLE001 - reranker 钩子自身异常也不得阻断检索
        meta["reranker"] = {"reranker_degraded": True, "reason": f"reranker_hook_error:{e!r}"}
    # #P1 引用：来源 / 片段 / 相似度；失败不阻断检索，回答链路照常
    try:
        meta["citations"] = build_citations(docs, query=query)
    except Exception as e:  # noqa: BLE001
        meta["citations"] = []
        meta["citations_error"] = repr(e)
    _last_retrieval_meta = meta
    return docs, meta


#对外暴露的检索函数（返回值仍为拼接后的上下文字符串，与旧版契约一致）
def rag_search(query: str, need_multiquery: Optional[bool] = None) -> str:
    print(f"🔍 正在混合检索：{query}")
    docs, _meta = retrieve_documents(query, need_multiquery=need_multiquery)
    context = "\n---\n".join([d.page_content for d in docs])
    return context

#完整的 RAG 问答 Chain
# ✅ 修正 Prompt：去掉不切实际的要求（如“调用高德工具”），纯 RAG 只管回答攻略和资料
rag_prompt = ChatPromptTemplate.from_template("""
你是一个资深的延吉本地向导。请根据下面提供的背景信息回答用户的问题。
如果背景信息中没有相关内容，请直接回答“抱歉，我没有找到相关信息”，不要胡编乱造。
回答时请尽量列出具体的价格、地址或建议。

【背景信息】
{context}

【用户问题】
{question}
""")

rag_chain = rag_prompt | llm | StrOutputParser()

def rag_chat(query: str) -> str:
    context = rag_search(query)
    print("🤖 DeepSeek 正在思考并生成回答...\n")
    answer = rag_chain.invoke({"context": context, "question": query})
    return answer

#测试
if __name__ == "__main__":
    q1 = "第一次去延吉，冬天应该穿什么衣服？"
    print(f"💡 最终回答：\n{rag_chat(q1)}\n")