# -*- coding: utf-8 -*-
"""
从 TXT 攻略 + POI CSV 重建 1.4.1 格式的 Chroma 向量库到 chroma_db_final。
旧 1.5.9 库已备份为 chroma_db_final_rust_bak。
运行（在 geo-agent 根目录）：.venv\Scripts\python.exe eval\build_chroma.py
"""
import os
import sys

os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pandas as pd
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_chroma import Chroma
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_core.documents import Document

PERSIST_DIR = os.path.join(ROOT, "chroma_db_final")

embedding = HuggingFaceEmbeddings(
    model_name="BAAI/bge-small-zh-v1.5",
    model_kwargs={"device": "cpu"},
    encode_kwargs={"normalize_embeddings": True},
)

docs = []

# 1a. 原攻略：按段落切分
travel_path = os.path.join(ROOT, "data", "data", "yanji_travel.txt")
splitter = RecursiveCharacterTextSplitter(
    chunk_size=500,
    chunk_overlap=80,
    separators=["\n\n", "\n", "。", "！", "？", "，", " ", ""],
)
if os.path.exists(travel_path):
    with open(travel_path, "r", encoding="utf-8") as f:
        travel_text = f.read()
    chunks = splitter.create_documents([travel_text])
    for c in chunks:
        c.metadata = {"source": "攻略知识", "file": "yanji_travel.txt"}
    docs.extend(chunks)
    print(f"yanji_travel.txt 切分 {len(chunks)} 块")

# 1b. 结构化知识：一条事实一行，独立成文档，避免大段打包被 POI 挤出 Top5
knowledge_path = os.path.join(ROOT, "data", "data", "yanji_knowledge.txt")
if os.path.exists(knowledge_path):
    with open(knowledge_path, "r", encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip()]
    k_docs = []
    for ln in lines:
        if ln.startswith("【"):  # 跳过章节标题和说明行
            continue
        k_docs.append(Document(page_content=ln, metadata={"source": "攻略知识", "file": "yanji_knowledge.txt"}))
    docs.extend(k_docs)
    print(f"yanji_knowledge.txt 切分 {len(k_docs)} 条事实")

# 2. CSV POI 构造文档
csv_path = os.path.join(ROOT, "data", "data", "poi_with_geo.csv")
df = pd.read_csv(csv_path)
for _, row in df.iterrows():
    if pd.isna(row["name"]):
        continue
    name = str(row["name"]).strip()
    if not name:
        continue
    address = str(row["address"]).strip() if not pd.isna(row["address"]) else ""
    poi_type = str(row["type"]).strip() if not pd.isna(row["type"]) else ""
    rating = str(row["rating"]).strip() if not pd.isna(row["rating"]) else ""
    cost = str(row["cost"]).strip() if not pd.isna(row["cost"]) else ""

    parts = [f"地点：{name}"]
    if poi_type:
        parts.append(f"类型：{poi_type}")
    if address:
        parts.append(f"地址：{address}")
    if rating:
        parts.append(f"评分：{rating}")
    if cost:
        parts.append(f"人均消费：{cost}元")
    docs.append(Document(page_content="，".join(parts), metadata={"source": "高德POI", "name": name}))

print(f"CSV 共 {len(df)} 行，文档总数 {len(docs)}")

# 3. 写入新库
vs = Chroma.from_documents(
    documents=docs,
    embedding=embedding,
    persist_directory=PERSIST_DIR,
)
print("重建完成，条数：", vs._collection.count())
