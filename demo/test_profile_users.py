# -*- coding: utf-8 -*-
"""#P1 多用户画像隔离验证（走 HTTP，真实链路）。

步骤：
  1) 用户 alice（X-User-ID: alice）说"我不吃香菜，还带着老人" → 画像落 alice；
  2) 用户 bob（X-User-ID: bob）问同样的话题但不提忌口 → bob 画像必须为空；
  3) alice 换个问题问"带家人吃点啥" → 召回里有"香菜"；
  4) 重置 alice → alice 空、bob 仍是空；默认用户 default 不受影响。

用法：python /app/demo/test_profile_users.py run --base http://api:8000
"""
import argparse
import json
import sys
import time
import urllib.request


def _headers(uid):
    h = {"Content-Type": "application/json"}
    if uid:
        h["X-User-ID"] = uid
    return h


def _chat(base, uid, query, session_id):
    body = {"session_id": session_id, "query": query, "user_memory": {}, "history": []}
    req = urllib.request.Request(base.rstrip("/") + "/chat",
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers=_headers(uid))
    text = []
    with urllib.request.urlopen(req, timeout=240) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data: "):
                continue
            data = json.loads(line[6:])
            if data.get("content") == "[DONE]":
                break
            if data.get("content"):
                text.append(data["content"])
    return "".join(text)


def _profile(base, uid, q=""):
    url = base.rstrip("/") + "/memory/profile" + (("?q=" + urllib.parse.quote(q)) if q else "")
    req = urllib.request.Request(url, headers=_headers(uid))
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _reset(base, uid):
    req = urllib.request.Request(base.rstrip("/") + "/memory/profile/reset",
                                 data=b"{}", headers=_headers(uid), method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run"])
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.base
    ts = int(time.time())
    out = []

    # 三个用户都先清空，保证结论不依赖上轮残留（default 会连 memory.json 一起清）
    _reset(base, "alice"), _reset(base, "bob"), _reset(base, "")

    print("① alice 说：我不吃香菜，还带着老人，推荐点延吉美食")
    _chat(base, "alice", "我不吃香菜，还带着老人，推荐点延吉美食", "pu-a-%d" % ts)
    pa = _profile(base, "alice")
    foods = ((pa.get("profile") or {}).get("preference") or {}).get("dislike_food") or []
    out.append(("a) alice 画像写入忌口", "香菜" in foods, "dislike_food=%s" % foods))

    print("② bob 问同类问题（不提忌口）")
    _chat(base, "bob", "推荐点延吉美食", "pu-b-%d" % ts)
    pb = _profile(base, "bob")
    bfoods = ((pb.get("profile") or {}).get("preference") or {}).get("dislike_food") or []
    out.append(("b) bob 画像不含 alice 的忌口", "香菜" not in bfoods,
                "bob.dislike_food=%s user_id=%s" % (bfoods, pb.get("user_id"))))

    print("③ alice 换问题：带家人吃点啥（看召回）")
    pa2 = _profile(base, "alice", q="带家人吃点啥")
    hit_text = " ".join(h.get("text", "") for h in (pa2.get("hits") or []))
    out.append(("c) alice 召回命中忌口", "香菜" in hit_text, "hits=%d" % len(pa2.get("hits") or [])))

    print("④ 默认用户（无请求头）不受影响")
    pd = _profile(base, "")
    dfoods = ((pd.get("profile") or {}).get("preference") or {}).get("dislike_food") or []
    out.append(("d) default 用户画像独立", "香菜" not in dfoods,
                "default.dislike_food=%s user_id=%s" % (dfoods, pd.get("user_id"))))

    _reset(base, "alice")
    pa3 = _profile(base, "alice")
    out.append(("e) 重置 alice 生效", not (pa3.get("profile") or {}),
                "alice.profile=%s" % (pa3.get("profile") or {})))

    print("\n" + "-" * 72)
    for name, ok, detail in out:
        print(("[PASS] " if ok else "[FAIL] ") + name + " | " + detail)
    passed = sum(1 for _, ok, _ in out if ok)
    print("-" * 72)
    print("汇总：PASS=%d  FAIL=%d" % (passed, len(out) - passed))
    return 0 if passed == len(out) else 1


if __name__ == "__main__":
    import urllib.parse  # noqa: E402  (延迟导入避免顶部顺序噪音)
    sys.exit(main())
