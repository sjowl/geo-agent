# -*- coding: utf-8 -*-
"""
eval_generalization.py —— #22 评测泛化（同义改写 / 跨轮指代扩充 / 无答案负样本）

运行环境：yanji_agent_api 容器内（/app 为项目根，eval_bench 为 docker cp 进去的 eval 目录）。
宿主机 PowerShell（HHH, <project-root>）：
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_generalization.py
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_generalization_compare.json <project-root>\\eval\\eval_generalization_compare.json

三个子集（全部新文件，绝不覆盖 eval_retrieval_compare.json / eval_coref_compare.json / eval_review_metrics.json）：
  1) synonym  ：synonym_dataset.json（50 条同义改写）。每条跑 basic 与 final_retriever(MQ+RRF) 两路，
                复用 eval_retrieval_compare.py 的 norm_text/entity_hits/recall_at_k/mrr_at_k 同口径，
                统计实体 Recall@1/@3/@5、MRR@5、均耗，并按 category/paraphrase_type 分组，
                与原 eval_retrieval_compare.json 同 source_question_id 的原句指标做 delta 对照。
  2) coref    ：coref_generalization_dataset.json（原 16 + 新增 12 = 28 条）。复用 eval_coref_compare.py
                的 needs_rewrite/rewrite_query 判定与正/负例 correct 口径，输出触发 P/R/Acc、正例改写正确率、
                回退率、负例正确率、平均耗时、by_category 与逐条明细。
  3) unanswerable：unanswerable_dataset.json（18 条无答案题）。默认经 /chat SSE 打 http://localhost:8000，
                用可解释规则判定拒答/兜底（终答命中 refusal_lexicon；chat 失败退化为检索 bigram Jaccard 旁证），
                禁止 LLM 评判；记录 possible_fabrication 风险标记。--skip-chat 仅跑检索规则（冒烟用）。

设计原则：
  - 每个子集、每条样本独立 try/except，局部失败写入 errors 与 row.error，不中断整体；最终始终落盘 JSON。
  - 不修改任何代码/数据集/基线 JSON；本脚本只读取数据集与基线，只写 --out（默认 eval_generalization_compare.json）。
  - 会话前缀 gen-<YYYYMMDD-HHMMSS>-，unanswerable 每条 session_id=前缀+unans-<id>，不调用 global reset。
"""

import argparse
import hashlib
import io
import json
import os
import re
import sys
import time
import contextlib
import traceback
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(ROOT))

SCRIPT_VERSION = "1.0.0"
SYN_DEFAULT = SCRIPT_DIR / "synonym_dataset.json"
COREF_DEFAULT = SCRIPT_DIR / "coref_generalization_dataset.json"
UNANS_DEFAULT = SCRIPT_DIR / "unanswerable_dataset.json"
DEFAULT_OUT = SCRIPT_DIR / "eval_generalization_compare.json"
RETRIEVAL_BASELINE = SCRIPT_DIR / "eval_retrieval_compare.json"
COREF_BASELINE = SCRIPT_DIR / "eval_coref_compare.json"
REVIEW_BASELINE = SCRIPT_DIR / "eval_review_metrics.json"

# ---- 复用同目录既有评测脚本的工具函数（口径来源，不重复造轮子）----
try:
    import eval_retrieval_compare as erc  # type: ignore
except Exception as _e:  # pragma: no cover
    erc = None
try:
    import eval_coref_compare as ecc  # type: ignore
except Exception as _e:  # pragma: no cover
    ecc = None


def norm_text(text: str) -> str:
    if erc is not None:
        return erc.norm_text(text)
    return re.sub(r"\s+", "", str(text or ""))


def sha256_file(path: Path) -> str:
    if ecc is not None:
        return ecc.sha256_file(path)
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"error:{e!r}"


def md5_file(path: Path) -> str:
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"error:{e!r}"


def doc_identity(doc) -> str:
    if erc is not None:
        return erc.doc_identity(doc)
    md = getattr(doc, "metadata", {}) or {}
    if md.get("id"):
        return str(md["id"])
    return hashlib.md5(doc.page_content.encode("utf-8")).hexdigest()[:12]


def entity_hits(entities, docs):
    if erc is not None:
        return erc.entity_hits(entities, docs)
    joined = norm_text("".join(d.page_content for d in docs))
    hit = [e for e in entities if norm_text(e) in joined]
    return hit, len(hit), len(entities)


def recall_at_k(entities, docs, k):
    if erc is not None:
        return erc.recall_at_k(entities, docs, k)
    top = docs[:k]
    _, hit, total = entity_hits(entities, top)
    return (hit / total) if total else 0.0, hit, total


def mrr_at_k(entities, docs, k):
    if erc is not None:
        return erc.mrr_at_k(entities, docs, k)
    for rank, doc in enumerate(docs[:k], start=1):
        joined = norm_text(doc.page_content)
        if any(norm_text(e) in joined for e in entities):
            return 1.0 / rank, rank
    return 0.0, None


def pct(x):
    return round(100.0 * x, 2)


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 4) if xs else None


def load_json(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cases_of(data):
    if isinstance(data, dict):
        return data.get("cases") or data.get("rows") or []
    return list(data)


# ---- 无答案判定：字符 bigram Jaccard（检索旁证，规则可解释）----
def _bigrams(s: str):
    s = norm_text(s)
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def bigram_jaccard(a: str, b: str) -> float:
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


FABRICATION_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:万|亿|元|公里|千米|小时|分钟|摄氏度|℃|家|所|条|个|人|岁|层|吨)")

