# -*- coding: utf-8 -*-
"""
eval/eval_rag.py —— 两路检索评测：基础检索 vs MultiQuery+RRF

复用 core.rag 里已经加载好的向量库、嵌入模型、基础检索器和 RRF 融合检索器：
  - 基础检索（basic）   ：core.rag.base_retriever      纯向量检索
  - MultiQuery+RRF（rrf）：core.rag.final_retriever    多路查询 + RRF 融合

指标：
  1) 本地实体 Recall@5（不依赖大模型，稳定可跑）：
     对每条问题，取两路 Top5 文档，统计标准答案里的核心实体被命中的比例。
  2) RAGAS ContextRecall（可选，LLM 评判）：
     用 ragas 0.4.4 的 ContextRecall，分别对两路结果打分对比。
  3) #22 新增 RAGAS Faithfulness（忠实度，可选，LLM 评判）：
     在 ContextRecall 基础上，由 eval/_ragas_side.py 同时计算 Faithfulness；
     response 优先取报告自带字段，缺失时由子进程用 core.rag.llm 基于该路
     contexts 生成。ragas 未安装 / 无 key / 网络失败时自动降级为 None，
     不影响本地实体 Recall@5 与报告落盘。

用法（在 geo-agent 根目录 <project-root> 下执行）：
  .venv\\Scripts\\python.exe eval\\eval_rag.py                 # 全量 + RAGAS
  .venv\\Scripts\\python.exe eval\\eval_rag.py --limit 10      # 只测前 10 条（调试）
  .venv\\Scripts\\python.exe eval\\eval_rag.py --skip-ragas    # 只跑本地实体 Recall@5，不调 LLM 评判

#22 新增可选参数（默认值与改造前完全一致，既有调用方式不变）：
  --dataset PATH          评测数据集 JSON，默认 eval/eval_dataset.json
  --ragas-out-dir DIR     _ragas_<side>.json 输出目录，默认 eval/
  --out PATH              报告路径，默认 eval/eval_report.json
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 指定 Chroma 使用 Python SegmentAPI 后端（本机 1.5.9 的 Rust 绑定段错误，已降到 1.4.1）
os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")

# 把项目根目录加入模块搜索路径，保证能 import core.rag
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TOP_K = 5
DATASET_PATH = ROOT / "eval" / "eval_dataset.json"
REPORT_PATH = ROOT / "eval" / "eval_report.json"


def load_dataset(dataset_path=None):
    # #22：支持 --dataset 覆盖默认 eval_dataset.json；不传时与改造前完全一致
    path = Path(dataset_path) if dataset_path else DATASET_PATH
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _norm(text):
    """去掉所有空白，避免因换行/空格导致实体匹配失败。"""
    return re.sub(r"\s+", "", str(text))


def entity_metrics(entities, contexts):
    """返回 (实体召回率, 命中实体数, 实体总数, 命中的实体名列表)。"""
    joined = _norm("".join(contexts))
    hit_ents = [e for e in entities if _norm(e) in joined]
    recall = len(hit_ents) / len(entities) if entities else 0.0
    return recall, len(hit_ents), len(entities), hit_ents


def retrieve_topk(retriever, query, k=TOP_K):
    """调用检索器，返回前 k 条文档文本列表。"""
    docs = retriever.invoke(query)
    top = docs[:k]
    return [d.page_content for d in top]


def summarize(rows, key):
    n = len(rows)
    return {
        "entity_recall@5": round(sum(r[key]["recall"] for r in rows) / n, 4),
        # 样本级命中率：Top5 里至少命中 1 个实体就算召回成功
        "sample_hit_rate@5": round(sum(1 for r in rows if r[key]["hit"] >= 1) / n, 4),
        "avg_hit_entities": round(sum(r[key]["hit"] for r in rows) / n, 3),
    }


def main():
    ap = argparse.ArgumentParser(description="两路检索 Recall@5 / RAGAS 对比评测")
    ap.add_argument("--limit", type=int, default=0, help="只测前 N 条，0 表示全部")
    ap.add_argument("--skip-ragas", action="store_true", help="跳过 RAGAS LLM 评判，只算本地实体 Recall@5")
    ap.add_argument("--out", default=str(REPORT_PATH), help="报告保存路径")
    # #22 新增可选参数（默认值不变，不改变既有调用方式）
    ap.add_argument("--dataset", default=str(DATASET_PATH), help="评测数据集 JSON 路径，默认 eval/eval_dataset.json")
    ap.add_argument("--ragas-out-dir", default=str(ROOT / "eval"), help="RAGAS 子进程结果 _ragas_<side>.json 输出目录，默认 eval/")
    args = ap.parse_args()

    dataset = load_dataset(args.dataset)
    if args.limit and args.limit > 0:
        dataset = dataset[:args.limit]
    print(f"评测样本数：{len(dataset)}，Top-K={TOP_K}，数据集：{args.dataset}")

    # 复用 core.rag 已初始化好的组件（import 时会完成向量库加载）
    from core.rag import llm, embedding, base_retriever, final_retriever

    rows = []
    t0 = time.time()

    for i, item in enumerate(dataset, 1):
        q = item["question"]
        # 两路分别检索，各取 Top5
        basic_ctx = retrieve_topk(base_retriever, q)
        rrf_ctx = retrieve_topk(final_retriever, q)

        b_recall, b_hit, b_total, b_hit_ents = entity_metrics(item["entities"], basic_ctx)
        r_recall, r_hit, r_total, r_hit_ents = entity_metrics(item["entities"], rrf_ctx)

        rows.append({
            "id": item["id"],
            "category": item["category"],
            "question": q,
            "ground_truth": item["ground_truth"],
            "entities": item["entities"],
            "basic": {
                "recall": b_recall, "hit": b_hit, "total": b_total,
                "hit_entities": b_hit_ents, "contexts": basic_ctx,
            },
            "rrf": {
                "recall": r_recall, "hit": r_hit, "total": r_total,
                "hit_entities": r_hit_ents, "contexts": rrf_ctx,
            },
        })
        print(f"[{i}/{len(dataset)}] basic={b_recall:.2f}  rrf={r_recall:.2f}  {q}")

    basic_sum = summarize(rows, "basic")
    rrf_sum = summarize(rows, "rrf")

    delta = round(rrf_sum["entity_recall@5"] - basic_sum["entity_recall@5"], 4)
    if basic_sum["entity_recall@5"] > 0:
        improvement = round(
            (rrf_sum["entity_recall@5"] - basic_sum["entity_recall@5"])
            / basic_sum["entity_recall@5"] * 100, 1
        )
    else:
        improvement = None

    report = {
        "top_k": TOP_K,
        "n_samples": len(rows),
        # #22：记录本次实际使用的数据集路径，便于复现（默认值与改造前一致）
        "dataset_path": str(Path(args.dataset).resolve()),
        "basic": basic_sum,
        "rrf": rrf_sum,
        "delta_entity_recall@5": delta,
        "relative_improvement_pct": improvement,
        "ragas_context_recall": None,
        # #22：顶层 Faithfulness 汇总（旧字段 ragas_context_recall 保留不动）
        "ragas_faithfulness": None,
        "rows": rows,
    }

    # ---------- 可选：RAGAS ContextRecall（LLM 评判，子进程隔离事件循环）----------
    import subprocess

    if not args.skip_ragas:
        # 先把含 rows 的报告落盘，供子进程读取
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        # #22：side_out 目录可由 --ragas-out-dir 覆盖，默认仍为 ROOT/eval（与改造前一致）
        ragas_out_dir = Path(args.ragas_out_dir)
        ragas_out_dir.mkdir(parents=True, exist_ok=True)
        ragas_result = {}
        for side in ("basic", "rrf"):
            side_out = str(ragas_out_dir / f"_ragas_{side}.json")
            # #22：side 脚本优先取与本文件同目录（兼容容器 /app/eval_bench 非标准布局），
            # 回退到改造前的 ROOT/eval 路径；宿主标准布局下两者等价
            side_script = Path(__file__).resolve().parent / "_ragas_side.py"
            if not side_script.exists():
                side_script = ROOT / "eval" / "_ragas_side.py"
            cmd = [
                sys.executable,
                str(side_script),
                "--side", side,
                "--report", str(args.out),
                "--out", side_out,
            ]
            print(f"\n[RAGAS] 计算 {side} 路 ContextRecall + Faithfulness ...")
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
            if proc.returncode == 0 and os.path.exists(side_out):
                with open(side_out, encoding="utf-8") as f:
                    side_json = json.load(f)
                # #22：兼容新版 side JSON（dict，含 context_recall/faithfulness）
                # 与旧版（仅 context_recall 数值）
                if isinstance(side_json, dict) and "context_recall" in side_json:
                    ragas_result[side] = {
                        "context_recall": side_json.get("context_recall"),
                        "faithfulness": side_json.get("faithfulness"),
                        "n_context_recall": side_json.get("n_context_recall"),
                        "n_faithfulness": side_json.get("n_faithfulness"),
                        "faithfulness_available": side_json.get("faithfulness_available"),
                        "response_source_counts": side_json.get("response_source_counts"),
                        "context_recall_error": side_json.get("context_recall_error"),
                        "faithfulness_error": side_json.get("faithfulness_error"),
                        "ragas_version": side_json.get("ragas_version"),
                    }
                else:
                    # 旧格式兜底：side_json 直接是数值或不含字段
                    ragas_result[side] = {
                        "context_recall": side_json if not isinstance(side_json, dict) else None,
                        "faithfulness": None,
                    }
            else:
                tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                err = tail[-1] if tail else "unknown error"
                ragas_result[side] = {"error": err}
                print(f"[RAGAS] {side} 失败：{err}")
        report["ragas_context_recall"] = ragas_result
        # #22：顶层额外汇总 Faithfulness，便于直接读取（旧字段 ragas_context_recall 保留）
        report["ragas_faithfulness"] = {
            side: (v.get("faithfulness") if isinstance(v, dict) else None)
            for side, v in ragas_result.items()
        }
    else:
        print("\n[RAGAS] 已按 --skip-ragas 跳过")

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    # ---------- 控制台汇总 ----------
    print("\n========== 对比结果 ==========")
    print(f"基础检索       实体 Recall@5 = {basic_sum['entity_recall@5']:.4f}  样本命中率 = {basic_sum['sample_hit_rate@5']:.4f}")
    print(f"MultiQuery+RRF 实体 Recall@5 = {rrf_sum['entity_recall@5']:.4f}  样本命中率 = {rrf_sum['sample_hit_rate@5']:.4f}")
    print(f"提升（绝对值）= {delta:+.4f}，相对提升 = {improvement}%")

    rc = report.get("ragas_context_recall")
    if isinstance(rc, dict):
        # #22：适配新版 dict（含 context_recall/faithfulness），同时兼容旧版数值
        for side in ("basic", "rrf"):
            v = rc.get(side)
            if isinstance(v, dict):
                cr = v.get("context_recall")
                fa = v.get("faithfulness")
                cr_s = f"{cr:.4f}" if isinstance(cr, (int, float)) else str(cr)
                fa_s = f"{fa:.4f}" if isinstance(fa, (int, float)) else str(fa)
                print(f"RAGAS {side}：ContextRecall={cr_s}，Faithfulness={fa_s}（n_fa={v.get('n_faithfulness')}）")
            else:
                print(f"RAGAS {side}：{v}")

    print(f"\n报告已保存：{args.out}，总耗时 {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
