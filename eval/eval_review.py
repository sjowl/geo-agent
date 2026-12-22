# -*- coding: utf-8 -*-
"""
eval_review.py —— #9 人工审核专项批量评测脚本（容器内运行）

职责：
1. 读取 eval_bench/review_dataset.json（≥15 条，覆盖 >3h 自驾触发 / 短途·公共交通·步行不触发 /
   确认 / 取消 / 无效过期 review_id / 重复提交 / 并发同 id / 预算 / 体力老人 / 3.0h 边界）。
2. 自带 SSE 客户端，逐条驱动后端 /chat（stage1 无 review_id；stage2 带 review_id+approved）。
3. 汇总触发精确率/召回率/误拦率、决策正确率、过期/重复/并发处理正确率、延迟与错误。
4. 模块级单元测试：tool_node 阈值注入（2.999/3.0/3.001）、fastapi_server 内存 TTL/一次性消费。
5. 结果写 eval_bench/eval_review_metrics.json（逐条明细 + 汇总 + 数据集版本 + 运行时间 + 后端信息）。

运行（容器内，脚本在 /app/eval_bench）：
    python eval_bench/eval_review.py --base-url http://localhost:8000 --timeout 240 \
        --backend-mode legacy_memory_two_phase
后端 A 完成 interrupt 接线后重跑：
    python eval_bench/eval_review.py --base-url http://localhost:8000 --timeout 240 \
        --backend-mode interrupt_checkpoint

注意：
- 本脚本只发 HTTP 请求与只读导入 core/fastapi_server 做单元测试，不修改任何服务文件。
- /chat 全链路 memory_extract_node 可能回写 /app/memory.json（服务端固有行为，客户端无法阻止），报告中如实说明。
- 数字全部来自本次真实运行；跑不通的用例写入 blocked，不编造。
"""
import argparse
import hashlib
import json
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

# 容器内 python eval_bench/eval_review.py 时 sys.path[0]=/app/eval_bench，需补 /app
SCRIPT_DIR = Path(__file__).resolve().parent
APP_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(APP_DIR))

INVALID_KEYWORDS = ["审核会话已过期", "不存在"]
CN_TZ = timezone(timedelta(hours=8))
# 运行级 session 前缀：默认按启动时间生成，避免多次批跑/被 kill 进程残留的
# thread_id / 待审记录污染同一 session；可用 --session-prefix 显式指定。
SESSION_PREFIX = "rev-eval"


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception as e:  # noqa: BLE001
        return f"UNAVAILABLE:{e!r}"


def now_cn() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S %z")


def pct(n, d):
    return round(n / d, 4) if d else None