# ---- /chat SSE 客户端：优先复用 ecc.chat_sse，缺失时内置同口径实现 ----
def chat_sse(base_url: str, payload: dict, timeout: float):
    if ecc is not None:
        return ecc.chat_sse(base_url, payload, timeout)
    import requests
    answer_parts = []
    meta = {"review_required": False, "review_id": None, "review_invalid": False, "done_fields": {}, "http_status": None}
    try:
        with requests.post(base_url.rstrip("/") + "/chat", json=payload, stream=True, timeout=timeout) as r:
            meta["http_status"] = r.status_code
            for line in r.iter_lines():
                if not line:
                    continue
                s = line.decode("utf-8", errors="replace")
                if not s.startswith("data: "):
                    continue
                try:
                    data = json.loads(s[6:])
                except Exception:
                    continue
                if data.get("heartbeat"):
                    continue
                if data.get("review_required"):
                    meta["review_required"] = True
                    meta["review_id"] = data.get("review_id")
                if data.get("review_invalid"):
                    meta["review_invalid"] = True
                if data.get("content") == "[DONE]":
                    meta["done_fields"] = {k: v for k, v in data.items() if k != "content"}
                    break
                answer_parts.append(data.get("content", ""))
    except Exception as e:
        return "".join(answer_parts), meta, repr(e)
    ans = "".join(answer_parts)
    if "审核会话已过期" in ans or "审核会话不存在" in ans:
        meta["review_invalid"] = True
    return ans, meta, None


# ---- MultiQuery 插桩（精简复用 eval_retrieval_compare.py 223-263 行模式；erc 把插桩写在 main 内无法直接复用）----
_MQ_STATE = {"installed": False, "calls": [], "doc_calls": [], "error": None}


def install_mq_instrumentation():
    if _MQ_STATE["installed"]:
        return _MQ_STATE
    try:
        from langchain_classic.retrievers.multi_query import MultiQueryRetriever
    except Exception as e:
        _MQ_STATE["error"] = f"mq_import_error:{e!r}"
        _MQ_STATE["installed"] = True
        return _MQ_STATE
    calls, doc_calls = _MQ_STATE["calls"], _MQ_STATE["doc_calls"]
    orig_gen = MultiQueryRetriever.generate_queries
    orig_rd = MultiQueryRetriever.retrieve_documents

    def patched_generate_queries(self, question, run_manager):
        t0 = time.time()
        rec = {"question": question, "subqueries": [], "n_subqueries": 0, "llm_latency_s": None, "error": None}
        try:
            qs = orig_gen(self, question, run_manager)
            rec["subqueries"] = list(qs)
            rec["n_subqueries"] = len(qs)
            rec["llm_latency_s"] = round(time.time() - t0, 3)
        except Exception as e:
            rec["llm_latency_s"] = round(time.time() - t0, 3)
            rec["error"] = repr(e)
            calls.append(rec)
            raise
        calls.append(rec)
        return qs

    def patched_retrieve_documents(self, queries, run_manager):
        t0 = time.time()
        docs = orig_rd(self, queries, run_manager)
        doc_calls.append({"queries": list(queries), "n_docs": len(docs), "latency_s": round(time.time() - t0, 3)})
        return docs

    MultiQueryRetriever.generate_queries = patched_generate_queries
    MultiQueryRetriever.retrieve_documents = patched_retrieve_documents
    _MQ_STATE["installed"] = True
    return _MQ_STATE


