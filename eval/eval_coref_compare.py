# -*- coding: utf-8 -*-
"""
eval_coref_compare.py —— #8 指代消解前后对比（core.rewrite.rewrite_query）

运行环境：yanji_agent_api 容器内（/app 为项目根，eval_bench 为 docker cp 进去的 eval 目录）。
宿主机 PowerShell（<project-root>）：
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_coref_compare.py
  & "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_coref_compare.json <project-root>\\eval\\eval_coref_compare.json

判定方法（与 coref_dataset.json 的 judgment_method 一致）：
  - 触发：actual_trigger = core.rewrite.needs_rewrite(query, history)。
  - 正例正确：actual_trigger=True 且 rewrite_query 返回值 != 原句，且 expected_keywords 全部
    出现在改写结果（空白归一化子串匹配）。
  - 负例正确：actual_trigger=False 且返回值 == 原句（不调用 LLM）。
  - 回退：actual_trigger=True 但返回值 == 原句（含模型原样返回 / 空结果 / 过长 / 异常，
    通过捕获 rewrite_query 内部 print 的告警文本区分原因）。
  - 可选辅助：--chat-limit N 时对前 N 条（正例优先）走 /chat SSE，记录最终回答对
    ground_truth 关键词的命中情况，仅作端到端辅助指标，不计入改写正确率。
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
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(ROOT))

DATASET_PATH = SCRIPT_DIR / "coref_dataset.json"
DEFAULT_OUT = SCRIPT_DIR / "eval_coref_compare.json"


def norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def sha256_file(path: Path) -> str:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:
        return f"error:{e!r}"


def pct(x):
    return round(100.0 * x, 2)


def chat_sse(base_url: str, payload: dict, timeout: float):
    """最小 /chat SSE 客户端，返回 (answer, meta, error)。"""
    import requests
    answer_parts = []
    meta = {"review_required": False, "review_id": None, "review_invalid": False, "done_fields": {}}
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
        ans = "".join(answer_parts)
        if "审核会话已过期" in ans or "审核会话不存在" in ans:
            meta["review_invalid"] = True
        return ans, meta, repr(e)
    ans = "".join(answer_parts)
    # 注意：当前 legacy 后端 stream_generator 不会把 review_invalid 透传到 SSE 事件，
    # 仅在回答正文里返回“审核会话已过期或不存在”，这里按正文兜底识别。
    if "审核会话已过期" in ans or "审核会话不存在" in ans:
        meta["review_invalid"] = True
    return ans, meta, None


def main():
    ap = argparse.ArgumentParser(description="#8 指代消解前后对比")
    ap.add_argument("--dataset", default=str(DATASET_PATH))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--base-url", default="http://localhost:8000", help="/chat 服务地址（仅 --chat-limit>0 时使用）")
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--chat-limit", type=int, default=0, help="可选：对前 N 条（正例优先）跑 /chat 辅助对比，0=不跑")
    args = ap.parse_args()

    t_start = time.time()
    dataset = json.load(open(Path(args.dataset), encoding="utf-8"))
    cases = dataset["cases"]

    from core import rewrite as rw_mod
    from core.rewrite import rewrite_query, needs_rewrite

    env_info = {
        "run_time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python_version": sys.version.split()[0],
        "cwd": os.getcwd(),
        "dataset_path": str(Path(args.dataset).resolve()),
        "dataset_sha256": sha256_file(Path(args.dataset)),
        "dataset_version": dataset.get("version"),
        "n_cases": len(cases),
        "rewrite_module_path": str(Path(rw_mod.__file__).resolve()),
        "rewrite_module_sha256": sha256_file(Path(rw_mod.__file__).resolve()),
        "deepseek_base_url": os.getenv("DEEPSEEK_BASE_URL", ""),
        "deepseek_api_key_set": bool(os.getenv("DEEPSEEK_API_KEY")),
        "chat_base_url": args.base_url,
        "chat_limit": args.chat_limit,
        "versions": {},
    }
    for mod_name in ("langchain_openai", "langchain", "requests"):
        try:
            m = __import__(mod_name)
            env_info["versions"][mod_name] = getattr(m, "__version__", "unknown")
        except Exception as e:
            env_info["versions"][mod_name] = f"import_error:{e!r}"
    try:
        import requests
        rr = requests.get(args.base_url.rstrip("/") + "/docs", timeout=5)
        env_info["backend_docs_http"] = rr.status_code
    except Exception as e:
        env_info["backend_docs_http"] = None
        env_info["backend_docs_error"] = repr(e)

    # 可选 /chat 辅助：正例优先取前 chat_limit 条
    chat_ids = set()
    if args.chat_limit and args.chat_limit > 0:
        ordered = sorted(cases, key=lambda c: (0 if c.get("expected_trigger") else 1, c["id"]))
        chat_ids = {c["id"] for c in ordered[: args.chat_limit]}

    rows = []
    for c in cases:
        q = c["query"]
        history = c.get("history") or []
        row = {
            "id": c["id"],
            "category": c["category"],
            "query": q,
            "expected_trigger": c["expected_trigger"],
            "expected_resolved": c["expected_resolved"],
            "expected_keywords": c.get("expected_keywords", []),
            "ground_truth": c.get("ground_truth", []),
            "note": c.get("note", ""),
        }
        # 1) 触发判定
        t0 = time.perf_counter()
        try:
            actual_trigger = needs_rewrite(q, history)
        except Exception as e:
            actual_trigger = None
            row["trigger_error"] = repr(e)
        row["actual_trigger"] = actual_trigger

        # 2) 改写（捕获 stdout 告警以区分回退原因）
        buf = io.StringIO()
        t0 = time.perf_counter()
        try:
            with contextlib.redirect_stdout(buf):
                out = rewrite_query(q, history)
            latency = round(time.perf_counter() - t0, 3)
            row["rewritten"] = out
            row["latency_s"] = latency
            row["returned_original"] = (out == q)
        except Exception as e:
            row["rewritten"] = q
            row["latency_s"] = round(time.perf_counter() - t0, 3)
            row["returned_original"] = True
            row["rewrite_exception"] = repr(e)
        row["rewrite_stdout"] = buf.getvalue()[-800:]

        # 3) 关键词覆盖
        kw = c.get("expected_keywords", [])
        out_norm = norm(row["rewritten"])
        hit_kw = [k for k in kw if norm(k) in out_norm]
        row["keyword_hit"] = hit_kw
        row["keyword_coverage"] = round(len(hit_kw) / len(kw), 4) if kw else None

        # 4) 分类判定
        if c["expected_trigger"]:
            changed = not row["returned_original"]
            coverage_ok = (len(hit_kw) == len(kw)) if kw else changed
            row["trigger_match"] = bool(actual_trigger)
            row["changed"] = changed
            row["correct"] = bool(actual_trigger and changed and coverage_ok)
            if actual_trigger and not changed:
                if "异常" in buf.getvalue():
                    row["fallback_reason"] = "exception"
                elif "为空" in buf.getvalue():
                    row["fallback_reason"] = "empty_result"
                elif "过长" in buf.getvalue():
                    row["fallback_reason"] = "too_long"
                else:
                    row["fallback_reason"] = "model_returned_original"
            else:
                row["fallback_reason"] = None
        else:
            row["trigger_match"] = (actual_trigger == False)
            row["changed"] = not row["returned_original"]
            row["correct"] = bool((not actual_trigger) and row["returned_original"])
            row["fallback_reason"] = None

        # 5) 可选 /chat 端到端辅助
        if c["id"] in chat_ids:
            payload = {"session_id": f"coref-eval-{c['id']}", "query": q, "user_memory": {}, "history": history}
            t0 = time.perf_counter()
            ans, meta, err = chat_sse(args.base_url, payload, args.timeout)
            row["chat_aux"] = {
                "latency_s": round(time.perf_counter() - t0, 3),
                "answer": ans[:1500],
                "meta": meta,
                "error": err,
                "ground_truth_keyword_hit": [k for k in kw if norm(k) in norm(ans)],
                "ground_truth_keyword_coverage": round(
                    len([k for k in kw if norm(k) in norm(ans)]) / len(kw), 4
                ) if kw else None,
            }
        rows.append(row)
        print(f"[id={c['id']}] {c['category']} trigger={actual_trigger} correct={row['correct']} "
              f"changed={row['changed']} cov={row['keyword_coverage']} {q[:36]}", flush=True)

    # ---- 聚合 ----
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

    def mean(xs):
        return round(sum(xs) / len(xs), 4) if xs else None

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
            "mean_ground_truth_keyword_coverage": mean([r["chat_aux"]["ground_truth_keyword_coverage"] for r in chat_rows]),
            "errors": sum(1 for r in chat_rows if r["chat_aux"]["error"]),
            "review_triggered": sum(1 for r in chat_rows if r["chat_aux"]["meta"].get("review_required")),
            "note": "辅助指标：/chat 端到端回答对 expected_keywords 的覆盖率，受 RAG 检索与回答生成影响，不等同于改写正确率。",
        }

    result = {
        "task": "#8 指代消解前后对比 core.rewrite.rewrite_query",
        "backend_mode": "direct_import_core_rewrite",
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_s": round(time.time() - t_start, 2),
        "environment": env_info,
        "dataset": {
            "path": str(Path(args.dataset).resolve()),
            "version": dataset.get("version"),
            "n_cases": n,
            "n_positive": len(pos),
            "n_negative": len(neg),
            "categories": {c: sum(1 for r in rows if r["category"] == c) for c in sorted({r["category"] for r in rows})},
        },
        "metrics_definition": {
            "trigger_rate": "needs_rewrite=True 条数 / 总条数（脚本侧实际触发）",
            "trigger_precision": "TP/(TP+FP)，TP=预期触发且实际触发",
            "trigger_recall": "TP/(TP+FN)，FN=预期触发但未触发",
            "trigger_accuracy": "(TP+TN)/N",
            "rewrite_correct": "正例：实际触发且返回值改变且 expected_keywords 全部命中；负例：未触发且返回原句",
            "rewrite_success_rate_positive": "正例正确数 / 正例总数",
            "fallback_rate": "实际触发但返回原句条数 / 实际触发条数（模型原样返回/空/过长/异常）",
            "keyword_coverage": "改写结果命中 expected_keywords 数 / 关键词总数（均值）",
            "latency_s": "单次 rewrite_query 调用 wall-clock 秒数（含 needs_rewrite 判定与可能的 LLM 调用）",
            "chat_aux": "可选 /chat SSE 端到端回答关键词覆盖率，仅辅助",
        },
        "aggregate": {
            "n_total": n,
            "n_positive": len(pos),
            "n_negative": len(neg),
            "trigger": {
                "actual_trigger_count": len(trig),
                "expected_trigger_count": sum(1 for r in rows if r["expected_trigger"]),
                "TP": tp, "FP": fp, "FN": fn, "TN": tn,
                "trigger_precision": pct(tp / (tp + fp)) if (tp + fp) else None,
                "trigger_recall": pct(tp / (tp + fn)) if (tp + fn) else None,
                "trigger_accuracy": pct((tp + tn) / n) if n else None,
                "trigger_rate_actual": pct(len(trig) / n) if n else None,
            },
            "positive": {
                "correct": pos_correct,
                "correct_rate": pct(pos_correct / len(pos)) if pos else None,
                "changed": pos_changed,
                "changed_rate": pct(pos_changed / len(pos)) if pos else None,
                "fallback": pos_fallback,
                "fallback_rate_among_triggered": pct(pos_fallback / len(trig)) if trig else None,
                "mean_keyword_coverage": mean(covs),
            },
            "negative": {
                "correct": neg_correct,
                "correct_rate": pct(neg_correct / len(neg)) if neg else None,
                "false_trigger": neg_false_trigger,
            },
            "latency": {
                "mean_all_s": mean(lat_all),
                "mean_triggered_s": mean(lat_trig),
                "mean_fallback_s": mean(lat_fb),
                "max_s": round(max(lat_all), 3) if lat_all else None,
                "total_s": round(sum(lat_all), 3),
            },
            "by_category": by_cat,
            "chat_aux": chat_agg,
        },
        "rows": rows,
        "reproduce": {
            "host_shell": "PowerShell（HHH, <project-root>）",
            "commands": [
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp <project-root>\\eval yanji_agent_api:/app/eval_bench',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" exec -w /app yanji_agent_api python eval_bench/eval_coref_compare.py',
                '& "~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe" cp yanji_agent_api:/app/eval_bench/eval_coref_compare.json <project-root>\\eval\\eval_coref_compare.json',
            ],
            "optional_args": "--chat-limit 6 --base-url http://localhost:8000 --timeout 180 --out /app/eval_bench/eval_coref_compare.json",
            "note": "直接 import core.rewrite 在容器内运行；--chat-limit>0 时额外经 /chat SSE 跑端到端辅助对比，会产生后端记忆抽取等服务侧副作用（与正式问答一致）。",
        },
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("\n========== 指代消解汇总 ==========")
    print(json.dumps(result["aggregate"], ensure_ascii=False, indent=2))
    print(f"结果已写入: {out_path}")


if __name__ == "__main__":
    main()
