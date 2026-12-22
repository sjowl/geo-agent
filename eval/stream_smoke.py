# -*- coding: utf-8 -*-
"""真流式 + trace_id + 跨会话记忆 端到端冒烟（容器内运行，纯标准库 urllib）

断言：
  1) /chat 首帧在整轮结束前到达（首字延迟 < 总耗时），且 done 帧 streaming="token"；
  2) citations 帧出现在正文 token 之前；
  3) done 帧带 trace_id，GET /trace/{id} 能取到节点阶段（含 node:answer / llm:answer）；
  4) GET /memory/profile?q=... 能返回画像与相关偏好召回（hits 结构完整）；
  5) /metrics 里出现 app_first_token_seconds_count。

用法（容器内）：python /app/eval/stream_smoke.py
产物：/app/eval/stream_smoke.json（可 docker cp 回宿主）
"""
import json
import os
import time
import urllib.parse
import urllib.request

BASE = os.getenv("API_BASE", "http://127.0.0.1:8000")
OUT = os.getenv("STREAM_SMOKE_OUT", "/app/eval/stream_smoke.json")
QUESTION = os.getenv("SMOKE_QUESTION", "延吉冷面是什么样的？")

checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "pass": bool(ok), "detail": str(detail)[:400]})
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)[:160]) if detail else ""))


def chat_stream(query, session_id="smoke_stream"):
    """逐帧读取 SSE，记录每帧到达时间，返回解析后的帧列表。"""
    body = json.dumps({"session_id": session_id, "query": query}).encode("utf-8")
    req = urllib.request.Request(BASE + "/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    frames = []
    with urllib.request.urlopen(req, timeout=180) as resp:
        buf = ""
        while True:
            chunk = resp.readline()
            if not chunk:
                break
            line = chunk.decode("utf-8", "ignore").strip()
            if line.startswith("data: "):
                payload = line[6:]
                try:
                    data = json.loads(payload)
                except Exception:
                    continue
                data["_t"] = time.perf_counter() - t0
                frames.append(data)
                if data.get("content") == "[DONE]":
                    break
    return frames, time.perf_counter() - t0


def main():
    # ---------- 1) 流式问答 ----------
    frames, total = chat_stream(QUESTION)
    text = "".join(f.get("content", "") for f in frames if f.get("content") not in (None, "[DONE]"))
    tokens = [f for f in frames if f.get("content") not in (None, "[DONE]", "")
              and not f.get("heartbeat")]
    check("chat 返回非空正文", len(text) > 10, "len=%d" % len(text))
    # 帧合并后：正文按 ~12 字/帧推送，帧数随正文长度变化。这里校验"确实是多帧增量推送"，
    # 且每帧平均字数落在合并区间（>1 说明合并生效，<=40 说明没有攒成整段）
    avg_chars = (len(text) / len(tokens)) if tokens else 0
    need_frames = max(1, min(3, len(text) // 12))
    check("正文按 token 帧增量推送（帧数达标 且 3<=每帧均字<=40）",
          len(tokens) >= need_frames and (avg_chars == 0 or 3 <= avg_chars <= 40),
          "frames=%d(need>=%d) avg=%.1f字" % (len(tokens), need_frames, avg_chars))

    first_tok_t = tokens[0]["_t"] if tokens else None
    check("首字早于整轮结束", first_tok_t is not None and first_tok_t < total * 0.8,
          "first=%.2fs total=%.2fs" % (first_tok_t or -1, total))

    cits = [f for f in frames if f.get("citations")]
    check("citations 帧先于正文", bool(cits) and bool(tokens) and cits[0]["_t"] <= tokens[0]["_t"],
          "cite_t=%.2f tok_t=%.2f" % (cits[0]["_t"] if cits else -1, first_tok_t or -1))

    done = [f for f in frames if f.get("content") == "[DONE]"]
    done = done[-1] if done else {}
    check("done 帧 streaming=token", done.get("streaming") == "token",
          "streaming=%s first_token_ms=%s" % (done.get("streaming"), done.get("first_token_ms")))
    trace_id = done.get("trace_id") or ""
    check("done 帧带 trace_id", trace_id.startswith("tr_"), trace_id)
    check("done 帧带首字延迟", isinstance(done.get("first_token_ms"), int)
          and done["first_token_ms"] > 0, done.get("first_token_ms"))

    # ---------- 2) trace 阶段 ----------
    trace = {}
    if trace_id:
        try:
            with urllib.request.urlopen(BASE + "/trace/" + trace_id, timeout=30) as r:
                trace = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            trace = {"error": repr(e)}
    stages = [s.get("name", "") for s in (trace.get("stages") or [])]
    check("trace 可取回且含节点阶段", bool(stages) and any(s.startswith("node:") for s in stages),
          "stages=%d" % len(stages))
    check("trace 含 llm:answer 与 stream:first_token",
          "llm:answer" in stages and "stream:first_token" in stages, ",".join(stages[-6:]))

    # ---------- 3) 跨会话画像 ----------
    url = BASE + "/memory/profile?q=" + urllib.parse.quote(QUESTION)
    prof = {}
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            prof = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        prof = {"error": repr(e)}
    check("memory/profile 可读", isinstance(prof.get("profile"), dict),
          "keys=%s" % list((prof.get("profile") or {}).keys())[:6])
    hits = prof.get("hits") or []
    hit_ok = all(set(("field", "value", "reason", "text")).issubset(h.keys()) for h in hits)
    check("memory 召回条目结构完整", isinstance(hits, list) and hit_ok, "hits=%d" % len(hits))

    # ---------- 4) 指标 ----------
    with urllib.request.urlopen(BASE + "/metrics", timeout=30) as r:
        prom = r.read().decode("utf-8", "ignore")
    check("metrics 记录首字延迟", "app_first_token_seconds_count" in prom, "found" if "app_first_token_seconds_count" in prom else "missing")

    result = {
        "question": QUESTION,
        "all_pass": all(c["pass"] for c in checks),
        "checks": checks,
        "total_seconds": round(total, 3),
        "first_token_seconds": round(first_tok_t, 3) if first_tok_t else None,
        "answer_len": len(text),
        "token_frames": len(tokens),
        "trace_id": trace_id,
        "trace_stages": stages,
        "memory_hits": hits,
    }
    try:
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    except Exception as e:  # noqa: BLE001
        print("写结果失败：", e)
    print("\nALL_PASS=", result["all_pass"])
    return 0 if result["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