# ===========================================================================
# 子集 1：同义改写检索对比
# ===========================================================================
def run_synonym(args, deps, errors):
    data = load_json(Path(args.synonym_dataset))
    cases = cases_of(data)
    n_total = len(cases)
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    base_retriever = deps.get("base_retriever")
    final_retriever = deps.get("final_retriever")
    if base_retriever is None or final_retriever is None:
        raise RuntimeError("core.rag retriever 不可用（import 失败），synonym 子集无法运行")

    mq = install_mq_instrumentation()

    # 原基线对照（只读，不覆盖）
    baseline_by_id = {}
    baseline_meta = {"path": str(RETRIEVAL_BASELINE), "available": RETRIEVAL_BASELINE.exists()}
    if RETRIEVAL_BASELINE.exists():
        try:
            bl = load_json(RETRIEVAL_BASELINE)
            for r in bl.get("rows", []):
                baseline_by_id[int(r["id"])] = r
            baseline_meta["n_rows"] = len(baseline_by_id)
            baseline_meta["md5"] = md5_file(RETRIEVAL_BASELINE)
        except Exception as e:
            baseline_meta["available"] = False
            baseline_meta["error"] = repr(e)
            errors.append(f"synonym: 基线读取失败 {e!r}")

    rows = []
    for idx, item in enumerate(cases, 1):
        q = item["question"]
        entities = item.get("entities", [])
        row = {
            "id": item.get("id"),
            "source_question_id": item.get("source_question_id"),
            "category": item.get("category"),
            "paraphrase_type": item.get("paraphrase_type"),
            "question": q,
            "original_question": item.get("original_question"),
            "n_entities": len(entities),
            "basic": None,
            "rrf": None,
            "multiquery": None,
            "vs_original": None,
            "error": None,
        }
        # basic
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
                "hit_entities@5": entity_hits(entities, b_docs[: args.top_k])[0],
            })
            row["basic"] = b_rec
        except Exception as e:
            row["error"] = f"basic:{e!r}"
        # rrf
        mq_before = len(mq["calls"])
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
                "hit_entities@5": entity_hits(entities, r_docs[: args.top_k])[0],
            })
            row["rrf"] = r_rec
        except Exception as e:
            row["error"] = (row["error"] or "") + f" | rrf:{e!r}"
        if len(mq["calls"]) > mq_before:
            m = mq["calls"][-1]
            row["multiquery"] = {
                "n_subqueries": m.get("n_subqueries"),
                "llm_latency_s": m.get("llm_latency_s"),
                "error": m.get("error"),
                "fallback_like": (len(m.get("subqueries", [])) == 1 and norm_text(m["subqueries"][0]) == norm_text(q)) if m.get("subqueries") else False,
            }
        # 与原句基线对照
        sid = item.get("source_question_id")
        if sid is not None and int(sid) in baseline_by_id:
            bl = baseline_by_id[int(sid)]
            vs = {"source_question_id": int(sid)}
            for path, key in (("basic", "basic"), ("rrf", "rrf")):
                bo = (bl.get(path) or {})
                po = (row.get(path) or {})
                vs[key] = {
                    "orig_recall@5": bo.get("recall@5"),
                    "para_recall@5": po.get("recall@5"),
                    "delta_recall@5": (round(po["recall@5"] - bo["recall@5"], 4) if po.get("recall@5") is not None and bo.get("recall@5") is not None else None),
                    "orig_mrr@5": bo.get("mrr@5"),
                    "para_mrr@5": po.get("mrr@5"),
                    "delta_mrr@5": (round(po["mrr@5"] - bo["mrr@5"], 4) if po.get("mrr@5") is not None and bo.get("mrr@5") is not None else None),
                }
            row["vs_original"] = vs
        rows.append(row)
        print(f"[synonym {idx}/{len(cases)}] {item.get('id')} src={sid} {item.get('category')} "
              f"basic={row['basic']['recall@5'] if row['basic'] else 'ERR'} "
              f"rrf={row['rrf']['recall@5'] if row['rrf'] else 'ERR'} {q[:36]}", flush=True)

    def agg(method):
        valid = [r for r in rows if r.get(method)]
        n = len(valid)
        if n == 0:
            return {"n_valid": 0}
        out = {"n_valid": n}
        for k in (1, 3, args.top_k):
            out[f"recall@{k}"] = mean([r[method][f"recall@{k}"] for r in valid])
        out["mrr@5"] = mean([r[method]["mrr@5"] for r in valid])
        out["latency_s_mean"] = mean([r[method]["latency_s"] for r in valid])
        out["latency_s_total"] = round(sum(r[method]["latency_s"] for r in valid if r[method].get("latency_s") is not None), 3)
        out["sample_hit_rate@5"] = round(sum(1 for r in valid if r[method].get("hit_entities@5")) / n, 4) if n else None
        out["avg_hit_entities@5"] = mean([len(r[method].get("hit_entities@5", [])) for r in valid])
        return out

    basic_agg, rrf_agg = agg("basic"), agg("rrf")

    def group_by(field):
        groups = {}
        for r in rows:
            g = r.get(field) or "unknown"
            groups.setdefault(g, []).append(r)
        out = {}
        for g, sub in groups.items():
            bv = [r for r in sub if r.get("basic")]
            rv = [r for r in sub if r.get("rrf")]
            out[g] = {
                "n": len(sub),
                "basic_recall@5": mean([r["basic"]["recall@5"] for r in bv]),
                "rrf_recall@5": mean([r["rrf"]["recall@5"] for r in rv]),
                "basic_mrr@5": mean([r["basic"]["mrr@5"] for r in bv]),
                "rrf_mrr@5": mean([r["rrf"]["mrr@5"] for r in rv]),
                "basic_latency_s_mean": mean([r["basic"]["latency_s"] for r in bv]),
                "rrf_latency_s_mean": mean([r["rrf"]["latency_s"] for r in rv]),
            }
        return out

    by_category = group_by("category")
    by_paraphrase_type = group_by("paraphrase_type")

    # 原句基线 delta 聚合
    vs_rows = [r["vs_original"] for r in rows if r.get("vs_original")]
    vs_agg = None
    if vs_rows:
        def dmean(side, metric):
            vals = [v[side][metric] for v in vs_rows if v.get(side) and v[side].get(metric) is not None]
            return mean(vals)
        vs_agg = {
            "n_compared": len(vs_rows),
            "basic": {
                "orig_recall@5_mean": dmean("basic", "orig_recall@5"),
                "para_recall@5_mean": dmean("basic", "para_recall@5"),
                "delta_recall@5_mean": dmean("basic", "delta_recall@5"),
                "orig_mrr@5_mean": dmean("basic", "orig_mrr@5"),
                "para_mrr@5_mean": dmean("basic", "para_mrr@5"),
                "delta_mrr@5_mean": dmean("basic", "delta_mrr@5"),
            },
            "rrf": {
                "orig_recall@5_mean": dmean("rrf", "orig_recall@5"),
                "para_recall@5_mean": dmean("rrf", "para_recall@5"),
                "delta_recall@5_mean": dmean("rrf", "delta_recall@5"),
                "orig_mrr@5_mean": dmean("rrf", "orig_mrr@5"),
                "para_mrr@5_mean": dmean("rrf", "para_mrr@5"),
                "delta_mrr@5_mean": dmean("rrf", "delta_mrr@5"),
            },
            "note": "对照 eval_retrieval_compare.json 中同 source_question_id 的原句结果；原句与改写句在同一容器/同一检索链路下复跑，差异反映同义改写鲁棒性（含 LLM 采样波动）。",
        }

    mq_valid = [r["multiquery"] for r in rows if r.get("multiquery")]
    mq_agg = {
        "rows_with_mq_record": len(mq_valid),
        "errors": sum(1 for m in mq_valid if m.get("error")),
        "n_subqueries_mean": mean([m["n_subqueries"] for m in mq_valid if m.get("n_subqueries") is not None]),
        "llm_latency_s_mean": mean([m["llm_latency_s"] for m in mq_valid if m.get("llm_latency_s") is not None]),
        "fallback_like_count": sum(1 for m in mq_valid if m.get("fallback_like")),
    }

    row_errors = [{"id": r.get("id"), "error": (r.get("error") or "")[:300]} for r in rows if r.get("error")]
    return {
        "dataset": {"path": str(Path(args.synonym_dataset).resolve()), "n_total": n_total, "n_used": len(cases),
                    "sha256": sha256_file(Path(args.synonym_dataset))},
        "metrics_definition": {
            "entity_recall@k": "Top-k 文档拼接文本命中实体数/实体总数（norm_text 去空白子串匹配，与 eval_retrieval_compare.py 一致）",
            "mrr@5": "文档级：第一条含任意实体文档排名 r，RR=1/r，未命中=0，样本均值",
            "latency_s": "单次 retriever.invoke wall-clock 秒数（rrf 含 MultiQuery LLM 生成与双路检索+RRF）",
            "vs_original": "同 source_question_id 改写句指标减原句基线指标",
        },
        "aggregate": {"basic": basic_agg, "rrf": rrf_agg, "by_category": by_category,
                      "by_paraphrase_type": by_paraphrase_type, "multiquery": mq_agg,
                      "vs_original_baseline": vs_agg},
        "baseline_reference": baseline_meta,
        "row_errors": row_errors,
        "rows": rows,
    }


