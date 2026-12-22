# -*- coding: utf-8 -*-
"""#17 回归报告辅助：汇总新旧 JSON 关键指标与 MD5（只读，不修改任何结果文件）。"""
import json, hashlib, os

base = r"<project-root>\eval"
files = {
    "coref_new": "eval_coref_compare.json",
    "coref_old": "eval_coref_compare_pre_regression_20261217-124544.json",
    "retr_new": "eval_retrieval_compare.json",
    "retr_old": "eval_retrieval_compare_pre_regression_20261217-124544.json",
    "review": "eval_review_metrics.json",
}
for k, f in files.items():
    p = os.path.join(base, f)
    raw = open(p, "rb").read()
    md5 = hashlib.md5(raw).hexdigest().upper()
    j = json.loads(raw.decode("utf-8"))
    print("==", k, "|", f, "|", len(raw), "B | MD5", md5)
    if "coref" in k:
        a = j.get("aggregate", {})
        print(json.dumps({kk: a.get(kk) for kk in ("n_total", "trigger", "positive", "negative", "latency")}, ensure_ascii=False))
    elif "retr" in k:
        a = j.get("aggregate", {})
        out = {kk: a.get(kk) for kk in ("basic", "rrf", "delta", "multiquery")}
        print(json.dumps(out, ensure_ascii=False)[:2200])
    else:
        print("top_keys:", list(j.keys()))
        for tk in ("summary", "aggregate", "metrics", "overall"):
            if tk in j:
                print(tk, "=", json.dumps(j[tk], ensure_ascii=False)[:900])
