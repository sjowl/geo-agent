# -*- coding: utf-8 -*-
"""
独立增量脚本：把 yanji_real_official.txt 追加到现有 Chroma 向量库。

设计原则：
1. 不删除、不重建 chroma_db_final，只执行 add_documents。
2. 按 Markdown 二级标题（##）切分主题块；文件头和【章节】说明也保留为独立块。
3. 使用内容 SHA256 生成确定性 doc_id，并在写入前查询现有 collection，避免重复追加。
4. 每个 chunk 写入 source_file、source_title、section、chunk_index、content_hash、added_at 等 metadata。
5. 写入后重新打开 collection，统计总数、本次新增数、官方文件来源数，并做 3 条检索冒烟测试。

运行方式（在 <project-root> 下）：
.venv\Scripts\python.exe eval\append_official_txt_to_chroma.py

可选环境变量：
YANJI_OFFICIAL_TXT   自定义 txt 路径
YANJI_CHROMA_DB      自定义 Chroma 持久化目录
YANJI_DRY_RUN=1      只切分和统计，不写入向量库
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 与 core/rag.py 保持一致：本机 Chroma 1.4.1 使用 Python SegmentAPI 后端。
os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")
# 本机已有 BGE 缓存；强制离线，避免 sentence-transformers 反复访问 Hugging Face 超时。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("SENTENCE_TRANSFORMERS_OFFLINE", "1")

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_TXT = BASE_DIR / "data" / "data" / "yanji_real_official.txt"
DEFAULT_DB = BASE_DIR / "chroma_db_final"

TXT_PATH = Path(os.getenv("YANJI_OFFICIAL_TXT", str(DEFAULT_TXT))).resolve()
DB_PATH = Path(os.getenv("YANJI_CHROMA_DB", str(DEFAULT_DB))).resolve()
DRY_RUN = os.getenv("YANJI_DRY_RUN", "0").strip() == "1"

# 固定使用项目现有 embedding，避免和旧库向量空间不一致。
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
COLLECTION_NAME = "langchain"


def now_cn() -> str:
    """返回北京时间 ISO 字符串，仅用于 metadata 记录。"""
    tz = timezone(timedelta(hours=8))
    return datetime.now(tz).isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_into_chunks(raw_text: str, source_file: str) -> list[dict]:
    """按 ## 标题切分；没有 ## 的文件头/章节块单独保留。

    返回 dict：doc_id、page_content、metadata。
    """
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[tuple[str, str]] = []
    current_title = "文件说明"
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_title, current_lines
        content = "\n".join(current_lines).strip()
        if content:
            blocks.append((current_title, content))
        current_lines = []

    for line in lines:
        heading = re.match(r"^##\s+(.+?)\s*$", line.strip())
        if heading:
            flush()
            current_title = heading.group(1).strip()
            current_lines = [line.strip()]
        else:
            current_lines.append(line)
    flush()

    chunks: list[dict] = []
    for idx, (title, content) in enumerate(blocks, start=1):
        # 防止极短标题块丢失上下文：标题已在 content 首行，metadata 再单独保存。
        content_hash = sha256_text(content)
        doc_id = f"official_txt_{content_hash[:16]}"
        chunks.append(
            {
                "doc_id": doc_id,
                "page_content": content,
                "metadata": {
                    "source": "yanji_real_official.txt",
                    "source_file": source_file,
                    "source_title": title,
                    "section": title,
                    "chunk_index": idx,
                    "content_hash": content_hash,
                    "added_at": now_cn(),
                    "knowledge_type": "official_fact",
                },
            }
        )
    return chunks


def get_existing_hashes(collection) -> set[str]:
    """读取现有 collection 中本文件已写入的 content_hash。

    只按 metadata.source 过滤，避免全量拉取旧文档内容。
    """
    try:
        result = collection.get(
            where={"source": "yanji_real_official.txt"},
            include=["metadatas"],
        )
    except Exception as exc:  # 兼容不同 Chroma 版本 where 行为
        print(f"⚠️ 按 source 过滤失败，改为全量读取 metadata：{exc}")
        result = collection.get(include=["metadatas"])

    hashes: set[str] = set()
    metadatas = result.get("metadatas") or []
    for meta in metadatas:
        if not isinstance(meta, dict):
            continue
        if meta.get("source") == "yanji_real_official.txt" and meta.get("content_hash"):
            hashes.add(str(meta["content_hash"]))
    return hashes


def main() -> int:
    if not TXT_PATH.exists():
        raise FileNotFoundError(f"找不到知识文件：{TXT_PATH}")
    if not DB_PATH.exists():
        raise FileNotFoundError(f"找不到现有 Chroma 目录：{DB_PATH}")

    raw_text = TXT_PATH.read_text(encoding="utf-8")
    chunks = split_into_chunks(raw_text, str(TXT_PATH))
    print(f"📄 读取文件：{TXT_PATH}")
    print(f"📦 切分块数：{len(chunks)}")

    # 先只做切分和 dry-run，不加载 embedding/数据库。
    if DRY_RUN:
        for i, chunk in enumerate(chunks, 1):
            meta = chunk["metadata"]
            print(f"  [{i:02d}] {meta['source_title']} | chars={len(chunk['page_content'])} | id={chunk['doc_id']}")
        print("✅ DRY_RUN 完成，未写入向量库。")
        return 0

    # 延迟导入，避免 dry-run 也加载模型。
    from langchain_huggingface import HuggingFaceEmbeddings
    from langchain_chroma import Chroma

    print("🧠 加载本地 BGE embedding：", EMBEDDING_MODEL)
    embedding = HuggingFaceEmbeddings(
        model_name=EMBEDDING_MODEL,
        model_kwargs={"device": "cpu"},
        encode_kwargs={"normalize_embeddings": True},
    )

    print(f"🗄️ 打开现有向量库：{DB_PATH}")
    vector_db = Chroma(
        persist_directory=str(DB_PATH),
        embedding_function=embedding,
        collection_name=COLLECTION_NAME,
    )
    collection = vector_db._collection
    before_count = collection.count()
    existing_hashes = get_existing_hashes(collection)
    print(f"📊 写入前 collection 文档数：{before_count}")
    print(f"🔁 已存在官方文件哈希数：{len(existing_hashes)}")

    new_chunks = [c for c in chunks if c["metadata"]["content_hash"] not in existing_hashes]
    duplicate_chunks = [c for c in chunks if c["metadata"]["content_hash"] in existing_hashes]
    print(f"🆕 待新增块数：{len(new_chunks)}")
    print(f"♻️ 跳过重复块数：{len(duplicate_chunks)}")

    if new_chunks:
        # 分批写入，避免一次性请求过大；Chroma 本地持久化会自动落盘。
        batch_size = 16
        for start in range(0, len(new_chunks), batch_size):
            batch = new_chunks[start:start + batch_size]
            vector_db.add_texts(
                texts=[c["page_content"] for c in batch],
                metadatas=[c["metadata"] for c in batch],
                ids=[c["doc_id"] for c in batch],
            )
            print(f"✅ 已写入批次 {start // batch_size + 1}：{len(batch)} 块")
    else:
        print("✅ 没有需要新增的内容，跳过写入。")

    after_count = collection.count()
    after_hashes = get_existing_hashes(collection)
    official_count = len(after_hashes)
    print(f"📊 写入后 collection 文档数：{after_count}")
    print(f"📌 官方文件来源块数：{official_count}")
    print(f"➕ 本次实际新增文档数：{after_count - before_count}")

    # 写入后检索冒烟测试：验证新内容可被召回。
    smoke_queries = [
        "2025年延吉接待游客多少万人次？",
        "海兰明珠塔现在开放吗？",
        "图们口岸需要带身份证吗？",
        "延吉冬季滑雪温泉路线怎么安排？",
    ]
    print("\n🔍 检索冒烟测试：")
    for q in smoke_queries:
        docs = vector_db.similarity_search(q, k=3)
        print(f"\nQ: {q}")
        for rank, doc in enumerate(docs, 1):
            meta = doc.metadata or {}
            title = meta.get("source_title", "未知章节")
            source = meta.get("source", "未知来源")
            snippet = doc.page_content.replace("\n", " ")[:120]
            print(f"  {rank}. [{source}] {title} | {snippet}")

    print("\n✅ 增量追加完成。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"❌ 增量写入失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        raise