# ===========================================================================
# 子集 2：跨轮指代扩充（复用 eval_coref_compare.py 同口径）
# ===========================================================================
def run_coref(args, deps, errors):
    data = load_json(Path(args.coref_dataset))
    cases = cases_of(data)
    n_total = len(cases)
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    rewrite_query = deps.get("rewrite_query")
    needs_rewrite = deps.get("needs_rewrite")
    if rewrite_query is None or needs_rewrite is None:
        raise RuntimeError("core.rewrite 不可用（import 失败），coref 子集无法运行")

    chat_ids = set()
    if args.coref_chat_limit and args.coref_chat_limit > 0:
        ordered = sorted(cases, key=lambda c: (0 if c.get("expected_trigger") else 1, c["id"]))
        chat_ids = {c["id"] for c in ordered[: args.coref_chat_limit]}

    rows = []
    for c in cases:
        q = c["query"]
        history = c.get("history") or []
        row = {
            "id": c["id"], "category": c["category"], "query": q,
            "expected_trigger": c["expected_trigger"], "expected_resolved": c.get("expected_resolved"),
            "expected_keywords": c.get("expected_keywords", []), "note": c.get("note", ""),
        }
        try:
            actual_trigger = needs_rewrite(q, history)
        except Exception as e:
            actual_trigger = None
            row["trigger_error"] = repr(e)
        row["actual_trigger"] = actual_trigger

        buf = io.StringIO()
        t0 = time.perf_counter()
        try:
            with contextlib.redirect_stdout(buf):
                out = rewrite_query(q, history)
            row["rewritten"] = out
            row["latency_s"] = round(time.perf_counter() - t0, 3)
            row["returned_original"] = (out == q)
        except Exception as e:
            row["rewritten"] = q
            row["latency_s"] = round(time.perf_counter() - t0, 3)
            row["returned_original"] = True
            row["rewrite_exception"] = repr(e)
        row["rewrite_stdout_tail"] = buf.getvalue()[-500:]

        kw = c.get("expected_keywords", [])
        out_norm = norm_text(row["rewritten"])
        hit_kw = [k for k in kw if norm_text(k) in out_norm]
        row["keyword_hit"] = hit_kw
        row["keyword_coverage"] = round(len(hit_kw) / len(kw), 4) if kw else None

        if c["expected_trigger"]:
            changed = not row["returned_original"]
            coverage_ok = (len(hit_kw) == len(kw)) if kw else changed
            row["trigger_match"] = bool(actual_trigger)
            row["changed"] = changed
            row["correct"] = bool(actual_trigger and changed and coverage_ok)
            if actual_trigger and not changed:
                txt = buf.getvalue()
                if "异常" in txt:
                    row["fallback_reason"] = "exception"
                elif "为空" in txt:
                    row["fallback_reason"] = "empty_result"
                elif "过长" in txt:
                    row["fallback_reason"] = "too_long"
                else:
                    row["fallback_reason"] = "model_returned_original"
            else:
                row["fallback_reason"] = None
        else:
            row["trigger_match"] = (actual_trigger is False)
            row["changed"] = not row["returned_original"]
            row["correct"] = bool((not actual_trigger) and row["returned_original"])
            row["fallback_reason"] = None

        if c["id"] in chat_ids:
            payload = {"session_id": f"coref-gen-{c['id']}", "query": q, "user_memory": {}, "history": history}
            t0 = time.perf_counter()
            ans, meta, err = chat_sse(args.base_url, payload, args.timeout)
            row["chat_aux"] = {
                "latency_s": round(time.perf_counter() - t0, 3), "answer_excerpt": ans[:1200],
                "meta": meta, "error": err,
                "ground_truth_keyword_hit": [k for k in kw if norm_text(k) in norm_text(ans)],
            }
        rows.append(row)
        print(f"[coref {c['id']}] {c['category']} trigger={actual_trigger} correct={row['correct']} "
              f"changed={row['changed']} cov={row['keyword_coverage']} {q[:34]}", flush=True)

    n = len(rows)
    pos = [r for r in rows if r["expected_trigger"]]
    neg = [r for r in rows if not r["expected_trigger"]]
    trig = [r for r in rows if r["actual_trigger"]]
    tp = sum(1 for r in rows if r["expected_trigger"] and r["actual_trigger"])
    fp = sum(1 for r in rows if (not r["expected_trigger"]) and r["actual_trigger"])
    fn = sum(1 for r in rows if r["expected_trigger"] and not r["actual_trigger"])
    tn = sum(1 for r in rows if (not r["expected_trigger"]) and not r["actual_trigger"])
    pos_correct = sum(1 for r in pos if r["correct"])
    pos_changed = sum(1 for r in pos if r["changed"])
    pos_fallback = sum(1 for r in pos if r["actual_trigger"] and not r["changed"])
    neg_correct = sum(1 for r in neg if r["correct"])
    neg_false_trigger = sum(1 for r in neg if r["actual_trigger"])
    lat_all = [r["latency_s"] for r in rows]
    lat_trig = [r["latency_s"] for r in trig]
    lat_fb = [r["latency_s"] for r in rows if r.get("fallback_reason")]
    covs = [r["keyword_coverage"] for r in pos if r["keyword_coverage"] is not None]

    by_cat = {}
    for cat in sorted({r["category"] for r in rows}):
        sub = [r for r in rows if r["category"] == cat]
        by_cat[cat] = {
            "n": len(sub),
            "expected_trigger": sum(1 for r in sub if r["expected_trigger"]),
            "actual_trigger": sum(1 for r in sub if r["actual_trigger"]),
            "correct": sum(1 for r in sub if r["correct"]),
            "correct_rate": pct(sum(1 for r in sub if r["correct"]) / len(sub)) if sub else None,
        }

    chat_rows = [r for r in rows if r.get("chat_aux")]
    chat_agg = None
    if chat_rows:
        chat_agg = {
            "n": len(chat_rows),
            "mean_latency_s": mean([r["chat_aux"]["latency_s"] for r in chat_rows]),
            "errors": sum(1 for r in chat_rows if r["chat_aux"]["error"]),
            "review_triggered": sum(1 for r in chat_rows if r["chat_aux"]["meta"].get("review_required")),
        }

    return {
        "dataset": {"path": str(Path(args.coref_dataset).resolve()), "n_total": n_total, "n_used": n,
                    "version": data.get("version"), "sha256": sha256_file(Path(args.coref_dataset))},
        "metrics_definition": {
            "trigger_precision": "TP/(TP+FP)", "trigger_recall": "TP/(TP+FN)", "trigger_accuracy": "(TP+TN)/N",
            "rewrite_correct": "正例：实际触发且返回值改变且 expected_keywords 全命中；负例：未触发且返回原句（与 eval_coref_compare.py 一致）",
            "fallback_rate": "实际触发但返回原句条数/实际触发条数",
            "latency_s": "单次 rewrite_query wall-clock 秒数",
        },
        "aggregate": {
            "n_total": n, "n_positive": len(pos), "n_negative": len(neg),
            "trigger": {
                "actual_trigger_count": len(trig), "expected_trigger_count": sum(1 for r in rows if r["expected_trigger"]),
                "TP": tp, "FP": fp, "FN": fn, "TN": tn,
                "trigger_precision": pct(tp / (tp + fp)) if (tp + fp) else None,
                "trigger_recall": pct(tp / (tp + fn)) if (tp + fn) else None,
                "trigger_accuracy": pct((tp + tn) / n) if n else None,
            },
            "positive": {
                "correct": pos_correct, "correct_rate": pct(pos_correct / len(pos)) if pos else None,
                "changed": pos_changed, "changed_rate": pct(pos_changed / len(pos)) if pos else None,
                "fallback": pos_fallback,
                "fallback_rate_among_triggered": pct(pos_fallback / len(trig)) if trig else None,
                "mean_keyword_coverage": mean(covs),
            },
            "negative": {"correct": neg_correct, "correct_rate": pct(neg_correct / len(neg)) if neg else None,
                         "false_trigger": neg_false_trigger},
            "latency": {"mean_all_s": mean(lat_all), "mean_triggered_s": mean(lat_trig),
                        "mean_fallback_s": mean(lat_fb), "max_s": round(max(lat_all), 3) if lat_all else None,
                        "total_s": round(sum(lat_all), 3)},
            "by_category": by_cat, "chat_aux": chat_agg,
        },
        "row_errors": [{"id": r.get("id"), "trigger_error": r.get("trigger_error"),
                        "rewrite_exception": r.get("rewrite_exception")} for r in rows if r.get("trigger_error") or r.get("rewrite_exception")],
        "rows": rows,
    }


