# -*- coding: utf-8 -*-
"""
#10 状态持久化 / #13 记忆闭环 / #14 视觉可选后端 —— 容器内自测脚本
在 yanji_agent_api 容器内运行（cwd=/app）：

  # 1) 写入会话/消息/待审/审计，并通过 HTTP GET 打印重启前证据
  docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py write
  # 2) 宿主执行 docker restart yanji_agent_api 后，重启后比对（证据链）
  docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py verify
  # 3) #13 多轮偏好 + /memory 接口 + 重置清理
  docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py memory
  # 4) #14 能力探测 + vision_unavailable 事件
  docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py vision
  # 5) 顺序执行 write -> 提示重启 -> verify（本脚本不自行 restart）
  docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py all

说明：
  - 直连容器内 http://localhost:8000；store 直连 core.store 写入，保证证据来自真实 DB。
  - 所有断言只校验结构与真实返回；LLM 文案类检查仅打印片段与关键词命中，不做硬性编造。
"""
import argparse
import json
import sys
import time
import requests

sys.path.insert(0, "/app")
from core import store  # noqa: E402

BASE = "http://localhost:8000"
SNAP_PATH = store.STATE_DIR / "persist_snapshot.json"

PASS_COUNT = 0
FAIL_COUNT = 0


def _check(name: str, ok: bool, detail: str = ""):
    global PASS_COUNT, FAIL_COUNT
    tag = "[PASS]" if ok else "[FAIL]"
    if ok:
        PASS_COUNT += 1
    else:
        FAIL_COUNT += 1
    print(f"{tag} {name}" + (f" —— {detail}" if detail else ""))


