import os
from uu import encode

# 解决国内下载 HuggingFace 模型慢的问题（如果BGE模型已下载到本地，这行可以忽略）
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_chroma import Chroma
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_classic.retrievers import EnsembleRetriever
from langchain_classic.retrievers.multi_query import MultiQueryRetriever

# 导入 DeepSeek (基于 OpenAI 格式) 和 Prompt 模板
from langchain_openai import ChatOpenAI
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

# ================= 0. 接入 DeepSeek 大模型 =================
llm = ChatOpenAI(
    model="deepseek-chat",
    api_key=os.getenv("DEEPSEEK_API_KEY"),
    base_url="https://api.deepseek.com/v1",
    temperature=0.3
)

# ================= 1. 本地 BGE 向量化模型配置 =================
# 注意：如果你本地已经下载了模型，建议把 model_name 换成绝对路径，例如 "./models/bge-small-zh-v1.5"
embedding = HuggingFaceEmbeddings(
    model_name="BAAI/bge-small-zh-v1.5",
    model_kwargs={'device': 'cpu'},  # 如果有显卡(Nvidia)，建议换成 'cuda'
    encode_kwargs={'normalize_embeddings': True}
)

# ================= 2. 加载并切分文档 =================
# 假设你已经按照之前的建议建好了 data/yanji_travel.txt
with open("<project-root>/data/data/yanji_travel.txt", "r", encoding="utf-8") as f:
    doc_text = f.read()

text_splitter = RecursiveCharacterTextSplitter(
    chunk_size=500,
    chunk_overlap=80,
    separators=["\n\n", "\n", "。", "！", "？", "，", " ", ""]
)
chunks = text_splitter.create_documents([doc_text])

# ================= 3. 存入 Chroma 向量库 =================
vector_db = Chroma.from_documents(
    documents=chunks,
    embedding=embedding,
    persist_directory="./chroma_db"
)

# ================= 4. 检索：基础检索 + 多路查询 + RRF 融合 (无 Reranker) =================

# 1. 基础向量检索（召回 6 个）
base_retriever = vector_db.as_retriever(search_kwargs={"k": 6})

# 2. 多路查询检索：让 DeepSeek 帮你改写问题，找得更全
multi_query_retriever = MultiQueryRetriever.from_llm(
    retriever=base_retriever,
    llm=llm  # 完美接入 DeepSeek
)

# 3. RRF 融合（融合原始查询和改写查询的结果，不需要重排模型）
rrf_retriever = EnsembleRetriever(
    retrievers=[base_retriever, multi_query_retriever],
    weights=[0.5, 0.5]
)

# 4. 最终使用的检索器就是 rrf_retriever
final_retriever = rrf_retriever


# ================= 5. 对外暴露的检索函数 =================
def rag_search(query: str) -> str:
    print(f"🔍 正在检索：{query}")
    # 调用融合后的检索器
    docs = final_retriever.invoke(query)
    # 拼接上下文返回
    context = "\n---\n".join([d.page_content for d in docs])
    return context


# ================= 6. 完整的 RAG 问答 Chain =================
rag_prompt = ChatPromptTemplate.from_template("""
你是一个延吉旅游助手。请根据下面提供的背景信息回答用户的问题。
如果背景信息中没有相关内容，请直接回答“抱歉，我没有找到相关信息”，不要胡编乱造。

【背景信息】
{context}

【用户问题】
{question}
""")

# 将 Prompt、DeepSeek 模型、输出解析器组合成链条
rag_chain = rag_prompt | llm | StrOutputParser()


# 完整的 RAG 问答函数
def rag_chat(query: str) -> str:
    # 第一步：检索
    context = rag_search(query)
    # 第二步：生成（把检索到的上下文丢给 DeepSeek）
    print("🤖 DeepSeek 正在思考并生成回答...\n")
    answer = rag_chain.invoke({"context": context, "question": query})
    return answer


# ================= 测试运行 =================
if __name__ == "__main__":
    # 测试问题
    question = "从延吉西站去帽儿山打车大概多少钱？"

    print("=" * 40)
    print("=== 测试完整 RAG 问答 ===")
    print("=" * 40)

    final_answer = rag_chat(question)
    print(f"💡 最终回答：\n{final_answer}")