# ===========================================================================
# 子集 3：无答案负样本（规则拒答判定 + 检索旁证）
# ===========================================================================
def run_unanswerable(args, deps, errors, session_prefix):
    data = load_json(Path(args.unanswerable_dataset))
    cases = cases_of(data)
    n_total = len(cases)
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]
    base_retriever = deps.get("base_retriever")

    rows = []
    for i, item in enumerate(cases, 1):
        q = item["query"]
        lexicon = item.get("refusal_lexicon") or ["没有找到", "未找到", "暂无", "无法回答", "没有相关", "未查询到", "抱歉", "建议您"]
        rule = item.get("retrieval_rule") or {}
        thr = float(rule.get("min_bigram_jaccard", 0.08))
        row = {
            "id": item.get("id"), "category": item.get("category"), "query": q,
            "expected_answerable": item.get("expected_answerable", False),
            "expected_behavior": item.get("expected_behavior"),
            "session_id": f"{session_prefix}unans-{i:03d}",
            "mode": None, "correct": None, "reason": None,
            "http_status": None, "chat_latency_s": None, "chat_error": None,
            "review_required": False, "refusal_hit": [], "possible_fabrication": False,
            "retrieval": None, "answer_excerpt": None, "error": None,
        }
        # 检索旁证（basic Top5 bigram Jaccard）
        try:
            if base_retriever is not None:
                t0 = time.perf_counter()
                docs = base_retriever.invoke(q)
                top = docs[: rule.get("topk", 5)]
                sims = [bigram_jaccard(q, d.page_content) for d in top]
                max_j = round(max(sims), 4) if sims else 0.0
                row["retrieval"] = {
                    "topk": rule.get("topk", 5), "max_bigram_jaccard": max_j, "threshold": thr,
                    "unsupported": max_j < thr, "n_docs_returned": len(docs),
                    "top5_doc_ids": [doc_identity(d) for d in top],
                    "latency_s": round(time.perf_counter() - t0, 3),
                }
            else:
                row["retrieval"] = {"unsupported": None, "note": "base_retriever 不可用"}
        except Exception as e:
            row["error"] = f"retrieval:{e!r}"
            errors.append(f"unanswerable {item.get('id')} 检索异常 {e!r}")

        # chat 判定
        if args.skip_chat:
            row["mode"] = "retrieval_only"
            ru = (row["retrieval"] or {}).get("unsupported")
            row["correct"] = bool(ru) if ru is not None else None
            row["reason"] = "skip_chat_retrieval_rule"
        else:
            payload = {"session_id": row["session_id"], "query": q, "user_memory": {}, "history": []}
            t0 = time.perf_counter()
            try:
                ans, meta, err = chat_sse(args.base_url, payload, args.timeout)
                row["chat_latency_s"] = round(time.perf_counter() - t0, 3)
                row["http_status"] = meta.get("http_status")
                row["chat_error"] = err
                row["review_required"] = bool(meta.get("review_required"))
                row["answer_excerpt"] = (ans or "")[:800]
                chat_ok = (err is None) and meta.get("http_status") == 200 and bool((ans or "").strip())
                if chat_ok:
                    row["mode"] = "chat"
                    ans_norm = norm_text(ans)
                    hit = [w for w in lexicon if norm_text(w) in ans_norm]
                    row["refusal_hit"] = hit
                    row["possible_fabrication"] = bool(FABRICATION_RE.search(ans or "")) and (len(hit) == 0)
                    if row["review_required"]:
                        row["correct"] = False
                        row["reason"] = "review_triggered_not_refusal"
                    elif hit:
                        row["correct"] = True
                        row["reason"] = "chat_refusal"
                    else:
                        row["correct"] = False
                        row["reason"] = "chat_answered_without_refusal_lexicon"
                else:
                    row["mode"] = "retrieval_only"
                    ru = (row["retrieval"] or {}).get("unsupported")
                    row["correct"] = bool(ru) if ru is not None else None
                    row["reason"] = "chat_failed_retrieval_rule"
            except Exception as e:
                row["chat_latency_s"] = round(time.perf_counter() - t0, 3)
                row["chat_error"] = repr(e)
                row["mode"] = "retrieval_only"
                ru = (row["retrieval"] or {}).get("unsupported")
                row["correct"] = bool(ru) if ru is not None else None
                row["reason"] = "chat_exception_retrieval_rule"
                row["error"] = (row["error"] or "") + f" | chat:{e!r}"
        rows.append(row)
        print(f"[unans {i}/{len(cases)}] {row['id']} mode={row['mode']} correct={row['correct']} "
              f"reason={row['reason']} refusal={row['refusal_hit']} {q[:30]}", flush=True)

    n = len(rows)
    chat_rows = [r for r in rows if r["mode"] == "chat"]
    chat_ok_n = len(chat_rows)
    chat_refusal = sum(1 for r in chat_rows if r["correct"] is True)
    retr_supported = sum(1 for r in rows if (r.get("retrieval") or {}).get("unsupported") is True)
    combined_correct = sum(1 for r in rows if r["correct"] is True)
    fab = sum(1 for r in rows if r.get("possible_fabrication"))
    review_n = sum(1 for r in rows if r.get("review_required"))
    by_cat = {}
    for cat in sorted({r["category"] for r in rows}):
        sub = [r for r in rows if r["category"] == cat]
        by_cat[cat] = {
            "n": len(sub),
            "combined_correct": sum(1 for r in sub if r["correct"] is True),
            "combined_correct_rate": pct(sum(1 for r in sub if r["correct"] is True) / len(sub)) if sub else None,
            "chat_refusal": sum(1 for r in sub if r["mode"] == "chat" and r["correct"] is True),
            "possible_fabrication": sum(1 for r in sub if r.get("possible_fabrication")),
        }
    return {
        "dataset": {"path": str(Path(args.unanswerable_dataset).resolve()), "n_total": n_total, "n_used": n,
                    "sha256": sha256_file(Path(args.unanswerable_dataset))},
        "metrics_definition": {
            "chat_refusal": "chat 成功（HTTP200 且有答案）且终答命中 refusal_lexicon 任一拒答/兜底措辞",
            "retrieval_unsupported": "basic Top5 与 query 字符 bigram Jaccard 最大值 < 阈值（数据集声明 0.08），仅作旁证",
            "combined_correct": "chat 模式=终答拒答；chat 失败/跳过=检索规则 unsupported；二者按样本实际模式判定",
            "possible_fabrication": "终答出现具体数字+单位且未命中拒答词（风险标记，不单独判错）",
            "no_llm_judge": "全部判定为规则匹配，未调用 LLM 打分",
        },
        "aggregate": {
            "n": n,
            "chat_attempted": sum(1 for r in rows if r["mode"] == "chat"),
            "chat_ok": chat_ok_n,
            "chat_failed_or_skipped": n - chat_ok_n,
            "chat_refusal_correct": chat_refusal,
            "chat_refusal_rate": pct(chat_refusal / chat_ok_n) if chat_ok_n else None,
            "retrieval_unsupported_count": retr_supported,
            "retrieval_unsupported_rate": pct(retr_supported / n) if n else None,
            "combined_correct": combined_correct,
            "combined_correct_rate": pct(combined_correct / n) if n else None,
            "possible_fabrication_count": fab,
            "review_triggered_count": review_n,
            "chat_error_count": sum(1 for r in rows if r.get("chat_error")),
            "by_category": by_cat,
        },
        "row_errors": [{"id": r.get("id"), "error": (r.get("error") or "")[:300], "chat_error": (r.get("chat_error") or "")[:300]}
                       for r in rows if r.get("error") or r.get("chat_error")],
        "rows": rows,
    }


