# -*- coding: utf-8 -*-
"""
eval_retrieval_compare.py —— #8 检索对比复跑：基础向量检索 vs MultiQuery+RRF

运行环境：yanji_agent_api 容器内（/app 为项目根，eval_bench 为 docker cp 进去的 eval 目录）。
运行方式（宿主机 PowerShell，<project-root> 下）：
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_retrieval_compare.py
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_retrieval_compare.json <project-root>\\eval\\eval_retrieval_compare.json

指标定义（与旧 eval_rag.py 保持同一实体匹配口径，便于对比 delta=0）：
  - 实体 Recall@k：Top-k 文档拼接文本中命中的 ground_truth.entities 数 / 实体总数（k=1,3,5）。
  - 样本命中率@5：Top5 至少命中 1 个实体的样本占比。
  - MRR@5（文档级）：第一条包含任意实体的文档排名 r（从 1 开始），RR=1/r；未命中 RR=0；对样本取均值。
  - 平均耗时：单次 retriever.invoke 的 wall-clock 秒数（basic / rrf 分别计时）。
  - MultiQuery 诊断：实际生成子查询数、LLM 生成耗时、异常/回退计数、子查询与原句相似度、
    base 与 multi 候选集重叠、RRF 后 Top5 与 base Top5 的集合/顺序一致性。

注意：本脚本直接 import core.rag 复用生产检索组件（base_retriever / multi_query_retriever /
final_retriever），不经过 HTTP /chat；core.rag 在 import 时加载 BGE 模型与 Chroma 库。
"""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import time
import random
import difflib
import contextlib
from pathlib import Path

# 容器内项目根 = 本脚本上级目录（/app）
SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(ROOT))

DATASET_PATH = SCRIPT_DIR / "eval_dataset.json"
OLD_REPORT_PATH = SCRIPT_DIR / "eval_report.json"
DEFAULT_OUT = SCRIPT_DIR / "eval_retrieval_compare.json"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def norm_text(text: str) -> str:
    """去掉所有空白，与旧 eval_rag.py 的 _norm 完全一致。"""
    return re.sub(r"\s+", "", str(text or ""))


def doc_identity(doc) -> str:
    """文档稳定标识：优先 chroma metadata.id，否则用内容 md5 前 12 位。"""
    md = getattr(doc, "metadata", {}) or {}
    if md.get("id"):
        return str(md["id"])
    return hashlib.md5(doc.page_content.encode("utf-8")).hexdigest()[:12]


def entity_hits(entities, docs):
    """返回 (命中实体列表, 命中数, 实体总数)。"""
    joined = norm_text("".join(d.page_content for d in docs))
    hit = [e for e in entities if norm_text(e) in joined]
    return hit, len(hit), len(entities)


def recall_at_k(entities, docs, k):
    top = docs[:k]
    _, hit, total = entity_hits(entities, top)
    return (hit / total) if total else 0.0, hit, total


def mrr_at_k(entities, docs, k):
    """文档级 MRR：第一条命中任意实体的文档排名。"""
    for rank, doc in enumerate(docs[:k], start=1):
        joined = norm_text(doc.page_content)
        if any(norm_text(e) in joined for e in entities):
            return 1.0 / rank, rank
    return 0.0, None


def pct(x):
    return round(100.0 * x, 2)


def sha256_file(path: Path) -> str:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"error:{e!r}"


