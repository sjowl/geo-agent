# -*- coding: utf-8 -*-
"""
#11 真中断恢复（LangGraph interrupt + SqliteSaver + Command(resume)）容器内 SSE 测试。

在 yanji_agent_api 容器内运行（cwd=/app）：

  # 完整 a/b/c：a 自驾>3h 触发 review 事件；b approved=true 断点续跑；c approved=false 取消
  docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py run

  # 仅第一阶段并把待审信息落盘（用于“重启后恢复”证据链）
  docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py keep-pending

  # 宿主 docker restart yanji_agent_api 之后，用持久化 pending review 断点续跑
  docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py resume <review_id> <session_id> <approved:true|false>

说明：
  - 直连容器内 http://localhost:8000，自带 SSE 客户端（requests）。
  - 每步打印 PASS/FAIL 与断言信息，结尾汇总；任一 FAIL 退出码 1。
  - resume_source 来自最终 [DONE] 载荷：interrupt=真中断恢复；memory_ttl=旧内存降级；
    memory_fallback_miss=两条路径都未命中（应判 FAIL 并排查）。
"""
import argparse
import json
import os
import sys
import time
import requests

BASE = "http://localhost:8000"
Q = "帮我规划从延吉到长春的自驾路线"
PENDING_FILE = "/app/state/interrupt_pending.json"

PASS_COUNT = 0
FAIL_COUNT = 0


def _check(name, ok, detail=""):
    global PASS_COUNT, FAIL_COUNT
    tag = "[PASS]" if ok else "[FAIL]"
    if ok:
        PASS_COUNT += 1
    else:
        FAIL_COUNT += 1
    print(f"{tag} {name}" + (f" —— {detail}" if detail else ""))


