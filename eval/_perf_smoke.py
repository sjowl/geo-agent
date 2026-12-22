# -*- coding: utf-8 -*-
"""
_perf_smoke.py —— #16（用户口径 #24 推理性能）自验脚本

运行环境：yanji-geo-agent:latest 临时容器（-v <project-root>:/app -v model_cache:/root/.cache，
--env-file <project-root>\\.env 提供 DEEPSEEK_API_KEY，HF_HUB_OFFLINE=1）。

覆盖：
  1. 编译 + 导入自检（core.rag / core.reranker / fastapi_server / core.agent）与默认值；
  2. 默认配置 65 条基础检索（复用 eval_dataset.json 与 eval_retrieval_compare.json 基线口径）；
  3. MQ 开/关 8 条小样本（关闭零改写 LLM 调用且与 basic 文档一致；开启记录子查询数/LLM 耗时/指标）；
  4. 四类降级/报错隔离用例（独立子进程，避免模块级后端污染）：
       http_bad / onnx_no_runtime / reranker_offline / reranker_http_bad / local_default_ok；
  5. 落盘 eval/perf_smoke.json 与 eval/perf_smoke.log。

注意：本脚本不发起 /chat 长请求；MQ 小样本仅调用检索器（DeepSeek 改写子查询），不调用回答 LLM。
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import py_compile
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # /app
EVAL = Path(__file__).resolve().parent                  # /app/eval
# 容器内脚本目录 /app/eval 会被加入 sys.path，但项目根 /app 不会；显式插入以 import core.*
sys.path.insert(0, str(ROOT))
DATASET_PATH = EVAL / "eval_dataset.json"
BASELINE_PATH = EVAL / "eval_retrieval_compare.json"
OUT_JSON = EVAL / "perf_smoke.json"
OUT_LOG = EVAL / "perf_smoke.log"

SAMPLE_IDS = [1, 5, 10, 15, 20, 30, 40, 50]
TOP_K = 5

# 仅记录非敏感环境变量；密钥只记录是否存在
ENV_WHITELIST = [
    "MULTIQUERY_ENABLED", "MULTIQUERY_MAX_PER_QUERY",
    "EMBEDDING_BACKEND", "EMBEDDING_BASE_URL", "EMBEDDING_MODEL",
    "RERANKER_ENABLED", "RERANKER_MODEL", "RERANKER_CACHE_DIR",
    "RERANKER_HTTP_URL", "RERANKER_HTTP_MODEL", "RERANKER_TIMEOUT",
    "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_ENDPOINT", "CHROMA_API_IMPL",
    "PYTHONPATH", "PERF_IMAGE", "PERF_CONTAINER", "PERF_ORT_VERSION", "PERF_ORT_PIP_EXIT",
]


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
class _Tee:
    """同时写原始流（docker logs/stdout）与日志文件，保证 perf_smoke.log 为完整原始输出。"""

    def __init__(self, original, fileobj):
        self._orig = original
        self._f = fileobj

    def write(self, s):
        try:
            self._orig.write(s)
        except Exception:
            pass
        try:
            self._f.write(s)
            self._f.flush()
        except Exception:
            pass
        return len(s)

    def flush(self):
        for stream in (self._orig, self._f):
            try:
                stream.flush()
            except Exception:
                pass

    def __getattr__(self, name):
        return getattr(self._orig, name)


class Logger:
    def __init__(self, path: Path):
        self.path = path
        self.f = open(path, "w", encoding="utf-8")
        self._stdout = sys.stdout
        self._stderr = sys.stderr
        sys.stdout = _Tee(self._stdout, self.f)
        sys.stderr = _Tee(self._stderr, self.f)

    def log(self, *args):
        line = " ".join(str(a) for a in args)
        print(line, flush=True)

    def close(self):
        try:
            sys.stdout = self._stdout
            sys.stderr = self._stderr
        finally:
            try:
                self.f.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 指标工具（与 eval_retrieval_compare.py 同口径，复制最小实现，避免导入副作用）
# ---------------------------------------------------------------------------
import re  # noqa: E402


def norm_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def doc_identity(doc) -> str:
    md = getattr(doc, "metadata", {}) or {}
    if md.get("id"):
        return str(md["id"])
    return hashlib.md5(doc.page_content.encode("utf-8")).hexdigest()[:12]


def entity_hits(entities, docs):
    joined = norm_text("".join(d.page_content for d in docs))
    hit = [e for e in entities if norm_text(e) in joined]
    return hit, len(hit), len(entities)


def recall_at_k(entities, docs, k):
    top = docs[:k]
    _, hit, total = entity_hits(entities, top)
    return (hit / total) if total else 0.0, hit, total


def mrr_at_k(entities, docs, k):
    for rank, doc in enumerate(docs[:k], start=1):
        joined = norm_text(doc.page_content)
        if any(norm_text(e) in joined for e in entities):
            return 1.0 / rank, rank
    return 0.0, None


def metrics_for(entities, docs, k=TOP_K):
    rec = {}
    for kk in (1, 3, k):
        r, hit, total = recall_at_k(entities, docs, kk)
        rec[f"recall@{kk}"] = round(r, 4)
        rec[f"hit_entities@{kk}"] = hit
        rec[f"total_entities"] = total
    mrr, rank = mrr_at_k(entities, docs, k)
    rec["mrr@5"] = round(mrr, 4)
    rec["first_hit_rank"] = rank
    return rec


def load_json(path: Path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def redacted_env() -> dict:
    snap = {k: os.environ[k] for k in ENV_WHITELIST if k in os.environ}
    snap["DEEPSEEK_API_KEY_present"] = bool(os.environ.get("DEEPSEEK_API_KEY"))
    snap["EMBEDDING_API_KEY_present"] = bool(os.environ.get("EMBEDDING_API_KEY"))
    snap["AUTH_TOKEN_present"] = bool(os.environ.get("AUTH_TOKEN"))
    return snap


# ---------------------------------------------------------------------------
# 隔离用例（子进程入口）
# ---------------------------------------------------------------------------
def run_isolated_case(name: str) -> int:
    result = {"case": name, "pass": False}
    try:
        if name == "local_default_ok":
            import core.rag as rag
            import core.reranker as rr
            cls = type(rag.embedding).__name__
            dim = len(rag.embedding.embed_query("维度探测"))
            result.update({
                "embedding_class": cls,
                "embedding_dim": dim,
                "mq_default": rag.MULTIQUERY_ENABLED,
                "embedding_backend": rag.EMBEDDING_BACKEND,
                "reranker_enabled": rr.RERANKER_ENABLED,
                "chroma_collection_count": rag.vector_db._collection.count(),
                "has_final_retriever": hasattr(rag, "final_retriever"),
            })
            result["pass"] = (
                cls == "HuggingFaceEmbeddings" and dim == 512
                and rag.MULTIQUERY_ENABLED is False
                and rag.EMBEDDING_BACKEND == "local"
                and rr.RERANKER_ENABLED is False
            )
        elif name == "http_bad":
            import core.rag as rag
            try:
                rag.embedding.embed_query("perf probe")
                result["unexpected_success"] = True
            except Exception as e:  # noqa: BLE001
                result["exception_type"] = type(e).__name__
                result["message"] = str(e)[:700]
                result["pass"] = ("连接失败" in str(e)) or (
                    type(e).__name__ == "RuntimeError" and "EMBEDDING_BACKEND=http" in str(e)
                )
        elif name == "onnx_no_runtime":
            # 两种真实分支都算“明确报错、不静默伪装 local”：
            #  A. 镜像未装 onnxruntime -> RuntimeError 含 pip 安装提示；
            #  B. 镜像已装 onnxruntime（本镜像实测 1.23.2 内置）-> 预留分支 RuntimeError 明确说明未内置加载逻辑。
            try:
                import core.rag  # noqa: F401  模块级 build_embeddings 应抛错
                result["unexpected_import_success"] = True
                result["pass"] = False
            except Exception as e:  # noqa: BLE001
                result["exception_type"] = type(e).__name__
                result["message"] = str(e)[:700]
                msg = str(e)
                is_rt = isinstance(e, RuntimeError) and "onnx" in msg.lower()
                branch_a = "pip install" in msg
                branch_b = ("尚未内置" in msg) or ("预留" in msg) or ("未实现" in msg)
                result["branch"] = "missing_dep_hint" if branch_a else ("reserved_branch" if branch_b else "unknown")
                result["pass"] = is_rt and (branch_a or branch_b)
        elif name in ("reranker_offline", "reranker_http_bad"):
            from langchain_core.documents import Document
            import core.reranker as rr
            mgr = rr.get_reranker()
            docs = [Document(page_content="测试文档A：延吉民俗园"), Document(page_content="测试文档B：帽儿山")]
            out, meta = mgr.rerank_documents("延吉民俗园在哪里", docs)
            order_preserved = [d.page_content for d in out] == [d.page_content for d in docs]
            result.update({
                "backend": meta.get("backend"),
                "model": meta.get("model"),
                "reranker_degraded": meta.get("reranker_degraded"),
                "reason": meta.get("reason"),
                "n_in": meta.get("n_in"),
                "n_out": meta.get("n_out"),
                "order_preserved": order_preserved,
            })
            result["pass"] = (
                meta.get("reranker_degraded") is True
                and len(out) == 2 and order_preserved
            )
        else:
            result["error"] = f"unknown case {name}"
    except Exception as e:  # noqa: BLE001
        result["error"] = repr(e)
        result["traceback"] = traceback.format_exc()[-1500:]
    result["pass"] = bool(result.get("pass"))
    print("CASE_RESULT_JSON " + json.dumps(result, ensure_ascii=False))
    return 0 if result["pass"] else 2


def run_case_subprocess(name: str, extra_env: dict, timeout: int = 240) -> dict:
    env = os.environ.copy()
    env.update(extra_env)
    env.setdefault("HF_HUB_OFFLINE", "1")
    env.setdefault("TRANSFORMERS_OFFLINE", "1")
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--case", name],
        capture_output=True, text=True, env=env, timeout=timeout, cwd=str(ROOT),
    )
    parsed = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("CASE_RESULT_JSON "):
            try:
                parsed = json.loads(line[len("CASE_RESULT_JSON "):])
            except Exception:
                parsed = None
    if parsed is None:
        parsed = {
            "case": name, "pass": False,
            "subprocess_exit_code": proc.returncode,
            "stdout_tail": (proc.stdout or "")[-1200:],
            "stderr_tail": (proc.stderr or "")[-1200:],
        }
    parsed["subprocess_exit_code"] = proc.returncode
    # 保留子进程原始输出尾部，回灌主日志与 JSON，便于事后排查
    parsed["stdout_tail"] = (proc.stdout or "")[-3000:]
    parsed["stderr_tail"] = (proc.stderr or "")[-3000:]
    return parsed


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", default="", help="隔离用例名（子进程模式）")
    args = ap.parse_args()
    if args.case:
        return run_isolated_case(args.case)

    logger = Logger(OUT_LOG)
    t_start = time.time()
    result = {
        "task": "#16/#24 perf smoke (MultiQuery/Embedding/Reranker)",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime()),
        "container": os.environ.get("PERF_CONTAINER", "perf-smoke"),
        "image": os.environ.get("PERF_IMAGE", "yanji-geo-agent:latest"),
        "python_version": sys.version.split()[0],
        "cwd": os.getcwd(),
        "dataset_path": str(DATASET_PATH),
        "dataset_sha256": sha256_file(DATASET_PATH),
        "baseline_path": str(BASELINE_PATH),
        "baseline_sha256": sha256_file(BASELINE_PATH),
        "env_snapshot_redacted": redacted_env(),
        "commands": [],
        "compile_import": {},
        "baseline_65": {},
        "mq_on_off": {},
        "degradation_cases": {},
        "dependency_verification": {
            "onnxruntime": {
                "source": "host 侧独立 --rm 临时容器 pip install（tuna 镜像），容器销毁即净，运行镜像未变更",
                "version": os.environ.get("PERF_ORT_VERSION"),
                "pip_exit_code": int(os.environ["PERF_ORT_PIP_EXIT"]) if os.environ.get("PERF_ORT_PIP_EXIT") else None,
                "import_in_smoke_container": None,
            },
            "sentence_transformers": "主 requirements.txt 固定 2.7.0，镜像内置（reranker 本地后端复用，不重复 pin）",
            "requests": "主 requirements.txt 固定 2.34.2，镜像内置（HTTP embedding/rerank 复用，不引入 httpx）",
        },
        "errors": [],
        "overall_pass": False,
        "python_exit_code": 0,
        "notes": [],
    }

    # ---- 1. 编译 + 导入自检 ----
    logger.log("[1/5] py_compile + import 自检")
    compile_files = ["core/rag.py", "core/reranker.py", "fastapi_server.py", "core/agent.py"]
    compile_info = {"files": {}, "all_ok": False}
    try:
        for rel in compile_files:
            p = ROOT / rel
            py_compile.compile(str(p), doraise=True)
            compile_info["files"][rel] = {"ok": True, "size": p.stat().st_size}
        compile_info["all_ok"] = True
        result["commands"].append({"step": "py_compile", "command": "python -m py_compile " + " ".join(compile_files), "exit_code": 0})
    except Exception as e:  # noqa: BLE001
        compile_info["error"] = repr(e)
        result["errors"].append(f"compile:{e!r}")
        result["commands"].append({"step": "py_compile", "command": "python -m py_compile ...", "exit_code": 1})
    result["compile_import"] = compile_info

    import_ok = False
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            import core.rag as rag_mod
            import core.reranker as rr_mod
            import fastapi_server  # noqa: F401  导入即构建 app/图，不启动 uvicorn
        import_ok = True
        defaults = {
            "MULTIQUERY_ENABLED": rag_mod.MULTIQUERY_ENABLED,
            "MULTIQUERY_MAX_PER_QUERY": rag_mod.MULTIQUERY_MAX_PER_QUERY,
            "EMBEDDING_BACKEND": rag_mod.EMBEDDING_BACKEND,
            "RERANKER_ENABLED": rr_mod.RERANKER_ENABLED,
            "RERANKER_MODEL": rr_mod.RERANKER_MODEL,
            "embedding_class": type(rag_mod.embedding).__name__,
            "chroma_collection_count": rag_mod.vector_db._collection.count(),
            "base_retriever_k": 8,
            "has_base_retriever": hasattr(rag_mod, "base_retriever"),
            "has_multi_query_retriever": hasattr(rag_mod, "multi_query_retriever"),
            "has_final_retriever": hasattr(rag_mod, "final_retriever"),
            "has_retrieve_documents": hasattr(rag_mod, "retrieve_documents"),
            "has_rag_search_override": "need_multiquery" in rag_mod.rag_search.__code__.co_varnames,
            "import_stdout_tail": buf.getvalue()[-1500:],
        }
        compile_info["import_ok"] = True
        compile_info["defaults"] = defaults
    except Exception as e:  # noqa: BLE001
        compile_info["import_ok"] = False
        compile_info["import_error"] = repr(e)
        compile_info["import_traceback"] = traceback.format_exc()[-2000:]
        result["errors"].append(f"import:{e!r}")

    # 冒烟容器内 onnxruntime 探测（独立于 core.rag 导入，无论导入成败都记录真实结果）
    try:
        import onnxruntime as ort  # noqa: F401
        result["dependency_verification"]["onnxruntime"]["import_in_smoke_container"] = ort.__version__
    except Exception as e:  # noqa: BLE001
        result["dependency_verification"]["onnxruntime"]["import_in_smoke_container"] = f"missing:{type(e).__name__}:{e}"

    # ---- 2. 默认 65 条基础检索 ----
    logger.log("[2/5] 默认配置 65 条 basic 检索")
    baseline_section = {"executed": False}
    try:
        if not import_ok:
            raise RuntimeError(f"skip baseline: core.rag import failed: {compile_info.get('import_error')}")
        dataset = load_json(DATASET_PATH)
        baseline_ref = load_json(BASELINE_PATH)["aggregate"]["basic"]
        rows = []
        for item in dataset:
            q = item["question"]
            entities = item.get("entities", [])
            row = {"id": item.get("id"), "category": item.get("category"), "question": q, "error": None}
            try:
                t0 = time.perf_counter()
                docs = rag_mod.base_retriever.invoke(q)
                lat = round(time.perf_counter() - t0, 4)
                m = metrics_for(entities, docs)
                m["latency_s"] = lat
                m["n_docs_returned"] = len(docs)
                row["basic"] = m
            except Exception as e:  # noqa: BLE001
                row["error"] = repr(e)
                result["errors"].append(f"baseline id={item.get('id')}:{e!r}")
            rows.append(row)

        valid = [r for r in rows if r.get("basic")]
        n = len(valid)

        def mean(key):
            vals = [r["basic"][key] for r in valid if key in r["basic"] and r["basic"][key] is not None]
            return round(sum(vals) / len(vals), 4) if vals else None

        agg = {
            "n_valid": n,
            "recall@1": mean("recall@1"),
            "recall@3": mean("recall@3"),
            "recall@5": mean("recall@5"),
            "mrr@5": mean("mrr@5"),
            "latency_s_mean": mean("latency_s"),
            "latency_s_total": round(sum(r["basic"]["latency_s"] for r in valid), 3),
            "errors": sum(1 for r in rows if r.get("error")),
        }
        compare = {}
        for k in ("recall@1", "recall@3", "recall@5", "mrr@5", "latency_s_mean"):
            actual, ref = agg.get(k), baseline_ref.get(k)
            if actual is not None and ref is not None:
                compare[k] = {"actual": actual, "baseline": ref, "delta": round(actual - ref, 4)}
        baseline_pass = (
            n == 65 and agg["errors"] == 0
            and agg["recall@5"] is not None and abs(agg["recall@5"] - baseline_ref["recall@5"]) <= 0.02
            and agg["mrr@5"] is not None and abs(agg["mrr@5"] - baseline_ref["mrr@5"]) <= 0.02
        )
        baseline_section.update({
            "executed": True, "n_dataset": len(dataset), "aggregate": agg,
            "baseline_reference": baseline_ref, "comparison": compare,
            "pass": baseline_pass,
            "sample_rows": [
                {"id": r["id"],
                 "recall@5": (r.get("basic") or {}).get("recall@5"),
                 "mrr@5": (r.get("basic") or {}).get("mrr@5"),
                 "latency_s": (r.get("basic") or {}).get("latency_s"),
                 "error": r["error"]}
                for r in rows[:5]
            ],
        })
        result["commands"].append({"step": "baseline_65_basic", "command": "in-process base_retriever.invoke x65", "exit_code": 0 if baseline_pass else 1})
    except Exception as e:  # noqa: BLE001
        baseline_section["error"] = repr(e)
        baseline_section["traceback"] = traceback.format_exc()[-1500:]
        result["errors"].append(f"baseline:{e!r}")
    result["baseline_65"] = baseline_section

    # ---- 3. MQ 开/关小样本 ----
    logger.log("[3/5] MQ 开/关小样本（%d 条）" % len(SAMPLE_IDS))
    mq_section = {"executed": False, "sample_ids": SAMPLE_IDS, "samples": []}
    try:
        if not import_ok:
            raise RuntimeError(f"skip mq: core.rag import failed: {compile_info.get('import_error')}")
        mq_section["executed"] = True
        from langchain_classic.retrievers.multi_query import MultiQueryRetriever
        orig_generate = MultiQueryRetriever.generate_queries
        mq_records = []

        def patched_generate(self, question, run_manager):
            t0 = time.time()
            try:
                qs = orig_generate(self, question, run_manager)
                mq_records.append({"question": question, "n_subqueries": len(qs),
                                   "llm_latency_s": round(time.time() - t0, 3),
                                   "error": None, "subqueries": list(qs)})
                return qs
            except Exception as e:  # noqa: BLE001
                mq_records.append({"question": question, "n_subqueries": 0,
                                   "llm_latency_s": round(time.time() - t0, 3),
                                   "error": repr(e), "subqueries": []})
                raise

        MultiQueryRetriever.generate_queries = patched_generate
        try:
            dataset = load_json(DATASET_PATH)
            by_id = {d["id"]: d for d in dataset}
            items = [by_id[i] for i in SAMPLE_IDS if i in by_id]
            if len(items) < 5:
                items = dataset[:8]
            mq_section["sample_ids"] = [it.get("id") for it in items]
            off_ok_all = True
            on_ok_all = True
            for it in items:
                q = it["question"]
                entities = it.get("entities", [])
                srow = {"id": it.get("id"), "question": q, "off": None, "on": None, "error": None}
                # OFF：显式 need_multiquery=False
                try:
                    before = len(mq_records)
                    docs_off, meta_off = rag_mod.retrieve_documents(q, need_multiquery=False)
                    off_mq_calls = len(mq_records) - before
                    basic_docs = rag_mod.base_retriever.invoke(q)
                    ids_off = [doc_identity(d) for d in docs_off]
                    ids_basic = [doc_identity(d) for d in basic_docs]
                    m_off = metrics_for(entities, docs_off)
                    m_off["latency_s"] = meta_off["retrieve_latency_s"]
                    srow["off"] = {
                        "mq_calls": off_mq_calls,
                        "docs_identical_to_basic": ids_off == ids_basic,
                        "n_docs": len(docs_off),
                        "metrics": m_off,
                        "meta_multiquery_enabled": meta_off["multiquery_enabled"],
                    }
                    if off_mq_calls != 0 or ids_off != ids_basic:
                        off_ok_all = False
                except Exception as e:  # noqa: BLE001
                    srow["error"] = f"off:{e!r}"
                    off_ok_all = False
                # ON：显式 need_multiquery=True
                try:
                    before = len(mq_records)
                    docs_on, meta_on = rag_mod.retrieve_documents(q, need_multiquery=True)
                    on_records = mq_records[before:]
                    m_on = metrics_for(entities, docs_on)
                    m_on["latency_s"] = meta_on["retrieve_latency_s"]
                    rec = on_records[-1] if on_records else None
                    srow["on"] = {
                        "mq_calls": len(on_records),
                        "mq_record": rec,
                        "n_docs": len(docs_on),
                        "metrics": m_on,
                        "meta_multiquery_enabled": meta_on["multiquery_enabled"],
                    }
                    if not rec or rec.get("error") or rec.get("n_subqueries", 0) < 1:
                        on_ok_all = False
                except Exception as e:  # noqa: BLE001
                    srow["error"] = (srow["error"] or "") + f" | on:{e!r}"
                    on_ok_all = False
                mq_section["samples"].append(srow)
                logger.log(f"  id={it.get('id')} off_mq={srow['off']['mq_calls'] if srow.get('off') else 'ERR'} "
                           f"on_subq={ (srow.get('on') or {}).get('mq_record',{}).get('n_subqueries') if srow.get('on') else 'ERR'}")
        finally:
            MultiQueryRetriever.generate_queries = orig_generate

        on_records_all = [s["on"]["mq_record"] for s in mq_section["samples"] if s.get("on") and s["on"].get("mq_record")]
        mq_section["aggregate"] = {
            "n_samples": len(mq_section["samples"]),
            "off_zero_mq_calls": off_ok_all,
            "on_all_have_subqueries": on_ok_all,
            "on_subquery_counts": [r.get("n_subqueries") for r in on_records_all],
            "on_llm_latency_s_mean": round(
                sum(r["llm_latency_s"] for r in on_records_all if r.get("llm_latency_s") is not None) / len(on_records_all), 3
            ) if on_records_all else None,
            "on_errors": [r.get("error") for r in on_records_all if r.get("error")],
        }
        mq_section["pass"] = off_ok_all and on_ok_all
        result["commands"].append({"step": "mq_on_off_sample", "command": "retrieve_documents(need_multiquery=False/True) x8", "exit_code": 0 if mq_section["pass"] else 1})
    except Exception as e:  # noqa: BLE001
        mq_section["error"] = repr(e)
        mq_section["traceback"] = traceback.format_exc()[-1500:]
        result["errors"].append(f"mq:{e!r}")
    result["mq_on_off"] = mq_section

    # ---- 4. 降级/报错隔离用例 ----
    logger.log("[4/5] 降级/报错隔离用例（独立子进程）")
    cases = {
        "local_default_ok": {"EMBEDDING_BACKEND": "local", "MULTIQUERY_ENABLED": "false", "RERANKER_ENABLED": "false"},
        "http_bad": {"EMBEDDING_BACKEND": "http", "EMBEDDING_BASE_URL": "http://127.0.0.1:9/v1",
                     "EMBEDDING_API_KEY": "perf-fake-key", "EMBEDDING_MODEL": "perf-fake-model"},
        "onnx_no_runtime": {"EMBEDDING_BACKEND": "onnx"},
        "reranker_offline": {"RERANKER_ENABLED": "true", "RERANKER_MODEL": "perf-smoke/no-such-reranker-model",
                             "RERANKER_CACHE_DIR": ""},
        "reranker_http_bad": {"RERANKER_ENABLED": "true", "RERANKER_HTTP_URL": "http://127.0.0.1:9/rerank",
                              "RERANKER_HTTP_MODEL": "perf-fake", "RERANKER_TIMEOUT": "5"},
    }
    deg = {}
    for name, extra in cases.items():
        try:
            logger.log(f"  case={name}")
            deg[name] = run_case_subprocess(name, extra)
            for _k in ("stdout_tail", "stderr_tail"):
                _tail = deg[name].get(_k)
                if _tail:
                    logger.log(f"  [{name}] {_k}:\n{_tail[-1800:]}")
        except Exception as e:  # noqa: BLE001
            deg[name] = {"case": name, "pass": False, "error": repr(e), "traceback": traceback.format_exc()[-1200:]}
    result["degradation_cases"] = deg
    result["commands"].append({"step": "degradation_cases", "command": "python _perf_smoke.py --case <name> x5",
                               "exit_code": 0 if all(c.get("pass") for c in deg.values()) else 1})

    # ---- 5. 汇总 ----
    logger.log("[5/5] 汇总落盘")
    compile_ok = bool(compile_info.get("all_ok") and compile_info.get("import_ok"))
    baseline_ok = bool(baseline_section.get("pass"))
    mq_ok = bool(mq_section.get("pass"))
    deg_ok = all(c.get("pass") for c in deg.values())
    result["overall_pass"] = bool(compile_ok and baseline_ok and mq_ok and deg_ok)
    result["python_exit_code"] = 0 if result["overall_pass"] else 2
    result["elapsed_s"] = round(time.time() - t_start, 2)
    result["notes"] = [
        "本脚本在 --rm 临时容器内运行，未在运行中的 yanji_agent_api 容器内 pip install；",
        "默认配置（MULTIQUERY_ENABLED=false/EMBEDDING_BACKEND=local/RERANKER_ENABLED=false）下不发起改写 LLM 与 reranker 调用；",
        "65 条基线为本地 BGE + 持久化 chroma 的 basic 路径，与 eval_retrieval_compare.json 同口径；差值允许小幅波动，判定阈值 R@5/MRR ±0.02；",
        "MQ 小样本仅调用检索改写 LLM（DeepSeek），未调用回答 LLM，未发起 /chat；",
        "降级用例均在独立子进程中以隔离环境变量运行，不污染主进程模块级后端；",
        "onnxruntime 1.23.2 的安装/导入验证在独立 --rm 容器完成（见 dependency_verification）；本镜像实测已内置 1.23.2，onnx 用例走 reserved_branch（已安装但预留加载逻辑未实现），未安装分支仅在无该包环境触发；",
        "#16 未获 restart 授权：现网 uvicorn 仍运行 #23 代码，本轮改动需用户授权 restart 后生效；默认关闭故行为无变化。",
    ]
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.log("PERF_SMOKE_JSON", str(OUT_JSON), "overall_pass=", result["overall_pass"],
               "exit=", result["python_exit_code"], "elapsed=", result["elapsed_s"])
    logger.close()
    return result["python_exit_code"]


if __name__ == "__main__":
    sys.exit(main())