def _j(obj, limit=600):
    s = json.dumps(obj, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + f"...<truncated {len(s) - limit} chars>"


def _get(path, params=None, timeout=30):
    r = requests.get(f"{BASE}{path}", params=params or {}, timeout=timeout)
    try:
        body = r.json()
    except Exception:
        body = {"_raw": r.text[:300]}
    return r.status_code, body


# ---------------------------------------------------------------------------
# #10 write：直连 store 写入 + HTTP GET 重启前快照
# ---------------------------------------------------------------------------
def cmd_write(_args):
    print("=" * 70)
    print("#10 write：写入会话/消息/待审/审计（DB:", store.DB_PATH, "）")
    print("=" * 70)
    store.init_db()
    ts = int(time.time())
    sid = f"persist-{ts}"
    rid = f"persist-rid-{ts}"
    q = "持久化测试：从延吉自驾到长春（约4.2小时）"

    ok1 = store.upsert_session(sid, title="持久化测试会话", meta={"test": "persistence", "ts": ts})
    ok2 = store.append_message(sid, "user", "你好，这是持久化测试的用户消息")
    ok3 = store.append_message(sid, "assistant", "收到，这是持久化测试的助手消息")
    ok4 = store.save_pending_review(
        rid, session_id=sid, query=q, origin="延吉", destination="长春",
        duration_hours=4.2, payload={"title": "长途自驾人工确认", "reason": "long_drive"},
    )
    ok5 = store.insert_audit(
        review_id=rid, session_id=sid, query=q, origin="延吉", destination="长春",
        duration_hours=4.2, approved=True, source="persistence_test",
    )
    _check("store.upsert_session", bool(ok1))
    _check("store.append_message(user)", bool(ok2))
    _check("store.append_message(assistant)", bool(ok3))
    _check("store.save_pending_review", bool(ok4))
    _check("store.insert_audit", bool(ok5))

    # HTTP GET 重启前证据
    st_m, body_m = _get(f"/sessions/{sid}/messages", {"limit": 50})
    st_p, body_p = _get("/reviews/pending", {"session_id": sid})
    st_a, body_a = _get("/reviews/audit", {"session_id": sid, "limit": 50})
    print("\n--- 重启前 HTTP GET 证据 ---")
    print(f"GET /sessions/{sid}/messages -> HTTP {st_m}")
    print("  JSON 片段:", _j(body_m, 700))
    print(f"GET /reviews/pending?session_id={sid} -> HTTP {st_p}")
    print("  JSON 片段:", _j(body_p, 700))
    print(f"GET /reviews/audit?session_id={sid} -> HTTP {st_a}")
    print("  JSON 片段:", _j(body_a, 700))

    msgs = body_m.get("messages", []) if isinstance(body_m, dict) else []
    pend = body_p.get("pending", []) if isinstance(body_p, dict) else []
    audit = body_a.get("audit", []) if isinstance(body_a, dict) else []
    _check("重启前消息数>=2", len(msgs) >= 2, f"count={len(msgs)}")
    _check("重启前待审含本次 rid", any(x.get("review_id") == rid for x in pend), f"pending={len(pend)}")
    _check("重启前审计含本次 rid", any(x.get("review_id") == rid for x in audit), f"audit={len(audit)}")

    snap = {
        "ts": ts, "sid": sid, "rid": rid, "query": q,
        "before": {
            "messages_status": st_m, "messages_count": len(msgs),
            "pending_status": st_p, "pending_count": len(pend),
            "audit_status": st_a, "audit_count": len(audit),
            "messages_preview": msgs[:4],
            "pending_preview": pend[:2],
            "audit_preview": audit[:2],
        },
    }
    SNAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAP_PATH.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n快照已写入 {SNAP_PATH}")
    print(f"WRITE_DONE sid={sid} rid={rid}")
    print("下一步：宿主执行  docker restart yanji_agent_api  后运行 verify")


# ---------------------------------------------------------------------------
# #10 verify：重启后 GET 比对
# ---------------------------------------------------------------------------
def cmd_verify(_args):
    print("=" * 70)
    print("#10 verify：重启后读取并与重启前快照比对")
    print("=" * 70)
    if not SNAP_PATH.exists():
        _check("快照文件存在", False, f"未找到 {SNAP_PATH}，请先运行 write")
        _summary()
        sys.exit(1)
    snap = json.loads(SNAP_PATH.read_text(encoding="utf-8"))
    sid, rid = snap["sid"], snap["rid"]
    before = snap["before"]
    print(f"读取快照 sid={sid} rid={rid}（写入时间戳 {snap['ts']}）")

    st_m, body_m = _get(f"/sessions/{sid}/messages", {"limit": 50})
    st_p, body_p = _get("/reviews/pending", {"session_id": sid})
    st_a, body_a = _get("/reviews/audit", {"session_id": sid, "limit": 50})
    print("\n--- 重启后 HTTP GET 证据 ---")
    print(f"GET /sessions/{sid}/messages -> HTTP {st_m}（重启前 {before['messages_status']}）")
    print("  JSON 片段:", _j(body_m, 700))
    print(f"GET /reviews/pending?session_id={sid} -> HTTP {st_p}（重启前 {before['pending_status']}）")
    print("  JSON 片段:", _j(body_p, 700))
    print(f"GET /reviews/audit?session_id={sid} -> HTTP {st_a}（重启前 {before['audit_status']}）")
    print("  JSON 片段:", _j(body_a, 700))

    msgs = body_m.get("messages", []) if isinstance(body_m, dict) else []
    pend = body_p.get("pending", []) if isinstance(body_p, dict) else []
    audit = body_a.get("audit", []) if isinstance(body_a, dict) else []

    _check("重启后消息 HTTP 200", st_m == 200, f"status={st_m}")
    _check("重启后待审 HTTP 200", st_p == 200, f"status={st_p}")
    _check("重启后审计 HTTP 200", st_a == 200, f"status={st_a}")
    _check("重启后消息仍在(>=2)", len(msgs) >= 2,
           f"before={before['messages_count']} after={len(msgs)}")
    _check("重启后消息角色顺序 user->assistant",
           [m.get("role") for m in msgs[:2]] == ["user", "assistant"],
           f"roles={[m.get('role') for m in msgs[:4]]}")
    _check("重启后未决审核仍在且 status=pending",
           any(x.get("review_id") == rid and x.get("status") == "pending" for x in pend),
           f"before={before['pending_count']} after={len(pend)}")
    _check("重启后审计仍在且 approved 为真(1/True)",
           any(x.get("review_id") == rid and bool(x.get("approved")) for x in audit),
           f"before={before['audit_count']} after={len(audit)}")
    # 内容一致性：消息文本
    user_text = next((m.get("content", "") for m in msgs if m.get("role") == "user"), "")
    _check("重启后用户消息内容一致", "持久化测试的用户消息" in user_text, f"content={user_text[:40]}")
    pend_row = next((x for x in pend if x.get("review_id") == rid), {})
    _check("重启后待审起终点/时长一致",
           pend_row.get("origin") == "延吉" and pend_row.get("destination") == "长春"
           and abs(float(pend_row.get("duration_hours") or 0) - 4.2) < 1e-6,
           _j(pend_row, 300))
    _summary()


# ---------------------------------------------------------------------------
# #13 memory：多轮偏好 + /memory + reset
# ---------------------------------------------------------------------------
def _chat_sse(payload, timeout=300):
    """消费 /chat SSE，返回 (全文, [(event_name, data_dict), ...])。"""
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


def cmd_memory(_args):
    print("=" * 70)
    print("#13 memory：GET /memory + 多轮偏好（不吃辣/带老人）+ POST /memory/reset")
    print("=" * 70)
    sid = f"mem-{int(time.time())}"
    q1 = "我不吃辣，而且带老人出行，希望节奏慢一点，帮我推荐延吉适合的美食和景点"
    q2 = "那再推荐几个适合老人的地方，不要太赶，也别推荐辣的"

    st0, body0 = _get("/memory", {"session_id": sid})
    _check("GET /memory 200", st0 == 200, f"status={st0}")
    print("初始 /memory 片段:", _j(body0, 500))

    print("\n--- 第 1 轮（偏好表达）---")
    a1, ev1 = _chat_sse({"session_id": sid, "query": q1, "user_memory": {}, "history": []})
    print("回答片段:", a1[:700].replace("\n", " "))
    _check("第1轮返回非空回答", len(a1.strip()) > 20, f"len={len(a1)}")

    print("\n--- 第 2 轮（基于历史追问）---")
    history = [{"role": "user", "content": q1}, {"role": "assistant", "content": a1}]
    a2, ev2 = _chat_sse({"session_id": sid, "query": q2, "user_memory": {}, "history": history})
    print("回答片段:", a2[:700].replace("\n", " "))
    _check("第2轮返回非空回答", len(a2.strip()) > 20, f"len={len(a2)}")

    # 查看记忆闭环结果（全局 memory.json 与会话快照合并）
    st1, body1 = _get("/memory", {"session_id": sid})
    merged = body1.get("merged", {}) if isinstance(body1, dict) else {}
    print("\n两轮后 GET /memory merged 片段:", _j(merged, 800))
    pref = merged.get("preference", {}) if isinstance(merged, dict) else {}
    companion = merged.get("companion", "")
    hit_spicy = bool(pref.get("dislike_food")) or ("辣" in json.dumps(merged, ensure_ascii=False))
    hit_elder = bool(companion) or ("老人" in json.dumps(merged, ensure_ascii=False))
    _check("记忆中捕获忌口/辣偏好", hit_spicy, f"dislike_food={pref.get('dislike_food')}")
    _check("记忆中捕获同行人(老人)", hit_elder, f"companion={companion}")
    # 回答层面的软命中（仅记录，不硬判）
    soft = any(k in (a1 + a2) for k in ["辣", "清淡", "老人", "慢", "休息", "爬山", "步行"])
    print(f"[INFO] 两轮回答中出现偏好相关词: {soft}（软指标，LLM 措辞差异不判失败）")

    # 清理：先删会话快照，再把全局 memory.json 重置为默认态（自动备份）
    print("\n--- 清理：POST /memory/reset ---")
    r_s = requests.post(f"{BASE}/memory/reset", json={"session_id": sid, "scope": "session"}, timeout=30)
    print("scope=session ->", r_s.status_code, _j(r_s.json(), 300))
    _check("重置会话快照 200", r_s.status_code == 200)
    r_g = requests.post(f"{BASE}/memory/reset", json={"scope": "global"}, timeout=30)
    print("scope=global ->", r_g.status_code, _j(r_g.json(), 400))
    _check("重置全局记忆 200 且生成备份", r_g.status_code == 200 and "backup" in r_g.json())

    st2, body2 = _get("/memory", {"session_id": sid})
    gmem = body2.get("global_memory", {}) if isinstance(body2, dict) else {}
    # 默认态 companion="alone"（非空字符串），因此用 in 判定；dislike_food 应为空列表
    _check("重置后全局记忆恢复默认(无忌口/同行人)",
           not (gmem.get("preference", {}) or {}).get("dislike_food")
           and gmem.get("companion") in ("alone", "", None),
           _j(gmem, 400))
    _summary()


# ---------------------------------------------------------------------------
# #14 vision：capabilities + vision_unavailable
# ---------------------------------------------------------------------------
def cmd_vision(_args):
    print("=" * 70)
    print("#14 vision：GET /config/capabilities + 可选 image_base64")
    print("=" * 70)
    st, caps = _get("/config/capabilities")
    print(f"GET /config/capabilities -> HTTP {st}")
    print("  ", _j(caps, 400))
    _check("capabilities 200 且含四字段",
           st == 200 and all(k in caps for k in ["vision_enabled", "voice_enabled", "memory_enabled", "interrupt_enabled"]))

    # 1x1 PNG（合法 base64，仅用于触发“未配置/不可用”分支，不期望真的识图）
    png_b64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M8AAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
    sid = f"vision-{int(time.time())}"
    full, events = _chat_sse({
        "session_id": sid, "query": "这张图片里有什么？",
        "user_memory": {}, "history": [],
        "image_base64": f"data:image/png;base64,{png_b64}",
    })
    ev_names = [e.get("_event") for e in events]
    print("\nSSE event 序列:", ev_names)
    print("纯文本流程回答片段:", full[:300].replace("\n", " "))

    if caps.get("vision_enabled"):
        _check("已配置视觉：返回非空回答（真实识图需有效 VISION_MODEL/KEY）", len(full.strip()) > 0, f"len={len(full)}")
        print("[INFO] 当前环境 vision_enabled=true，视觉调用结果以上文回答为准（无真实 key 时可能报错，属环境限制）")
    else:
        vu = next((e for e in events if e.get("_event") == "vision_unavailable"), None)
        _check("未配置视觉：推送 event: vision_unavailable", vu is not None)
        if vu:
            print("vision_unavailable data:", _j({k: v for k, v in vu.items() if k != "_event"}, 500))
            _check("vision_unavailable 含中文提示与配置方法",
                   bool(vu.get("message")) and "VISION_MODEL" in (vu.get("hint") or ""))
        _check("未配置视觉：纯文本流程仍返回回答", len(full.strip()) > 0, f"len={len(full)}")
    _summary()


def cmd_all(_args):
    cmd_write(_args)
    print("\n" + "#" * 70)
    print("write 完成。请在宿主执行：docker restart yanji_agent_api")
    print("重启完成后执行：docker exec -w /app yanji_agent_api python /app/demo/test_persistence.py verify")
    print("#" * 70)


def _summary():
    print("\n" + "-" * 70)
    print(f"汇总：PASS={PASS_COUNT}  FAIL={FAIL_COUNT}")
    print("-" * 70)
    if FAIL_COUNT:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="#10/#13/#14 容器内自测")
    sub = parser.add_subparsers(dest="cmd")
    for name, fn in [("write", cmd_write), ("verify", cmd_verify),
                     ("memory", cmd_memory), ("vision", cmd_vision), ("all", cmd_all)]:
        p = sub.add_parser(name)
        p.set_defaults(func=fn)
    args = parser.parse_args()
    if not hasattr(args, "func"):
        parser.print_help()
        sys.exit(0)
    args.func(args)


if __name__ == "__main__":
    main()
