import os

os.environ['HF_ENDPOINT'] = 'https://hf-mirror.com'

import pandas as pd
from langchain_core.documents import Document
from langchain_community.vectorstores import Chroma
from FlagEmbedding import BGEM3FlagModel
import numpy as np

model = BGEM3FlagModel("BAAI/bge-small-zh-v1.5")


class MyEmbedding:
    def embed_documents(self, texts):
        # normalize_embeddings 放到外面手动归一化
        res = model.encode(texts)
        vecs = res["dense_vecs"]
        # 向量归一化
        vecs = vecs / np.linalg.norm(vecs, axis=-1, keepdims=True)
        return vecs.tolist()

    def embed_query(self, text):
        res = model.encode(text)
        vec = res["dense_vecs"]
        vec = vec / np.linalg.norm(vec, keepdims=True)
        return vec.tolist()


embedding = MyEmbedding()

csv_path = "../data/poi_with_geo.csv"
df = pd.read_csv(csv_path)
csv_docs = []

for index, row in df.iterrows():
    if pd.isna(row["name"]):
        continue
    name = str(row["name"]).strip()
    if not name:
        continue

    address = str(row["address"]).strip() if not pd.isna(row["address"]) else ""
    poi_type = str(row["type"]).strip() if not pd.isna(row["type"]) else ""
    rating = str(row["rating"]).strip() if not pd.isna(row["rating"]) else ""
    cost = str(row["cost"]).strip() if not pd.isna(row["cost"]) else ""

    parts = [f"景点名称：{name}"]
    if address:
        parts.append(f"地址：{address}")
    if poi_type:
        parts.append(f"类型：{poi_type}")
    if rating:
        parts.append(f"评分：{rating}")
    if cost:
        parts.append(f"人均消费：{cost}元")

    content = "，".join(parts)
    doc = Document(page_content=content, metadata={"source": "高德POI", "name": name})
    csv_docs.append(doc)

print(f"csv有效文档数量：{len(csv_docs)}")
for d in csv_docs:
    print(d.page_content)

csv_db = Chroma.from_documents(
    documents=csv_docs,
    embedding=embedding,
    persist_directory="../chroma_db_csv"
)
print("✅ csv向量库构建完成！")