def load_dataset(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="#8 检索对比复跑 basic vs MultiQuery+RRF")
    ap.add_argument("--dataset", default=str(DATASET_PATH), help="评测数据集 JSON 路径")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="结果 JSON 输出路径")
    ap.add_argument("--limit", type=int, default=0, help="只取数据集前 N 条（0=全部）")
    ap.add_argument("--sample", type=int, default=0, help="随机抽样 N 条（与 --seed 配合）")
    ap.add_argument("--seed", type=int, default=20261217, help="随机抽样种子")
    ap.add_argument("--top-k", type=int, default=5, help="实体 Recall/MRR 统计 Top-K")
    ap.add_argument("--base-url", default="", help="预留：HTTP 服务地址（检索直连模式不使用）")
    ap.add_argument("--timeout", type=float, default=240.0, help="预留：单次请求超时秒数")
    args = ap.parse_args()

    t_start = time.time()
    dataset = load_dataset(Path(args.dataset))
    n_total_dataset = len(dataset)

    # 抽样规则：默认全量；--limit 取前 N；--sample 用固定种子随机抽 N（可复现）
    sample_rule = "full"
    if args.sample and args.sample > 0:
        rng = random.Random(args.seed)
        dataset = rng.sample(dataset, min(args.sample, len(dataset)))
        sample_rule = f"random_sample_n={args.sample}_seed={args.seed}"
    elif args.limit and args.limit > 0:
        dataset = dataset[: args.limit]
        sample_rule = f"first_n={args.limit}"

    # ---- import core.rag（捕获启动日志与环境信息）----
    startup_log = io.StringIO()
    import_context = contextlib.redirect_stdout(startup_log)
    import_context.__enter__()
    import_err = None
    try:
        from core import rag as rag_mod
        from core.rag import base_retriever, multi_query_retriever, final_retriever, llm, embedding, vector_db, PERSIST_DIR
    except Exception as e:
        import_err = repr(e)
        import_context.__exit__(None, None, None)
        raise
    finally:
        try:
            import_context.__exit__(None, None, None)
        except Exception:
            pass

    # ---- 环境信息 ----
    env_info = {
        "run_time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "cwd": os.getcwd(),
        "script_path": str(Path(__file__).resolve()),
        "dataset_path": str(Path(args.dataset).resolve()),
        "dataset_sha256": sha256_file(Path(args.dataset)),
        "dataset_n_total": n_total_dataset,
        "dataset_n_used": len(dataset),
        "sample_rule": sample_rule,
        "top_k": args.top_k,
        "core_rag_path": str(Path(rag_mod.__file__).resolve()),
        "core_rag_sha256": sha256_file(Path(rag_mod.__file__).resolve()),
        "persist_dir": PERSIST_DIR,
        "chroma_api_impl_env": os.getenv("CHROMA_API_IMPL", ""),
        "embedding_model": getattr(embedding, "model_name", "unknown"),
        "llm_model": getattr(llm, "model_name", "unknown"),
        "llm_base_url": str(getattr(llm, "base_url", "")),
        "llm_temperature": getattr(llm, "temperature", None),
        "base_retriever_k": 8,
        "ensemble_weights": [0.5, 0.5],
        "versions": {},
        "startup_stdout_tail": startup_log.getvalue()[-2000:],
    }
    for mod_name in ("langchain", "langchain_classic", "chromadb", "langchain_chroma", "langchain_huggingface", "sentence_transformers", "requests"):
        try:
            mod = __import__(mod_name)
            env_info["versions"][mod_name] = getattr(mod, "__version__", "unknown")
        except Exception as e:
            env_info["versions"][mod_name] = f"import_error:{e!r}"
    try:
        env_info["chroma_collection_count"] = vector_db._collection.count()
    except Exception as e:
        env_info["chroma_collection_count"] = f"error:{e!r}"

    # 关键源码哈希（用于 delta=0 排查的可复现证据）
    try:
        import langchain_classic.retrievers.multi_query as mq_mod
        import langchain_classic.retrievers.ensemble as ens_mod
        env_info["multi_query_source_sha256"] = sha256_file(Path(mq_mod.__file__))
        env_info["ensemble_source_sha256"] = sha256_file(Path(ens_mod.__file__))
        env_info["multi_query_source_path"] = mq_mod.__file__
        env_info["ensemble_source_path"] = ens_mod.__file__
    except Exception as e:
        env_info["source_hash_error"] = repr(e)

    # DeepSeek 连通性探测（不打印密钥）
    try:
        import requests as _requests
        t0 = time.time()
        r = _requests.get(
            "https://api.deepseek.com/v1/models",
            timeout=10,
            headers={"Authorization": "Bearer " + os.getenv("DEEPSEEK_API_KEY", "")},
        )
        env_info["deepseek_models_http"] = r.status_code
        env_info["deepseek_models_latency_s"] = round(time.time() - t0, 3)
    except Exception as e:
        env_info["deepseek_models_http"] = None
        env_info["deepseek_models_error"] = repr(e)

    # 后端健康探测（容器内 localhost:8000）
    try:
        import requests as _requests
        r = _requests.get("http://localhost:8000/docs", timeout=5)
        env_info["backend_docs_http"] = r.status_code
    except Exception as e:
        env_info["backend_docs_http"] = None
        env_info["backend_docs_error"] = repr(e)

    # ---- MultiQuery 插桩：记录子查询 / LLM 耗时 / 异常 / multi 候选文档 ----
    # 注意：MultiQueryRetriever 是 pydantic 模型，实例不允许动态赋值字段，
    # 因此在类层面 monkeypatch 方法（self 绑定），对所有实例生效。
    from langchain_classic.retrievers.multi_query import MultiQueryRetriever
    mq_calls = []
    mq_doc_calls = []
    orig_gen_cls = MultiQueryRetriever.generate_queries
    orig_rd_cls = MultiQueryRetriever.retrieve_documents

    def patched_generate_queries(self, question, run_manager):
        t0 = time.time()
        rec = {"question": question, "subqueries": [], "n_subqueries": 0,
               "llm_latency_s": None, "error": None, "fallback_like": False}
        try:
            qs = orig_gen_cls(self, question, run_manager)
            rec["subqueries"] = list(qs)
            rec["n_subqueries"] = len(qs)
            rec["llm_latency_s"] = round(time.time() - t0, 3)
            # 回退特征：生成结果只有原句本身（默认 prompt 不会这样，仅作兜底识别）
            rec["fallback_like"] = (len(qs) == 1 and norm_text(qs[0]) == norm_text(question))
        except Exception as e:
            rec["llm_latency_s"] = round(time.time() - t0, 3)
            rec["error"] = repr(e)
            mq_calls.append(rec)
            raise
        mq_calls.append(rec)
        return qs

    def patched_retrieve_documents(self, queries, run_manager):
        t0 = time.time()
        docs = orig_rd_cls(self, queries, run_manager)
        mq_doc_calls.append({
            "queries": list(queries),
            "n_docs": len(docs),
            "latency_s": round(time.time() - t0, 3),
            "doc_ids": [doc_identity(d) for d in docs],
        })
        return docs

    MultiQueryRetriever.generate_queries = patched_generate_queries
    MultiQueryRetriever.retrieve_documents = patched_retrieve_documents

    # ---- 逐条评测 ----
    rows = []
    for idx, item in enumerate(dataset, 1):
        q = item["question"]
        entities = item.get("entities", [])
        row = {
            "id": item.get("id"),
            "category": item.get("category"),
            "question": q,
            "n_entities": len(entities),
            "basic": None,
            "rrf": None,
            "multiquery": None,
            "overlap": None,
            "error": None,
        }
        # 1) basic
        try:
            t0 = time.perf_counter()
            b_docs = base_retriever.invoke(q)
            b_lat = round(time.perf_counter() - t0, 3)
            b_rec = {}
            for k in (1, 3, args.top_k):
                rec, hit, total = recall_at_k(entities, b_docs, k)
                b_rec[f"recall@{k}"] = round(rec, 4)
                b_rec[f"hit_entities@{k}"] = hit
                b_rec[f"total_entities"] = total
            b_mrr, b_rank = mrr_at_k(entities, b_docs, args.top_k)
            b_rec.update({
                "latency_s": b_lat,
                "n_docs_returned": len(b_docs),
                "mrr@5": round(b_mrr, 4),
                "first_hit_rank": b_rank,
                "top5_doc_ids": [doc_identity(d) for d in b_docs[: args.top_k]],
                "all_doc_ids": [doc_identity(d) for d in b_docs],
                "top5_texts": [d.page_content for d in b_docs[: args.top_k]],
                "hit_entities@5": entity_hits(entities, b_docs[: args.top_k])[0],
            })
            row["basic"] = b_rec
        except Exception as e:
            row["error"] = f"basic:{e!r}"

        # 2) rrf（内部会触发 MultiQuery 插桩）
        mq_before = len(mq_calls)
        mqd_before = len(mq_doc_calls)
        try:
            t0 = time.perf_counter()
            r_docs = final_retriever.invoke(q)
            r_lat = round(time.perf_counter() - t0, 3)
            r_rec = {}
            for k in (1, 3, args.top_k):
                rec, hit, total = recall_at_k(entities, r_docs, k)
                r_rec[f"recall@{k}"] = round(rec, 4)
                r_rec[f"hit_entities@{k}"] = hit
                r_rec[f"total_entities"] = total
            r_mrr, r_rank = mrr_at_k(entities, r_docs, args.top_k)
            r_rec.update({
                "latency_s": r_lat,
                "n_docs_returned": len(r_docs),
                "mrr@5": round(r_mrr, 4),
                "first_hit_rank": r_rank,
                "top5_doc_ids": [doc_identity(d) for d in r_docs[: args.top_k]],
                "all_doc_ids": [doc_identity(d) for d in r_docs],
                "top5_texts": [d.page_content for d in r_docs[: args.top_k]],
                "hit_entities@5": entity_hits(entities, r_docs[: args.top_k])[0],
            })
            row["rrf"] = r_rec
        except Exception as e:
            row["error"] = (row["error"] or "") + f" | rrf:{e!r}"

        # 3) 取本次 MultiQuery 插桩记录
        if len(mq_calls) > mq_before:
            mq_rec = mq_calls[-1]
            row["multiquery"] = mq_rec
        if len(mq_doc_calls) > mqd_before:
            mqd = mq_doc_calls[-1]
            # 子查询与原句相似度（验证“子查询等价”假设）
            sims = [difflib.SequenceMatcher(None, norm_text(q), norm_text(s)).ratio() for s in mqd["queries"]]
            row["multiquery"] = row["multiquery"] or {"subqueries": mqd["queries"]}
            row["multiquery"]["n_multi_docs"] = mqd["n_docs"]
            row["multiquery"]["multi_retrieve_latency_s"] = mqd["latency_s"]
            row["multiquery"]["doc_ids"] = mqd.get("doc_ids", [])
            row["multiquery"]["subquery_similarity_max"] = round(max(sims), 4) if sims else None
            row["multiquery"]["subquery_similarity_mean"] = round(sum(sims) / len(sims), 4) if sims else None
            row["multiquery"]["subquery_exact_equal_original"] = sum(
                1 for s in mqd["queries"] if norm_text(s) == norm_text(q)
            )

        # 4) 重叠 / 顺序一致性
        if row["basic"] and row["rrf"]:
            b_ids = set(row["basic"]["top5_doc_ids"])
            r_ids = set(row["rrf"]["top5_doc_ids"])
            b_all = set(row["basic"].get("all_doc_ids") or [])
            mq_ids = set((row["multiquery"] or {}).get("doc_ids") or [])
            row["overlap"] = {
                "top5_set_identical": b_ids == r_ids,
                "top5_order_identical": row["basic"]["top5_doc_ids"] == row["rrf"]["top5_doc_ids"],
                "top5_intersection": len(b_ids & r_ids),
                "top5_basic_only": len(b_ids - r_ids),
                "top5_rrf_only": len(r_ids - b_ids),
                "base_candidate_n": len(b_all),
                "multi_candidate_n": len(mq_ids),
                "base_all_in_multi_candidates": len(b_all & mq_ids) if mq_ids else None,
                "base_all_overlap_ratio": round(len(b_all & mq_ids) / len(b_all), 4) if b_all and mq_ids else None,
            }
        rows.append(row)
        print(f"[{idx}/{len(dataset)}] id={item.get('id')} {item.get('category')} "
              f"basic={row['basic']['recall@5'] if row['basic'] else 'ERR'} "
              f"rrf={row['rrf']['recall@5'] if row['rrf'] else 'ERR'} "
              f"mq={row['multiquery']['n_subqueries'] if row['multiquery'] else '-'} "
              f"{q[:40]}", flush=True)

    # ---- 聚合 ----
    def agg(method):
        valid = [r for r in rows if r.get(method)]
        n = len(valid)
        if n == 0:
            return {"n_valid": 0}
        def mean(key):
            vals = [r[method][key] for r in valid if key in r[method] and r[method][key] is not None]
            return round(sum(vals) / len(vals), 4) if vals else None
        recall_keys = [f"recall@{k}" for k in (1, 3, args.top_k)]
        out = {"n_valid": n}
        for k in recall_keys:
            out[k] = mean(k)
        out["mrr@5"] = mean("mrr@5")
        out["latency_s_mean"] = mean("latency_s")
        out["latency_s_total"] = round(sum(r[method]["latency_s"] for r in valid if r[method].get("latency_s") is not None), 3)
        out["sample_hit_rate@5"] = round(sum(1 for r in valid if r[method].get("hit_entities@5")) / n, 4)
        out["avg_hit_entities@5"] = round(sum(len(r[method].get("hit_entities@5", [])) for r in valid) / n, 3)
        out["n_docs_returned_mean"] = mean("n_docs_returned")
        return out

    basic_agg = agg("basic")
    rrf_agg = agg("rrf")

    # 分类别聚合
    categories = sorted({r["category"] for r in rows if r.get("category")})
    by_category = {}
    for cat in categories:
        sub = [r for r in rows if r["category"] == cat]
        b_valid = [r for r in sub if r.get("basic")]
        r_valid = [r for r in sub if r.get("rrf")]
        by_category[cat] = {
            "n": len(sub),
            "basic_recall@5": round(sum(r["basic"]["recall@5"] for r in b_valid) / len(b_valid), 4) if b_valid else None,
            "rrf_recall@5": round(sum(r["rrf"]["recall@5"] for r in r_valid) / len(r_valid), 4) if r_valid else None,
            "basic_mrr@5": round(sum(r["basic"]["mrr@5"] for r in b_valid) / len(b_valid), 4) if b_valid else None,
            "rrf_mrr@5": round(sum(r["rrf"]["mrr@5"] for r in r_valid) / len(r_valid), 4) if r_valid else None,
        }

    # MultiQuery 聚合
    mq_valid = [r["multiquery"] for r in rows if r.get("multiquery")]
    mq_errors = [m for m in mq_valid if m.get("error")]
    mq_calls_total = len(mq_calls)
    mq_sub_counts = [m.get("n_subqueries", 0) for m in mq_valid if not m.get("error")]
    mq_llm_lat = [m["llm_latency_s"] for m in mq_valid if m.get("llm_latency_s") is not None]
    mq_sim_max = [m["subquery_similarity_max"] for m in mq_valid if m.get("subquery_similarity_max") is not None]
    mq_sim_mean = [m["subquery_similarity_mean"] for m in mq_valid if m.get("subquery_similarity_mean") is not None]
    mq_exact = sum(m.get("subquery_exact_equal_original", 0) for m in mq_valid)
    mq_agg = {
        "calls_total": mq_calls_total,
        "rows_with_mq_record": len(mq_valid),
        "errors": len(mq_errors),
        "error_samples": [{"question": m["question"][:80], "error": m["error"][:300]} for m in mq_errors[:5]],
        "fallback_like_count": sum(1 for m in mq_valid if m.get("fallback_like")),
        "n_subqueries_mean": round(sum(mq_sub_counts) / len(mq_sub_counts), 3) if mq_sub_counts else None,
        "n_subqueries_distribution": {str(k): mq_sub_counts.count(k) for k in sorted(set(mq_sub_counts))},
        "llm_latency_s_mean": round(sum(mq_llm_lat) / len(mq_llm_lat), 3) if mq_llm_lat else None,
        "llm_latency_s_total": round(sum(mq_llm_lat), 3) if mq_llm_lat else None,
        "subquery_similarity_max_mean": round(sum(mq_sim_max) / len(mq_sim_max), 4) if mq_sim_max else None,
        "subquery_similarity_mean_mean": round(sum(mq_sim_mean) / len(mq_sim_mean), 4) if mq_sim_mean else None,
        "subquery_exact_equal_original_total": mq_exact,
    }

    # 重叠 / 顺序一致性
    ov = [r["overlap"] for r in rows if r.get("overlap")]
    overlap_agg = {
        "rows_with_both_results": len(ov),
        "top5_set_identical_rows": sum(1 for o in ov if o["top5_set_identical"]),
        "top5_order_identical_rows": sum(1 for o in ov if o["top5_order_identical"]),
        "top5_intersection_mean": round(sum(o["top5_intersection"] for o in ov) / len(ov), 3) if ov else None,
        "top5_basic_only_mean": round(sum(o["top5_basic_only"] for o in ov) / len(ov), 3) if ov else None,
        "top5_rrf_only_mean": round(sum(o["top5_rrf_only"] for o in ov) / len(ov), 3) if ov else None,
        "base_candidate_n_mean": round(sum(o["base_candidate_n"] for o in ov) / len(ov), 3) if ov else None,
        "multi_candidate_n_mean": round(
            sum(o["multi_candidate_n"] for o in ov if o["multi_candidate_n"] is not None)
            / max(1, sum(1 for o in ov if o["multi_candidate_n"] is not None)), 3
        ) if ov else None,
        "base_all_in_multi_candidates_mean": round(
            sum(o["base_all_in_multi_candidates"] for o in ov if o["base_all_in_multi_candidates"] is not None)
            / max(1, sum(1 for o in ov if o["base_all_in_multi_candidates"] is not None)), 3
        ) if ov else None,
        "base_all_overlap_ratio_mean": round(
            sum(o["base_all_overlap_ratio"] for o in ov if o["base_all_overlap_ratio"] is not None)
            / max(1, sum(1 for o in ov if o["base_all_overlap_ratio"] is not None)), 4
        ) if ov else None,
    }

    # 天花板分析（实体总数 / 未命中）
    total_entities = sum(r["n_entities"] for r in rows)
    basic_miss = sum(r["n_entities"] - len(r["basic"]["hit_entities@5"]) for r in rows if r.get("basic"))
    rrf_miss = sum(r["n_entities"] - len(r["rrf"]["hit_entities@5"]) for r in rows if r.get("rrf"))
    ceiling = {
        "total_entities": total_entities,
        "basic_missed_entities@5": basic_miss,
        "rrf_missed_entities@5": rrf_miss,
        "basic_entity_recall@5_check": round(1 - basic_miss / total_entities, 4) if total_entities else None,
        "rrf_entity_recall@5_check": round(1 - rrf_miss / total_entities, 4) if total_entities else None,
    }

    # delta 与相对提升
    def delta_metric(key):
        b = basic_agg.get(key)
        r = rrf_agg.get(key)
        if b is None or r is None:
            return None, None
        d = round(r - b, 4)
        rel = round((r - b) / b * 100, 2) if b else None
        return d, rel

    deltas = {}
    for key in ("recall@1", "recall@3", "recall@5", "mrr@5", "latency_s_mean", "sample_hit_rate@5", "avg_hit_entities@5"):
        d, rel = delta_metric(key)
        deltas[key] = {"delta_rrf_minus_basic": d, "relative_improvement_pct": rel}

    # 旧基线对照（eval_report.json 存在时读取，不覆盖）
    old_baseline = None
    if OLD_REPORT_PATH.exists():
        try:
            old = json.load(open(OLD_REPORT_PATH, encoding="utf-8"))
            old_baseline = {
                "report_path": str(OLD_REPORT_PATH),
                "n_samples": old.get("n_samples"),
                "top_k": old.get("top_k"),
                "basic": old.get("basic"),
                "rrf": old.get("rrf"),
                "delta_entity_recall@5": old.get("delta_entity_recall@5"),
                "relative_improvement_pct": old.get("relative_improvement_pct"),
                "note": "旧基线由 eval/eval_rag.py 在宿主 .venv（SegmentAPI）于 2026-12-14 生成；本次在容器内（RustBindingsAPI）复跑，环境不同，数值仅供对照。",
            }
        except Exception as e:
            old_baseline = {"error": repr(e)}

    result = {
        "task": "#8 检索对比复跑 basic vs MultiQuery+RRF",
        "backend_mode": "retrieval_direct_import_core_rag",
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t_start, 2),
        "environment": env_info,
        "dataset": {
            "path": str(Path(args.dataset).resolve()),
            "n_total": n_total_dataset,
            "n_used": len(dataset),
            "sample_rule": sample_rule,
            "categories": {cat: by_category[cat]["n"] for cat in categories},
            "fields": ["id", "category", "question", "ground_truth", "entities"],
        },
        "metrics_definition": {
            "entity_recall@k": "Top-k 文档拼接文本命中实体数 / 实体总数（实体子串匹配，空白归一化）",
            "sample_hit_rate@5": "Top5 至少命中 1 个实体的样本占比",
            "mrr@5": "文档级：第一条含任意实体文档排名 r，RR=1/r，未命中=0，样本均值",
            "latency_s": "单次 retriever.invoke wall-clock 秒数（rrf 含 MultiQuery LLM 生成与双路检索+RRF 融合）",
            "multiquery_n_subqueries": "MultiQueryRetriever.generate_queries 实际返回的子查询条数（插桩记录）",
            "error_or_fallback": "generate_queries 抛异常计数；fallback_like=生成结果仅原句一条",
        },
        "aggregate": {
            "basic": basic_agg,
            "rrf": rrf_agg,
            "delta": deltas,
            "by_category": by_category,
            "multiquery": mq_agg,
            "overlap": overlap_agg,
            "ceiling": ceiling,
        },
        "old_baseline_reference": old_baseline,
        "delta_zero_diagnosis": {
            "question": "旧 eval_report.json 中 basic=rrf 实体 Recall@5=0.9639、delta=0 的原因排查",
            "evidence_fields": [
                "aggregate.multiquery：MultiQuery LLM 是否真实生成子查询、异常数、平均子查询数与耗时",
                "aggregate.overlap：RRF Top5 与 basic Top5 集合/顺序一致行数、候选集重叠",
                "aggregate.ceiling：实体总数与未命中数，判断是否接近天花板",
                "rows[].multiquery：每条实际子查询与相似度；rows[].overlap：每条 Top5 差异",
                "old_baseline_reference：旧报告数值与运行环境",
            ],
            "hypotheses_to_verify": [
                "H1 MultiQuery LLM 调用失败被上层吞掉/回退（本脚本插桩会记录 error，旧脚本无 try/except，若失败旧报告应中断，故旧 run 大概率未失败）",
                "H2 生成子查询与原句语义等价、检索候选集高度重叠（subquery_similarity 与 overlap 证据）",
                "H3 EnsembleRetriever 中 base 与 multi_query 共用同一 base_retriever(k=8)，RRF 仅重排，Top5 实体集合不变（top5_set_identical 证据）",
                "H4 指标接近天花板（sample_hit_rate=1.0、recall=0.9639），剩余错误样本过少，融合无提升空间（ceiling 证据）",
            ],
        },
        "rows": rows,
        "reproduce": {
            "host_shell": "PowerShell（HHH, <project-root>）",
            "commands": [
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_retrieval_compare.py',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_retrieval_compare.json <project-root>\\eval\\eval_retrieval_compare.json',
            ],
            "optional_args": "--limit 10 / --sample 20 --seed 20261217 / --top-k 5 / --out /app/eval_bench/xxx.json",
            "note": "脚本直接 import core.rag，需在容器内运行（依赖容器内 langchain_classic/chromadb/bge 模型与 /app/chroma_db_final）；eval/ 未 bind-mount，必须先 docker cp。",
        },
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n========== 检索对比汇总 ==========")
    print(f"样本数={len(dataset)}  耗时={result['elapsed_s']}s")
    print(f"basic: {basic_agg}")
    print(f"rrf  : {rrf_agg}")
    print(f"delta: {deltas.get('recall@5')}  MRR delta={deltas.get('mrr@5')}")
    print(f"multiquery: {json.dumps(mq_agg, ensure_ascii=False)[:600]}")
    print(f"overlap: {json.dumps(overlap_agg, ensure_ascii=False)[:600]}")
    print(f"ceiling: {ceiling}")
    print(f"结果已写入: {out_path}")


if __name__ == "__main__":
    main()
