# -*- coding: utf-8 -*-
"""#22 只读探查：打印现有数据集 schema 与基线哈希。不写任何文件、不改现有文件。"""
import json, hashlib
from pathlib import Path
from collections import Counter

E = Path(r"<project-root>\eval")

def md5(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()

def load(name):
    with open(E / name, encoding="utf-8") as f:
        return json.load(f)

rd = load("eval_dataset.json")
print("=== eval_dataset.json: list n =", len(rd), "===")
print("case0 keys:", list(rd[0].keys()))
print("categories:", dict(Counter(c.get("category") for c in rd)))
print("--- RETRIEVAL ROWS (id|cat|question|entities) ---")
for c in rd:
    ent = c.get("entities", [])
    print(f"{c.get('id')}\t{c.get('category')}\t{c.get('question')}\t{' ; '.join(str(x) for x in ent)}")

cd = load("coref_dataset.json")
print("\n=== coref_dataset.json ===")
print("top keys:", list(cd.keys()))
print("version:", cd.get("version"), "n cases:", len(cd.get("cases", [])))
cc = cd.get("cases", [])
if cc:
    print("case0 keys:", list(cc[0].keys()))
    print("judgment_method:", str(cd.get("judgment_method"))[:300])
    for c in cc:
        hist = c.get("history") or []
        print(f"  {c.get('id')} | {c.get('category')} | trig={c.get('expected_trigger')} | turns={len(hist)} | kw={c.get('expected_keywords')} | q={c.get('query')}")

rv = load("review_dataset.json")
print("\n=== review_dataset.json ===")
print("top keys:", list(rv.keys()) if isinstance(rv, dict) else type(rv))
rc = rv.get("cases") or rv.get("dataset") or []
print("n cases:", len(rc))
if rc:
    print("case0 keys:", list(rc[0].keys()))
    print("case0:", json.dumps(rc[0], ensure_ascii=False)[:700])

print("\n=== result baselines ===")
for n in ["eval_retrieval_compare.json", "eval_coref_compare.json", "eval_review_metrics.json"]:
    p = E / n
    if p.exists():
        print(f"{n}: {p.stat().st_size}B MD5={md5(p)}")