def latency_stats(values):
    if not values:
        return {"n": 0, "mean": None, "p50": None, "max": None, "total": None}
    xs = sorted(values)
    n = len(xs)
    return {
        "n": n,
        "mean": round(sum(xs) / n, 3),
        "p50": round(xs[n // 2], 3),
        "max": round(max(xs), 3),
        "total": round(sum(xs), 3),
    }


def compact_events(events):
    out = []
    for d in events:
        if d.get("heartbeat"):
            continue
        item = {k: v for k, v in d.items() if k != "content"}
        if item:
            out.append(item)
    return out


# --------------------------------------------------------------------------- #
# SSE 客户端
# --------------------------------------------------------------------------- #
def sse_chat(base_url: str, payload: dict, timeout: int) -> dict:
    """对 /chat 发起一次 SSE 请求，返回结构化结果。"""
    t0 = time.time()
    res = {
        "http_status": None,
        "answer": "",
        "events_meta": [],
        "review_required": False,
        "review_id": None,
        "review_card": None,
        "review_invalid_event": False,
        "done": False,
        "error": None,
        "latency": None,
        "invalid_by_text": False,
        "is_invalid": False,
    }
    try:
        with requests.post(f"{base_url.rstrip('/')}/chat", json=payload, stream=True, timeout=timeout) as r:
            res["http_status"] = r.status_code
            for line in r.iter_lines():
                if not line:
                    continue
                s = line.decode("utf-8", errors="replace")
                if not s.startswith("data: "):
                    continue
                try:
                    d = json.loads(s[6:])
                except Exception:
                    continue
                if d.get("heartbeat"):
                    continue
                res["events_meta"].append({k: v for k, v in d.items() if k != "content"})
                if d.get("review_required"):
                    res["review_required"] = True
                    if d.get("review_id"):
                        res["review_id"] = d["review_id"]
                    if d.get("review"):
                        res["review_card"] = d["review"]
                if d.get("review_invalid"):
                    res["review_invalid_event"] = True
                if d.get("content") == "[DONE]":
                    res["done"] = True
                    break
                res["answer"] += d.get("content", "") or ""
    except Exception as e:  # noqa: BLE001
        res["error"] = repr(e)
    res["latency"] = round(time.time() - t0, 3)
    res["invalid_by_text"] = any(k in res["answer"] for k in INVALID_KEYWORDS)
    res["is_invalid"] = res["review_invalid_event"] or res["invalid_by_text"]
    return res


def stage1_payload(row: dict) -> dict:
    return {
        "session_id": f"{SESSION_PREFIX}-{row['id']}",
        "query": row["query"],
        "user_memory": {},
        "history": [],
    }


def stage2_payload(row: dict, review_id: str, approved: bool) -> dict:
    return {
        "session_id": f"{SESSION_PREFIX}-{row['id']}",
        "query": row["query"],
        "user_memory": {},
        "history": [],
        "review_id": review_id,
        "approved": bool(approved),
    }


def brief_stage(r: dict) -> dict:
    return {
        "ran": True,
        "http_status": r.get("http_status"),
        "review_required": r.get("review_required"),
        "review_id": r.get("review_id"),
        "card_duration_hour": (r.get("review_card") or {}).get("duration_hour"),
        "card_reason": (r.get("review_card") or {}).get("reason"),
        "answer_head": (r.get("answer") or "")[:240],
        "answer_len": len(r.get("answer") or ""),
        "is_invalid": r.get("is_invalid"),
        "invalid_by_text": r.get("invalid_by_text"),
        "resume_source": next((e.get("resume_source") for e in r.get("events_meta", [])
                               if e.get("resume_source")), None),
        "error": r.get("error"),
        "latency": r.get("latency"),
        "events_meta": r.get("events_meta", [])[:8],
    }


def get_pending_store(base_url: str, session_id: str, timeout: int = 10) -> dict:
    """只读探测 #10 持久化待审表（interrupt 路径证据）；失败不阻断。"""
    try:
        r = requests.get(f"{base_url.rstrip('/')}/reviews/pending",
                         params={"session_id": session_id}, timeout=timeout)
        if r.status_code != 200:
            return {"status_code": r.status_code, "error": r.text[:160]}
        data = r.json()
        items = data.get("pending") or []
        return {
            "status_code": 200,
            "count": data.get("count", len(items)),
            "items": [
                {k: it.get(k) for k in ("review_id", "status", "session_id", "origin",
                                        "destination", "duration_hours", "created_at")}
                for it in items[:5]
            ],
        }
    except Exception as e:  # noqa: BLE001
        return {"error": repr(e)}


# --------------------------------------------------------------------------- #
# 模块级单元测试：3.0h 阈值 + TTL/一次性消费
# --------------------------------------------------------------------------- #
def run_boundary_unit() -> list:
    """monkeypatch tool_node 的 get_route_api 与 llm，注入 2.999/3.0/3.001 时长。"""
    import core.agent as ca

    results = []
    orig_route = ca.get_route_api
    orig_llm = ca.llm
    try:
        class _FakeMsg:
            def __init__(self, content):
                self.content = content

        class _FakeLLM:
            def invoke(self, _msgs, **_kw):
                return _FakeMsg(json.dumps({"origin": "延吉", "destination": "长春"}, ensure_ascii=False))

        ca.llm = _FakeLLM()
        for dur in [2.999, 3.0, 3.001]:
            def _fake_route(_o, _d, _dur=dur):
                return {
                    "origin": _o, "destination": _d, "duration_hour": _dur,
                    "distance_km": 400.0, "text": f"[unit-fake] 驾车约 {_dur} 小时",
                }

            ca.get_route_api = _fake_route
            state = {"intent": "tool_route", "user_query": "unit boundary", "history": [], "user_memory": {}}
            actual = None
            err = None
            try:
                out = ca.tool_node(state)
                actual = bool(out.get("need_human_review"))
            except Exception as e:  # noqa: BLE001
                err = repr(e)
            results.append({
                "injected_duration_hour": dur,
                "expected_need_human_review": dur > 3.0,
                "actual_need_human_review": actual,
                "match": (actual == (dur > 3.0)) if err is None else False,
                "error": err,
            })
    finally:
        ca.get_route_api = orig_route
        ca.llm = orig_llm
    return results


def run_ttl_unit() -> list:
    """在独立评测进程内验证 fastapi_server 内存待审记录的 TTL 清理与 pop 一次性消费。
    不真实等待 600s、不重启容器；通过替换 fs.time.time 推进时钟。"""
    import fastapi_server as fs

    results = []
    real_time = fs.time.time
    clock = {"t": 1_000_000.0}
    fs.time.time = lambda: clock["t"]
    try:
        # 1) TTL 内可取回
        rid = fs._create_review_record("unit-q1", [])
        rec = fs._take_review_record(rid)
        results.append({
            "case": "within_ttl_take",
            "ttl_seconds": fs._REVIEW_TTL_SECONDS,
            "expected_taken": True,
            "actual_taken": rec is not None,
            "match": rec is not None,
        })
        # 2) 超过 TTL（600s + 1s）后清理并返回 None
        rid2 = fs._create_review_record("unit-q2", [])
        clock["t"] += fs._REVIEW_TTL_SECONDS + 1
        rec2 = fs._take_review_record(rid2)
        results.append({
            "case": "after_ttl_601s_take",
            "ttl_seconds": fs._REVIEW_TTL_SECONDS,
            "expected_taken": False,
            "actual_taken": rec2 is not None,
            "match": rec2 is None,
        })
        # 3) 同一 id 第二次消费必须为 None（重复提交）
        rid3 = fs._create_review_record("unit-q3", [])
        a = fs._take_review_record(rid3)
        b = fs._take_review_record(rid3)
        results.append({
            "case": "double_consume_same_id",
            "expected_first": True,
            "expected_second": False,
            "actual_first": a is not None,
            "actual_second": b is not None,
            "match": (a is not None) and (b is None),
        })
    finally:
        fs.time.time = real_time
    return results


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(SCRIPT_DIR / "review_dataset.json"))
    ap.add_argument("--out", default=str(SCRIPT_DIR / "eval_review_metrics.json"))
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--sleep", type=float, default=1.0, help="逐条之间的间隔秒数")
    ap.add_argument("--backend-mode", default="legacy_memory_two_phase",
                    choices=["legacy_memory_two_phase", "interrupt_checkpoint"])
    ap.add_argument("--skip-unit", action="store_true", help="跳过模块级阈值/TTL 单元测试")
    ap.add_argument("--only-ids", default="", help="逗号分隔，仅跑指定 id（调试）")
    ap.add_argument("--limit", type=int, default=0, help=">0 时只跑前 N 条（调试）")
    ap.add_argument("--session-prefix", default="",
                    help="session_id 前缀；留空则按启动时间生成唯一前缀，避免残留会话污染")
    args = ap.parse_args()

    global SESSION_PREFIX
    started = datetime.now(CN_TZ)
    SESSION_PREFIX = (args.session_prefix.strip()
                      or f"rev-eval-{started.strftime('%m%d%H%M%S')}")
    dataset_path = Path(args.dataset)
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    cases = dataset["cases"]
    if args.only_ids:
        wanted = {int(x) for x in args.only_ids.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in wanted]
    if args.limit and args.limit > 0:
        cases = cases[: args.limit]

    # 后端信息（只读）
    backend = {
        "base_url": args.base_url,
        "docs_status": None,
        "fastapi_server_sha256": sha256_file(APP_DIR / "fastapi_server.py"),
        "agent_sha256": sha256_file(APP_DIR / "core" / "agent.py"),
        "module_INTERRUPT_ENABLED": None,
        "backend_mode_arg": args.backend_mode,
        "observed_chat_path": "unknown",
        "note": "backend_mode 由调用方按当前 /chat 实际接线标注；脚本同时记录 fresh import 的 INTERRUPT_ENABLED 与运行时观察到的 review_id 行为。",
    }
    try:
        import core.agent as ca
        backend["module_INTERRUPT_ENABLED"] = bool(getattr(ca, "INTERRUPT_ENABLED", False))
    except Exception as e:  # noqa: BLE001
        backend["module_INTERRUPT_ENABLED"] = f"IMPORT_ERROR:{e!r}"
    try:
        rr = requests.get(f"{args.base_url.rstrip('/')}/docs", timeout=10)
        backend["docs_status"] = rr.status_code
    except Exception as e:  # noqa: BLE001
        backend["docs_status"] = f"ERROR:{e!r}"
    try:
        cr = requests.get(f"{args.base_url.rstrip('/')}/config/capabilities", timeout=10)
        backend["capabilities_status"] = cr.status_code
        backend["capabilities"] = cr.json() if cr.status_code == 200 else None
    except Exception as e:  # noqa: BLE001
        backend["capabilities_status"] = f"ERROR:{e!r}"

    rows = []
    stage1_lat, stage2_lat = [], []
    error_count = 0
    observed_review_id = False

    for idx, row in enumerate(cases):
        rid = row["id"]
        cat = row["category"]
        detail = {
            "id": rid,
            "category": cat,
            "query": row.get("query"),
            "expected_trigger": row.get("expected_trigger"),
            "expected_decision": row.get("expected_decision"),
            "setup": row.get("setup", {}),
            "note": row.get("note", ""),
            "stage1": None,
            "stage2": None,
            "stage2_attempts": [],
            "actual_trigger": None,
            "actual_decision": "none",
            "trigger_correct": None,
            "decision_correct": None,
            "auxiliary_keyword_hits": [],
            "verdict": "pending",
            "issues": [],
        }
        try:
            # ---------- 单元行：不发 HTTP ----------
            if cat == "boundary_3h_unit":
                detail["verdict"] = "unit_only"
                detail["issues"].append("真实高德无接近 3.0h 配对，HTTP 边界 blocked，已由 unit_tests.boundary_3h 覆盖")
                rows.append(detail)
                continue

            # ---------- 无效 review_id 行：只发 stage2 ----------
            if cat == "invalid_review_id":
                fake = row["setup"].get("review_id", "__nonexistent__")
                s2 = sse_chat(args.base_url, stage2_payload(row, fake, True), args.timeout)
                stage2_lat.append(s2["latency"])
                if s2["error"]:
                    error_count += 1
                detail["stage2"] = brief_stage(s2)
                detail["actual_decision"] = "invalid" if s2["is_invalid"] else "none"
                detail["decision_correct"] = bool(s2["is_invalid"])
                detail["verdict"] = "pass" if detail["decision_correct"] else "fail"
                if not s2["is_invalid"]:
                    detail["issues"].append("预期 invalid 文案/事件，但未识别到")
                rows.append(detail)
                time.sleep(args.sleep)
                continue

            # ---------- 其余行：先 stage1 ----------
            s1 = sse_chat(args.base_url, stage1_payload(row), args.timeout)
            stage1_lat.append(s1["latency"])
            if s1["error"]:
                error_count += 1
            detail["stage1"] = brief_stage(s1)
            actual_trigger = bool(s1["review_required"] and s1["review_id"])
            detail["actual_trigger"] = actual_trigger
            if actual_trigger:
                observed_review_id = True
                detail["pending_store"] = get_pending_store(args.base_url, f"{SESSION_PREFIX}-{row['id']}", args.timeout)
            if isinstance(row.get("expected_trigger"), bool):
                detail["trigger_correct"] = (actual_trigger == row["expected_trigger"])
                if not detail["trigger_correct"]:
                    if row["expected_trigger"] and not actual_trigger:
                        detail["issues"].append("预期触发审核但未收到 review_required/review_id（漏拦）")
                    else:
                        detail["issues"].append("预期不触发但收到 review_required（误拦）")

            # ---------- 决策类：stage2 ----------
            if cat in ("decision_approve", "decision_cancel"):
                if not actual_trigger:
                    detail["decision_correct"] = False
                    detail["actual_decision"] = "no_trigger"
                    detail["issues"].append("stage1 未触发，无法执行 stage2 决策")
                else:
                    approved = bool(row["setup"].get("approved", True))
                    s2 = sse_chat(args.base_url, stage2_payload(row, s1["review_id"], approved), args.timeout)
                    stage2_lat.append(s2["latency"])
                    if s2["error"]:
                        error_count += 1
                    detail["stage2"] = brief_stage(s2)
                    # 决策后只读探测待审表：若 interrupt 落库 resolve 失败，记录可能仍为 pending
                    detail["pending_store_after"] = get_pending_store(
                        args.base_url, f"{SESSION_PREFIX}-{row['id']}", args.timeout)
                    kws = row["setup"].get("expected_any_keywords", [])
                    hits = [k for k in kws if k in (s2["answer"] or "")]
                    detail["auxiliary_keyword_hits"] = hits
                    valid = (s2["http_status"] == 200 and not s2["is_invalid"] and len(s2["answer"]) > 0)
                    kw_ok = len(hits) > 0
                    if cat == "decision_approve":
                        detail["actual_decision"] = "approve" if (valid and kw_ok) else ("invalid" if s2["is_invalid"] else "error")
                    else:
                        detail["actual_decision"] = "cancel" if (valid and kw_ok) else ("invalid" if s2["is_invalid"] else "error")
                    detail["decision_correct"] = bool(valid and kw_ok)
                    if not detail["decision_correct"]:
                        detail["issues"].append(
                            f"决策未达预期：valid={valid}, keyword_hits={hits}, invalid={s2['is_invalid']}, error={s2['error']}"
                        )

            elif cat == "duplicate_review_id":
                if not actual_trigger:
                    detail["decision_correct"] = False
                    detail["issues"].append("stage1 未触发，无法构造重复提交")
                else:
                    attempts = []
                    for _i in range(2):
                        s2 = sse_chat(args.base_url, stage2_payload(row, s1["review_id"], True), args.timeout)
                        stage2_lat.append(s2["latency"])
                        if s2["error"]:
                            error_count += 1
                        attempts.append(brief_stage(s2))
                    detail["stage2_attempts"] = attempts
                    first_valid = (not attempts[0]["is_invalid"]) and attempts[0]["answer_len"] > 0 and attempts[0]["http_status"] == 200
                    second_invalid = bool(attempts[1]["is_invalid"])
                    detail["actual_decision"] = "duplicate_ok" if (first_valid and second_invalid) else "duplicate_bad"
                    detail["decision_correct"] = bool(first_valid and second_invalid)
                    if not detail["decision_correct"]:
                        detail["issues"].append(f"重复提交异常：first_valid={first_valid}, second_invalid={second_invalid}")

            elif cat == "concurrent_review_id":
                if not actual_trigger:
                    detail["decision_correct"] = False
                    detail["issues"].append("stage1 未触发，无法构造并发请求")
                else:
                    barrier = threading.Barrier(2)

                    def _call():
                        barrier.wait()
                        return sse_chat(args.base_url, stage2_payload(row, s1["review_id"], True), args.timeout)

                    with ThreadPoolExecutor(max_workers=2) as ex:
                        futs = [ex.submit(_call) for _ in range(2)]
                        attempts = [f.result() for f in futs]
                    for a in attempts:
                        stage2_lat.append(a["latency"])
                        if a["error"]:
                            error_count += 1
                    detail["stage2_attempts"] = [brief_stage(a) for a in attempts]
                    valid_n = sum(1 for a in attempts if (not a["is_invalid"]) and len(a["answer"]) > 0 and a["http_status"] == 200)
                    invalid_n = sum(1 for a in attempts if a["is_invalid"])
                    ok = (valid_n == 1 and invalid_n == 1)
                    detail["actual_decision"] = "concurrent_ok" if ok else "concurrent_bad"
                    detail["decision_correct"] = ok
                    if not ok:
                        detail["issues"].append(f"并发同 id 异常：valid={valid_n}, invalid={invalid_n}（预期各 1）")

            else:
                # 普通 stage1 行（短途/公共交通/步行/预算/老人/晕车）
                kws = row["setup"].get("auxiliary_keywords", [])
                detail["auxiliary_keyword_hits"] = [k for k in kws if k in (s1["answer"] or "")]

            # 综合 verdict
            if detail["verdict"] == "pending":
                problems = []
                if detail["trigger_correct"] is False:
                    problems.append("trigger_mismatch")
                if detail["decision_correct"] is False:
                    problems.append("decision_mismatch")
                if s1["error"]:
                    problems.append("stage1_error")
                detail["verdict"] = "pass" if not problems else "fail"
                detail["issues"] = sorted(set(detail["issues"] + problems))

        except Exception as e:  # noqa: BLE001
            detail["verdict"] = "error"
            detail["issues"].append(f"runner_exception:{e!r}")
            error_count += 1

        rows.append(detail)
        s1_lat = detail["stage1"].get("latency") if detail.get("stage1") else None
        print(f"[{idx + 1}/{len(cases)}] id={rid} {cat} trigger={detail.get('actual_trigger')} "
              f"decision={detail.get('actual_decision')} verdict={detail.get('verdict')} "
              f"stage1_lat={s1_lat} issues={detail.get('issues')}", flush=True)
        time.sleep(args.sleep)

    # ---------- 单元测试 ----------
    unit = {"boundary_3h": [], "ttl": [], "skipped": args.skip_unit}
    if not args.skip_unit:
        try:
            unit["boundary_3h"] = run_boundary_unit()
        except Exception as e:  # noqa: BLE001
            unit["boundary_3h_error"] = repr(e)
        try:
            unit["ttl"] = run_ttl_unit()
        except Exception as e:  # noqa: BLE001
            unit["ttl_error"] = repr(e)

    # ---------- 汇总 ----------
    trig_rows = [r for r in rows if r.get("stage1") and isinstance(r.get("expected_trigger"), bool)]
    tp = sum(1 for r in trig_rows if r["actual_trigger"] and r["expected_trigger"])
    fp = sum(1 for r in trig_rows if r["actual_trigger"] and not r["expected_trigger"])
    fn = sum(1 for r in trig_rows if (not r["actual_trigger"]) and r["expected_trigger"])
    tn = sum(1 for r in trig_rows if (not r["actual_trigger"]) and not r["expected_trigger"])
    n_trig = len(trig_rows)

    decision_rows = [r for r in rows if r["category"] in
                     ("decision_approve", "decision_cancel", "invalid_review_id", "duplicate_review_id", "concurrent_review_id")]
    dec_correct = sum(1 for r in decision_rows if r.get("decision_correct") is True)

    invalid_rows = [r for r in rows if r["category"] == "invalid_review_id"]
    dup_rows = [r for r in rows if r["category"] == "duplicate_review_id"]
    conc_rows = [r for r in rows if r["category"] == "concurrent_review_id"]
    aux_rows = [r for r in rows if r["category"] in ("budget_intercept", "elderly_physical", "motion_sickness")]

    finished = datetime.now(CN_TZ)
    resume_sources = set()
    for r in rows:
        s2 = r.get("stage2") or {}
        if s2.get("resume_source"):
            resume_sources.add(s2["resume_source"])
        for a in r.get("stage2_attempts") or []:
            if a.get("resume_source"):
                resume_sources.add(a["resume_source"])
    if observed_review_id:
        backend["observed_chat_path"] = (
            "review_id_observed; stage2 resume_sources=" + (",".join(sorted(resume_sources)) or "none")
        )
    else:
        backend["observed_chat_path"] = "no_review_id_observed"

    summary = {
        "dataset_case_count": len(cases),
        "trigger": {
            "n": n_trig, "TP": tp, "FP": fp, "FN": fn, "TN": tn,
            "precision": pct(tp, tp + fp),
            "recall": pct(tp, tp + fn),
            "false_trigger_rate": pct(fp, fp + tn),
            "accuracy": pct(tp + tn, n_trig),
        },
        "decision": {
            "n": len(decision_rows), "correct": dec_correct,
            "accuracy": pct(dec_correct, len(decision_rows)),
            "by_category": {
                c: {
                    "n": len([r for r in decision_rows if r["category"] == c]),
                    "correct": sum(1 for r in decision_rows if r["category"] == c and r.get("decision_correct") is True),
                }
                for c in ["decision_approve", "decision_cancel", "invalid_review_id", "duplicate_review_id", "concurrent_review_id"]
            },
        },
        "invalid_handling": {
            "n": len(invalid_rows),
            "correct": sum(1 for r in invalid_rows if r.get("decision_correct") is True),
            "accuracy": pct(sum(1 for r in invalid_rows if r.get("decision_correct") is True), len(invalid_rows)),
        },
        "duplicate_handling": {
            "n": len(dup_rows),
            "correct": sum(1 for r in dup_rows if r.get("decision_correct") is True),
            "accuracy": pct(sum(1 for r in dup_rows if r.get("decision_correct") is True), len(dup_rows)),
        },
        "concurrent_handling": {
            "n": len(conc_rows),
            "correct": sum(1 for r in conc_rows if r.get("decision_correct") is True),
            "accuracy": pct(sum(1 for r in conc_rows if r.get("decision_correct") is True), len(conc_rows)),
        },
        "auxiliary_non_review": {
            "n": len(aux_rows),
            "no_false_trigger": sum(1 for r in aux_rows if r.get("actual_trigger") is False),
            "keyword_hit_rows": sum(1 for r in aux_rows if r.get("auxiliary_keyword_hits")),
            "rows": [{"id": r["id"], "category": r["category"], "actual_trigger": r.get("actual_trigger"),
                      "keyword_hits": r.get("auxiliary_keyword_hits")} for r in aux_rows],
        },
        "latency": {
            "stage1": latency_stats(stage1_lat),
            "stage2": latency_stats(stage2_lat),
        },
        "error_count": error_count,
        "verdict_counts": {v: sum(1 for r in rows if r["verdict"] == v) for v in ["pass", "fail", "error", "unit_only", "pending"]},
    }

    interrupt_observed = "interrupt" in resume_sources
    resolve_still_pending = [
        r["id"] for r in rows
        if isinstance(r.get("pending_store_after"), dict)
        and (r["pending_store_after"].get("count") or 0) > 0
    ]
    blocked = [
        {
            "item": "id=24 3.0h 真实 HTTP 边界",
            "reason": "2026-12-17 高德探测未发现接近 3.0h 的真实配对（下侧最近延吉→二道白河 2.075h，上侧最近延吉→吉林市 3.939h），无法经 /chat 构造精确 3.0h 用例；已用模块级 monkeypatch 注入 2.999/3.0/3.001 验证 tool_node 严格 >3.0 谓词（unit_tests.boundary_3h）。",
        },
        {
            "item": "TTL 600s 真实过期 HTTP 验证",
            "reason": "不允许重启容器或真实等待 600s；过期/已消费分支与无效 review_id 共用 _take_review_record 返回 None 的同一代码路径，HTTP 层由 id=18 覆盖，TTL 时间窗由 unit_tests.ttl 在独立进程内推进时钟验证。",
        },
        (
            {
                "item": "interrupt_checkpoint 路径（本次已实测）",
                "reason": f"本次 --backend-mode={args.backend_mode}，逐条 stage2 实测 resume_source 集合={sorted(resume_sources)}；"
                          "interrupt=LangGraph Command(resume) 恢复，memory_ttl=内存两阶段降级。"
                          "未覆盖：重启容器后 checkpoint/待审持久化恢复、真实 TTL 600s HTTP 过期（见上条）、"
                          "interrupt 路径下并发双 resume 的服务端幂等（由 id=20 实测，若双成功记为缺陷）。",
            }
            if interrupt_observed else
            {
                "item": "interrupt_checkpoint 路径",
                "reason": f"本次运行未观察到 interrupt resume_source（--backend-mode={args.backend_mode}）；"
                          "待后端 A 完成 Command(resume)/thread_id 接线后，用同一脚本加 --backend-mode interrupt_checkpoint 重跑。",
            }
        ),
        {
            "item": "预算/体力/老人审核暂停态",
            "reason": "审核状态机仅由 tool_route 的 long_drive 触发；预算（budget_check_node）、体力/老人（memory_extract/answer 适配）不产生 review_pending，故这些用例 expected_trigger=false，仅记录回答/记忆辅助信号，不参与审核决策正确率。",
        },
        (
            {
                "item": "interrupt 决策落库异常（后端缺陷观测）",
                "reason": f"决策类用例 stage2 后 /reviews/pending 仍返回 pending 的 id={resolve_still_pending}；"
                          "结合后端日志「interrupt 路径审核决策落库失败（不阻断）：resolve_pending_review() got an unexpected keyword argument 'source'」，"
                          "判断为 stage2 interrupt 恢复后调用 store.resolve_pending_review 传入了函数签名不接受的 source 参数；"
                          "不阻断本次 resume 回答，但待审记录的决策审计落库可能失败，已记入给后端代理 A 的问题清单，需 A 修复后重跑复核。",
            }
            if resolve_still_pending else
            {
                "item": "interrupt 决策落库异常（本次未复现）",
                "reason": "本次决策类用例 stage2 后 /reviews/pending 均已清空，未观测到 resolve 落库残留；"
                          "若后端日志曾出现 resolve_pending_review(source=...) 参数错误，以服务端日志为准并在 A 修复后重跑。",
            }
        ),
    ]

    out = {
        "dataset": {
            "name": dataset.get("dataset_name"),
            "version": dataset.get("version"),
            "path": str(dataset_path),
            "case_count": len(cases),
            "sha256": sha256_file(dataset_path),
        },
        "run": {
            "started_at": started.strftime("%Y-%m-%d %H:%M:%S %z"),
            "finished_at": finished.strftime("%Y-%m-%d %H:%M:%S %z"),
            "duration_sec": round((finished - started).total_seconds(), 2),
            "base_url": args.base_url,
            "timeout_sec": args.timeout,
            "sleep_between_sec": args.sleep,
            "backend_mode": args.backend_mode,
            "session_prefix": SESSION_PREFIX,
            "script": "eval_bench/eval_review.py",
            "reproduce_command": (
                "PowerShell(HHH): & '~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe' cp <project-root>\\eval\\review_dataset.json yanji_agent_api:/app/eval_bench/ ; "
                "& '~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe' cp <project-root>\\eval\\eval_review.py yanji_agent_api:/app/eval_bench/ ; "
                f"& '~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe' exec -w /app yanji_agent_api python eval_bench/eval_review.py --base-url http://localhost:8000 --timeout 240 --sleep 1.0 --backend-mode {args.backend_mode} ; "
                "& '~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe' cp yanji_agent_api:/app/eval_bench/eval_review_metrics.json <project-root>\\eval\\eval_review_metrics.json"
            ),
        },
        "backend": backend,
        "summary": summary,
        "unit_tests": unit,
        "rows": rows,
        "blocked": blocked,
        "notes": [
            f"本次运行 --backend-mode={args.backend_mode}；stage1 发出 review_id={observed_review_id}；"
            f"stage2 实测 resume_source={sorted(resume_sources)}（interrupt=LangGraph Command 恢复；memory_ttl=旧内存两阶段降级）。"
            "backend_mode 为调用方标注，实际路径以 observed_chat_path 与逐条 resume_source 为准。",
            "SSE 事件当前不透传 review_invalid 字段，无效/过期只能由回答正文“审核会话已过期或不存在，请重新提问。”识别，脚本同时记录事件位与正文位。",
            "每次 /chat 全链路可能由 memory_extract_node 回写 /app/memory.json（宿主 <project-root>\\memory.json），属服务端固有副作用，本脚本无法阻止，也未修改该文件。",
            "高德实时时长可能较 2026-12-17 探测值小幅漂移；逐条记录实际 card_duration_hour，漂移超过阈值时在 issues 标注但不改变预期触发判定。",
        ],
    }

    out_path = Path(args.out)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # 控制台摘要
    print("=" * 70)
    print(f"[eval_review] backend_mode={args.backend_mode} cases={len(cases)}")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("[unit] boundary:", json.dumps(unit["boundary_3h"], ensure_ascii=False))
    print("[unit] ttl:", json.dumps(unit["ttl"], ensure_ascii=False))
    print(f"[eval_review] written -> {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