def _j(obj, limit=700):
    s = json.dumps(obj, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + f"...<truncated {len(s) - limit} chars>"


def chat_sse(payload, timeout=300):
    """POST /chat 消费 SSE，返回 (全文, 事件dict列表)；事件 dict 带 _event 事件名。"""
    full = ""
    events = []
    event_name = None
    with requests.post(f"{BASE}/chat", json=payload, stream=True, timeout=timeout) as r:
        for raw in r.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8")
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
                continue
            if not line.startswith("data:"):
                continue
            try:
                d = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                event_name = None
                continue
            d["_event"] = event_name
            events.append(d)
            event_name = None
            if d.get("heartbeat"):
                continue
            if d.get("content") == "[DONE]":
                break
            full += d.get("content", "") or ""
    return full, events


def _find_review(events):
    for d in events:
        if d.get("review_required") and d.get("review_id"):
            return d
    return None


def _done_payload(events):
    for d in reversed(events):
        if d.get("content") == "[DONE]":
            return d
    return {}


def _print_db_files():
    for p in ["/app/state/geo_agent.db", "/app/state/checkpoints.db"]:
        if os.path.exists(p):
            print(f"  状态文件 {p} 存在，大小 {os.path.getsize(p)} bytes")
        else:
            print(f"  [WARN] 状态文件 {p} 不存在")


def stage1(session_id, query=Q):
    print(f"\n--- 第一阶段（触发长途自驾审核）session={session_id} ---")
    full, events = chat_sse({"session_id": session_id, "query": query, "user_memory": {}, "history": []})
    review = _find_review(events)
    if not review:
        print("  未收到 review_required 事件。回答片段：", full[:500].replace("\n", " "))
        return None, full, events
    print("  收到 review 事件 review_id =", review.get("review_id"))
    print("  review 卡片 =", _j(review.get("review"), 600))
    return review, full, events


def stage2(session_id, review_id, approved, query=Q):
    print(f"\n--- 第二阶段（review_id={review_id}, approved={approved}）session={session_id} ---")
    full, events = chat_sse({
        "session_id": session_id, "query": query, "user_memory": {}, "history": [],
        "review_id": review_id, "approved": bool(approved),
    })
    done = _done_payload(events)
    src = done.get("resume_source", "")
    print("  resume_source =", src or "(未返回)")
    print("  最终回答片段：", full[:800].replace("\n", " "))
    return full, events, src


def cmd_run(_args):
    print("=" * 72)
    print("#11 run：a 触发审核 -> b 确认续跑 -> c 取消路径")
    print("=" * 72)
    _print_db_files()

    # a) 第一阶段触发 review
    sid_a = f"int-{int(time.time())}"
    review, full_a, _ = stage1(sid_a)
    _check("a) 收到 review 事件且含 review_id", review is not None and bool(review.get("review_id")))
    if review:
        rid = review["review_id"]
        rv = review.get("review") or {}
        _check("a) review 卡片含起终点/时长",
               bool(rv.get("origin")) and bool(rv.get("destination")) and rv.get("duration_hour") is not None,
               f"origin={rv.get('origin')} destination={rv.get('destination')} duration={rv.get('duration_hour')}")

        # b) approved=true 断点续跑（同进程，应走 interrupt）
        full_b, ev_b, src_b = stage2(sid_a, rid, True)
        review_b = _find_review(ev_b)
        _check("b) 确认后不再推送 review_required", review_b is None)
        _check("b) 返回非空最终答案", len(full_b.strip()) > 20, f"len={len(full_b)}")
        _check("b) 走 interrupt 真中断恢复(resume_source=interrupt)", src_b == "interrupt", f"resume_source={src_b}")

    # c) approved=false 取消路径（新会话，重新触发）
    sid_c = f"int-cancel-{int(time.time())}"
    review_c, _, _ = stage1(sid_c)
    _check("c) 取消用例再次触发 review", review_c is not None)
    if review_c:
        rid_c = review_c["review_id"]
        full_c, ev_c, src_c = stage2(sid_c, rid_c, False)
        _check("c) 取消后不再推送 review_required", _find_review(ev_c) is None)
        _check("c) 取消路径返回非空回答", len(full_c.strip()) > 20, f"len={len(full_c)}")
        _check("c) 取消路径走 interrupt 恢复", src_c == "interrupt", f"resume_source={src_c}")

    _summary()


def cmd_keep_pending(_args):
    print("=" * 72)
    print("#11 keep-pending：仅第一阶段，落盘待审信息供重启恢复")
    print("=" * 72)
    _print_db_files()
    sid = f"int-restart-{int(time.time())}"
    review, full, _ = stage1(sid)
    _check("keep-pending 收到 review 事件", review is not None)
    if not review:
        _summary()
        sys.exit(1)
    payload = {
        "sid": sid, "rid": review["review_id"], "query": Q,
        "review": review.get("review"), "ts": int(time.time()),
    }
    os.makedirs(os.path.dirname(PENDING_FILE), exist_ok=True)
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n待审信息已写入 {PENDING_FILE}")
    print("请在宿主依次执行：")
    print("  & \"~\\AppData\\Local\\Programs\\DockerDesktop\\resources\\bin\\docker.exe\" restart yanji_agent_api")
    print("  等待 healthy 后执行：")
    print(f"  docker exec -w /app yanji_agent_api python /app/demo/test_interrupt.py resume {payload['rid']} {sid} true")
    _summary()


def cmd_resume(args):
    print("=" * 72)
    print(f"#11 resume：重启后恢复 review_id={args.review_id} session={args.session_id} approved={args.approved}")
    print("=" * 72)
    _print_db_files()
    approved = args.approved.lower() in ("true", "1", "yes")

    # 重启后先确认持久化 pending review 仍在
    r = requests.get(f"{BASE}/reviews/pending", params={"session_id": args.session_id}, timeout=30)
    print(f"GET /reviews/pending -> HTTP {r.status_code}")
    body = r.json() if r.status_code == 200 else {}
    pend = body.get("pending", []) if isinstance(body, dict) else []
    hit = next((x for x in pend if x.get("review_id") == args.review_id), None)
    _check("重启后持久化 pending review 仍可查到", hit is not None,
           f"pending_count={len(pend)}" + (f" status={hit.get('status')}" if hit else ""))
    if hit:
        print("  持久化待审片段：", _j(hit, 500))

    full, events, src = stage2(args.session_id, args.review_id, approved)
    _check("resume 后不再推送 review_required", _find_review(events) is None)
    _check("resume 返回非空最终答案", len(full.strip()) > 20, f"len={len(full)}")
    _check("重启后走 interrupt 断点续跑(resume_source=interrupt)", src == "interrupt", f"resume_source={src}")
    _summary()


def _summary():
    print("\n" + "-" * 72)
    print(f"汇总：PASS={PASS_COUNT}  FAIL={FAIL_COUNT}")
    print("-" * 72)
    if FAIL_COUNT:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="#11 interrupt 两阶段 SSE 测试")
    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run")
    p_run.set_defaults(func=cmd_run)

    p_keep = sub.add_parser("keep-pending")
    p_keep.set_defaults(func=cmd_keep_pending)

    p_res = sub.add_parser("resume")
    p_res.add_argument("review_id")
    p_res.add_argument("session_id")
    p_res.add_argument("approved", choices=["true", "false", "True", "False"])
    p_res.set_defaults(func=cmd_resume)

    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        sys.exit(0)
    args.func(args)


if __name__ == "__main__":
    main()
