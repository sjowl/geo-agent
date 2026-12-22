from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_huggingface import HuggingFaceEmbeddings
import os

os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

def get_rag_retriever():
    docs = [
        Document(page_content="延吉西站到延边大学打车约20分钟，花费约20元，市内起步价5元。"),
        Document(page_content="帽儿山国家森林公园免费，适合爬山看日落。"),
        Document(page_content="丰茂烤串人均80元，需要自己烤，是延吉特色。"),
    ]
    embeddings = HuggingFaceEmbeddings(
        model_name="BAAI/bge-small-zh-v1.5",
        model_kwargs={"device": "cpu"},
        encode_kwargs={"normalize_embeddings": True}
    )
    vectorstore = Chroma.from_documents(documents=docs, embedding=embeddings)
    return vectorstore.as_retriever(search_kwargs={"k": 3})

if __name__ == "__main__":
    retriever = get_rag_retriever()
    res = retriever.invoke("帽儿山收费吗")
    print("检索结果：", res)