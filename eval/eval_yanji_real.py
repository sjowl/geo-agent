# -*- coding: utf-8 -*-
"""
eval/eval_yanji_real.py
=======================
延吉真实数据评测集的轻量评测入口。

目标：
1. 复用 eval_rag.py 的本地实体 Recall@5 思路，对 yanji_real_dataset.json 跑基础检索 / RRF 检索。
2. 额外统计：
   - 分类别 Recall@5（fact / poi / plan / constraint / stats）
   - 高德 POI 题的真实数据覆盖率（amap_status=ok）
   - 期望工具字段覆盖率（expected_tools，仅统计，不调用 Agent）
   - 约束题字段完整率（constraints）
3. 不修改原 eval_dataset.json / eval_rag.py；报告单独写到 eval/yanji_real_report.json。

用法（<project-root> 根目录）：
  .venv\\Scripts\\python.exe eval\\eval_yanji_real.py --skip-ragas
  .venv\\Scripts\\python.exe eval\\eval_yanji_real.py --limit 10 --skip-ragas
  .venv\\Scripts\\python.exe eval\\eval_yanji_real.py --no-retrieval

说明：
- --no-retrieval 只做数据集结构/来源/POI 完整性校验，不加载 Chroma/模型，适合先检查 JSON。
- 完整检索评测需要 core.rag 能正常加载向量库和本地 BGE 模型。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 允许通过环境变量重定向默认输入/报告路径，避免受限环境下无法写入 eval 目录。
DATASET_PATH = Path(os.getenv("YANJI_DATASET_OUT", str(ROOT / "eval" / "yanji_real_dataset.json")))
REPORT_PATH = Path(os.getenv("YANJI_REPORT_OUT", str(ROOT / "eval" / "yanji_real_report.json")))
TOP_K = 5


def norm(text: object) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def load_dataset(path: Path = DATASET_PATH) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list) or not data:
        raise ValueError(f"数据集为空或格式错误：{path}")
    return data


def entity_metrics(entities: list[str], contexts: list[str]) -> tuple[float, int, int, list[str]]:
    joined = norm("".join(contexts))
    hit = [e for e in entities if norm(e) in joined]
    recall = len(hit) / len(entities) if entities else 0.0
    return recall, len(hit), len(entities), hit


def summarize_rows(rows: list[dict], side: str) -> dict:
    n = len(rows)
    if n == 0:
        return {"entity_recall@5": 0.0, "sample_hit_rate@5": 0.0, "avg_hit_entities": 0.0}
    return {
        "entity_recall@5": round(sum(r[side]["recall"] for r in rows) / n, 4),
        "sample_hit_rate@5": round(sum(1 for r in rows if r[side]["hit"] >= 1) / n, 4),
        "avg_hit_entities": round(sum(r[side]["hit"] for r in rows) / n, 3),
    }


def summarize_by_category(rows: list[dict], side: str) -> dict[str, dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r.get("category", "unknown")].append(r)
    result = {}
    for cat, items in groups.items():
        result[cat] = summarize_rows(items, side)
        result[cat]["n"] = len(items)
    return result


def structure_check(dataset: list[dict]) -> dict:
    total = len(dataset)
    cat_cnt = Counter(r.get("category", "unknown") for r in dataset)
    source_missing = [r["id"] for r in dataset if not r.get("source_url")]
    entity_missing = [r["id"] for r in dataset if not isinstance(r.get("entities"), list) or not r.get("entities")]
    tool_expected = [r["id"] for r in dataset if r.get("expected_tools")]
    constraint_rows = [r for r in dataset if r.get("category") in {"plan", "constraint"}]
    constraint_ok = [r["id"] for r in constraint_rows if isinstance(r.get("constraints"), dict) and r["constraints"]]

    poi_rows = [r for r in dataset if r.get("category") == "poi"]
    poi_ok = [r["id"] for r in poi_rows if r.get("amap_status") == "ok" and (r.get("amap_poi") or {}).get("location")]
    poi_pending = [r["id"] for r in poi_rows if r.get("amap_status") != "ok"]

    return {
        "n_samples": total,
        "category_counts": dict(cat_cnt),
        "source_url_missing": source_missing,
        "entities_missing": entity_missing,
        "expected_tools_count": len(tool_expected),
        "expected_tools_ids": tool_expected,
        "constraint_rows": len(constraint_rows),
        "constraint_fields_ok": len(constraint_ok),
        "constraint_fields_missing": [r["id"] for r in constraint_rows if r["id"] not in constraint_ok],
        "poi_rows": len(poi_rows),
        "poi_real_data_ok": len(poi_ok),
        "poi_real_data_ok_ids": poi_ok,
        "poi_pending_ids": poi_pending,
    }


def run_retrieval(dataset: list[dict]) -> list[dict]:
    # 延迟导入，--no-retrieval 时不需要加载模型和向量库
    chroma_override = os.getenv("YANJI_CHROMA_DB", "").strip()
    if chroma_override:
        print(f"🗄️ 本次评测使用 YANJI_CHROMA_DB 覆盖库：{chroma_override}")
    else:
        print("🗄️ 未设置 YANJI_CHROMA_DB，使用 core.rag 默认生产库。")
    from core.rag import base_retriever, final_retriever

    rows = []
    t0 = time.time()
    for i, item in enumerate(dataset, 1):
        q = item["question"]
        basic_docs = base_retriever.invoke(q)[:TOP_K]
        rrf_docs = final_retriever.invoke(q)[:TOP_K]
        basic_ctx = [d.page_content for d in basic_docs]
        rrf_ctx = [d.page_content for d in rrf_docs]

        b_recall, b_hit, b_total, b_ents = entity_metrics(item.get("entities", []), basic_ctx)
        r_recall, r_hit, r_total, r_ents = entity_metrics(item.get("entities", []), rrf_ctx)

        rows.append({
            "id": item["id"],
            "category": item.get("category"),
            "question": q,
            "ground_truth": item.get("ground_truth"),
            "entities": item.get("entities", []),
            "expected_tools": item.get("expected_tools", []),
            "constraints": item.get("constraints", {}),
            "source_url": item.get("source_url"),
            "amap_status": item.get("amap_status"),
            "basic": {
                "recall": b_recall, "hit": b_hit, "total": b_total,
                "hit_entities": b_ents, "contexts": basic_ctx,
            },
            "rrf": {
                "recall": r_recall, "hit": r_hit, "total": r_total,
                "hit_entities": r_ents, "contexts": rrf_ctx,
            },
        })
        print(f"[{i}/{len(dataset)}] basic={b_recall:.2f} rrf={r_recall:.2f} {q}")
    print(f"检索耗时 {time.time() - t0:.1f}s")
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description="延吉真实数据评测集：结构校验 + 可选 Recall@5")
    ap.add_argument("--dataset", default=str(DATASET_PATH), help="评测集 JSON 路径")
    ap.add_argument("--out", default=str(REPORT_PATH), help="报告输出路径")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 条，0 表示全部")
    ap.add_argument("--no-retrieval", action="store_true", help="只做结构/来源/POI 完整性校验")
    ap.add_argument("--skip-ragas", action="store_true", help="兼容 eval_rag.py 参数；本脚本默认不跑 RAGAS")
    args = ap.parse_args()

    dataset = load_dataset(Path(args.dataset))
    if args.limit and args.limit > 0:
        dataset = dataset[:args.limit]

    structure = structure_check(dataset)
    report: dict = {
        "dataset_path": args.dataset,
        "top_k": TOP_K,
        "structure": structure,
        "retrieval": None,
    }

    if not args.no_retrieval:
        rows = run_retrieval(dataset)
        report["retrieval"] = {
            "basic": summarize_rows(rows, "basic"),
            "rrf": summarize_rows(rows, "rrf"),
            "basic_by_category": summarize_by_category(rows, "basic"),
            "rrf_by_category": summarize_by_category(rows, "rrf"),
            "delta_entity_recall@5": round(
                summarize_rows(rows, "rrf")["entity_recall@5"] - summarize_rows(rows, "basic")["entity_recall@5"], 4
            ),
            "rows": rows,
        }
        print("\n========== 真实数据集 Recall@5 ==========")
        print("basic:", json.dumps(report["retrieval"]["basic"], ensure_ascii=False))
        print("rrf  :", json.dumps(report["retrieval"]["rrf"], ensure_ascii=False))
        print("分类统计：")
        for cat, stat in report["retrieval"]["rrf_by_category"].items():
            print(f"  {cat}: {json.dumps(stat, ensure_ascii=False)}")
    else:
        print("已跳过检索，仅输出结构校验。")

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n========== 结构校验 ==========")
    print(json.dumps(structure, ensure_ascii=False, indent=2))
    print(f"\n报告已保存：{args.out}")


if __name__ == "__main__":
    main()