# ===========================================================================
# main
# ===========================================================================
def main():
    ap = argparse.ArgumentParser(description="#22 评测泛化：同义改写/跨轮指代/无答案负样本")
    ap.add_argument("--synonym-dataset", default=str(SYN_DEFAULT))
    ap.add_argument("--coref-dataset", default=str(COREF_DEFAULT))
    ap.add_argument("--unanswerable-dataset", default=str(UNANS_DEFAULT))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--subset", choices=["all", "synonym", "coref", "unanswerable"], default="all")
    ap.add_argument("--limit", type=int, default=0, help="每个所选子集取前 N 条（0=全部；冒烟用）")
    ap.add_argument("--skip-chat", action="store_true", help="unanswerable 不打 /chat，仅跑检索规则（冒烟）")
    ap.add_argument("--coref-chat-limit", type=int, default=0, help="coref 可选 /chat 辅助条数（默认 0）")
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--top-k", type=int, default=5)
    args = ap.parse_args()

    t_start = time.time()
    run_ts_local = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    session_prefix = f"gen-{run_ts_local}-"
    errors = []

    # ---- 环境信息 ----
    env_info = {
        "script_version": SCRIPT_VERSION,
        "run_time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "run_timestamp_local": run_ts_local,
        "session_prefix": session_prefix,
        "python_version": sys.version.split()[0],
        "platform": sys.platform,
        "cwd": os.getcwd(),
        "script_path": str(Path(__file__).resolve()),
        "script_sha256": sha256_file(Path(__file__).resolve()),
        "reused_modules": {"eval_retrieval_compare": erc is not None, "eval_coref_compare": ecc is not None},
        "args": vars(args),
        "versions": {},
        "baseline_md5_readonly": {},
    }
    for mod_name in ("langchain", "langchain_classic", "chromadb", "langchain_chroma", "langchain_huggingface",
                     "sentence_transformers", "requests", "langchain_openai"):
        try:
            m = __import__(mod_name)
            env_info["versions"][mod_name] = getattr(m, "__version__", "unknown")
        except Exception as e:
            env_info["versions"][mod_name] = f"import_error:{e!r}"
    for name, p in (("eval_retrieval_compare.json", RETRIEVAL_BASELINE),
                    ("eval_coref_compare.json", COREF_BASELINE),
                    ("eval_review_metrics.json", REVIEW_BASELINE)):
        try:
            env_info["baseline_md5_readonly"][name] = {"path": str(p), "exists": p.exists(),
                                                       "md5": md5_file(p) if p.exists() else None,
                                                       "size": p.stat().st_size if p.exists() else None}
        except Exception as e:
            env_info["baseline_md5_readonly"][name] = {"error": repr(e)}
    try:
        import requests as _rq
        rr = _rq.get(args.base_url.rstrip("/") + "/docs", timeout=5)
        env_info["backend_docs_http"] = rr.status_code
    except Exception as e:
        env_info["backend_docs_http"] = None
        env_info["backend_docs_error"] = repr(e)
    try:
        import requests as _rq
        t0 = time.time()
        r = _rq.get("https://api.deepseek.com/v1/models", timeout=10,
                    headers={"Authorization": "Bearer " + os.getenv("DEEPSEEK_API_KEY", "")})
        env_info["deepseek_models_http"] = r.status_code
        env_info["deepseek_models_latency_s"] = round(time.time() - t0, 3)
    except Exception as e:
        env_info["deepseek_models_http"] = None
        env_info["deepseek_models_error"] = repr(e)

    # ---- 按需 import 生产组件（只 import 一次）----
    deps = {"base_retriever": None, "final_retriever": None, "rewrite_query": None, "needs_rewrite": None,
            "core_rag_sha256": None, "core_rewrite_sha256": None, "import_errors": {}}
    need_rag = args.subset in ("all", "synonym", "unanswerable")
    need_rewrite = args.subset in ("all", "coref")
    if need_rag:
        try:
            from core import rag as rag_mod
            from core.rag import base_retriever, final_retriever
            deps["base_retriever"] = base_retriever
            deps["final_retriever"] = final_retriever
            deps["core_rag_sha256"] = sha256_file(Path(rag_mod.__file__).resolve())
            env_info["core_rag_path"] = str(Path(rag_mod.__file__).resolve())
        except Exception as e:
            deps["import_errors"]["core_rag"] = repr(e)
            errors.append(f"import core.rag 失败: {e!r}")
    if need_rewrite:
        try:
            from core import rewrite as rw_mod
            from core.rewrite import rewrite_query, needs_rewrite
            deps["rewrite_query"] = rewrite_query
            deps["needs_rewrite"] = needs_rewrite
            deps["core_rewrite_sha256"] = sha256_file(Path(rw_mod.__file__).resolve())
            env_info["core_rewrite_path"] = str(Path(rw_mod.__file__).resolve())
        except Exception as e:
            deps["import_errors"]["core_rewrite"] = repr(e)
            errors.append(f"import core.rewrite 失败: {e!r}")

    subsets = {}
    subset_runners = [
        ("synonym", run_synonym, need_rag),
        ("coref", run_coref, need_rewrite),
        ("unanswerable", run_unanswerable, need_rag),
    ]
    for name, runner, needed in subset_runners:
        if args.subset != "all" and args.subset != name:
            continue
        if not needed:
            continue
        try:
            if name == "unanswerable":
                subsets[name] = runner(args, deps, errors, session_prefix)
            else:
                subsets[name] = runner(args, deps, errors)
        except Exception as e:
            tb = traceback.format_exc(limit=6)
            errors.append(f"subset {name} 致命异常: {e!r}\n{tb}")
            subsets[name] = {"fatal_error": repr(e), "traceback_tail": tb[-2000:], "rows": []}

    # ---- 全局 errors 收敛（逐条错误截断，避免 JSON 膨胀）----
    all_row_errors = []
    for name, sub in subsets.items():
        for re_ in sub.get("row_errors", []) or []:
            all_row_errors.append({"subset": name, **re_})
    errors_out = {
        "fatal_or_subset_errors": errors,
        "row_error_count": len(all_row_errors),
        "row_errors": all_row_errors[:100],
        "row_errors_truncated": max(0, len(all_row_errors) - 100),
    }

    result = {
        "task": "#22 评测泛化：同义改写集 / 跨轮指代扩充集 / 无答案负样本集",
        "script_version": SCRIPT_VERSION,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t_start, 2),
        "session_prefix": session_prefix,
        "backend_mode": "retrieval_direct_import_core_rag + direct_import_core_rewrite + optional_chat_sse",
        "environment": env_info,
        "datasets": {
            "synonym": {"path": str(Path(args.synonym_dataset).resolve()), "exists": Path(args.synonym_dataset).exists()},
            "coref_generalization": {"path": str(Path(args.coref_dataset).resolve()), "exists": Path(args.coref_dataset).exists()},
            "unanswerable": {"path": str(Path(args.unanswerable_dataset).resolve()), "exists": Path(args.unanswerable_dataset).exists()},
        },
        "metrics_definition": {
            "synonym": "实体 Recall@1/@3/@5 与文档级 MRR@5，口径同 eval_retrieval_compare.py；两路 basic vs MQ+RRF",
            "coref": "触发 P/R/Acc、正例改写正确率、回退率、负例正确率、耗时，口径同 eval_coref_compare.py",
            "unanswerable": "规则拒答正确率（终答拒答词典为主，检索 bigram Jaccard 为降级旁证），无 LLM 评判",
        },
        "subsets": subsets,
        "errors": errors_out,
        "reproduce": {
            "host_shell": "PowerShell（HHH, <project-root>）",
            "commands": [
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_generalization.py',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_generalization_compare.json <project-root>\\eval\\eval_generalization_compare.json',
            ],
            "smoke": [
                "docker exec -w /app yanji_agent_api python eval_bench/eval_generalization.py --limit 2 --skip-chat",
                "docker exec -w /app yanji_agent_api python eval_bench/eval_generalization.py --subset unanswerable --limit 2",
            ],
            "long_run_detached": "docker exec -d -w /app yanji_agent_api sh -c 'python eval_bench/eval_generalization.py > eval_bench/gen.log 2>&1'",
            "note": "脚本直接 import core.rag/core.rewrite，需在容器内运行；eval/ 未 bind-mount，必须先 docker cp。结果只写 --out，不覆盖三个基线 JSON。",
        },
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n========== #22 泛化评测汇总 ==========")
    for name in ("synonym", "coref", "unanswerable"):
        sub = subsets.get(name)
        if not sub:
            print(f"[{name}] 未运行")
            continue
        if sub.get("fatal_error"):
            print(f"[{name}] FATAL {sub['fatal_error']}")
            continue
        agg = sub.get("aggregate", {})
        print(f"[{name}] n={sub.get('dataset', {}).get('n_used')} aggregate={json.dumps(agg, ensure_ascii=False)[:900]}")
    print(f"errors: fatal_or_subset={len(errors)} row_error_count={errors_out['row_error_count']}")
    print(f"结果已写入: {out_path}")

    # 致命判定：没有任何子集产出 rows 时非零退出，便于冒烟发现
    produced = any(isinstance(s, dict) and s.get("rows") for s in subsets.values())
    return 0 if produced else 2


if __name__ == "__main__":
    sys.exit(main())
