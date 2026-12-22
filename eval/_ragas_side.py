# -*- coding: utf-8 -*-
"""
_ragas_side.py —— 单路 RAGAS 评估子进程（ContextRecall + Faithfulness）。
由 eval_rag.py 分别用独立子进程调用 basic / rrf 两路，避免同进程复用已关闭的事件循环。

用法（一般不直接手动跑，由主脚本调用）：
  python _ragas_side.py --side basic --report eval_report.json --out ragas_basic.json

# =====================================================================
# #22 评测泛化改造（2026-12-17）：
#   1) 在原有 ContextRecall 基础上新增 Faithfulness（忠实度）。
#   2) Faithfulness 需要 response 字段：优先取 report rows 自带的
#      response/answer/final_answer；若缺失，则用 core.rag.llm 基于该路
#      retrieved_contexts 生成一份“仅依据资料”的答案，并在结果里记录
#      response_source_counts（report_field / generated_by_side_llm /
#      generation_failed），便于审计分数来源。
#   3) ContextRecall 仍按全量 rows 评估，口径与改造前完全一致；
#      Faithfulness 仅对“存在非空 response”的样本子集评估，二者独立
#      try/except，任一指标失败都不会拖垮另一个，且始终写出结构化 JSON。
#   4) ragas 未安装 / Faithfulness 导入失败 / LLM 或网络异常时，
#      对应字段置 None 并写 *_error，进程仍以 0 退出（由 eval_rag.py 读取）。
#   5) 调用契约保持不变：--side / --report / --out 三个参数与子进程方式不变。
# =====================================================================
"""
import argparse
import json
import os
import sys

os.environ.setdefault("CHROMA_API_IMPL", "chromadb.api.segment.SegmentAPI")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _score(v):
    """ragas 返回可能是逐样本列表，也可能是标量，统一取均值。"""
    if isinstance(v, list):
        return round(sum(float(x) for x in v) / len(v), 4) if v else 0.0
    return round(float(v), 4)


def _write_out(path, payload):
    """统一落盘（确保父目录存在），不抛异常给调用方。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _build_responses(rows, side, llm):
    """为每条 row 准备 Faithfulness 所需 response。

    优先级：row.response / row.answer / row.final_answer（report 自带）
    -> 否则用该路 contexts 调 core.rag.llm 生成（仅依据资料，不臆造）
    -> 生成失败置空串并记录错误。
    返回 (responses, source_counts, gen_errors)。
    """
    responses = []
    source_counts = {}
    gen_errors = []
    for i, r in enumerate(rows):
        resp = r.get("response") or r.get("answer") or r.get("final_answer") or ""
        src = "report_field" if resp else ""
        if not resp:
            side_data = r.get(side) if isinstance(r.get(side), dict) else {}
            ctx = "\n\n".join(side_data.get("contexts", []) or [])
            try:
                prompt = (
                    "你是严谨的文旅问答助手。请仅依据下面【参考资料】回答用户问题；"
                    "资料中没有的信息不要编造，若资料不足以回答，请直接说明无法从参考资料中确定。\n\n"
                    f"【参考资料】\n{ctx}\n\n【用户问题】{r.get('question', '')}\n\n【回答】"
                )
                msg = llm.invoke(prompt)
                resp = getattr(msg, "content", None) or str(msg)
                src = "generated_by_side_llm"
            except Exception as e:  # 生成失败不中断整批
                resp = ""
                src = "generation_failed"
                gen_errors.append({"index": i, "error": repr(e)})
        responses.append(resp)
        source_counts[src] = source_counts.get(src, 0) + 1
    return responses, source_counts, gen_errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--side", required=True, choices=["basic", "rrf"])
    ap.add_argument("--report", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    with open(args.report, encoding="utf-8") as f:
        report = json.load(f)
    rows = report["rows"]

    # 结果骨架：即使后续 import/评估失败也会落盘，便于 eval_rag.py 读取结构化错误
    result = {
        "side": args.side,
        "context_recall": None,
        "faithfulness": None,
        "n_context_recall": 0,
        "n_faithfulness": 0,
        "faithfulness_available": False,
        "response_source_counts": {},
        "response_generation_errors": [],
        "context_recall_error": None,
        "faithfulness_error": None,
        "faithfulness_import_error": None,
        "ragas_version": None,
        "error": None,
    }

    # ---- 依赖导入（core.rag 必须最先导入，再导入 ragas / datasets）----
    # 顺序坑（2026-12-18 实测）：先 import datasets/ragas 会让 sentence-transformers 6.x
    # 走 AutoProcessor 分支，BGE 加载报 "Unrecognized processing class"，故 core.rag 提前。
    try:
        from core.rag import llm, embedding
        from datasets import Dataset
        from ragas import evaluate
        from ragas.metrics import ContextRecall
        # Faithfulness 在不同 ragas 版本导出路径不同，做兼容尝试
        Faithfulness = None
        try:
            from ragas.metrics import Faithfulness
        except Exception:
            try:
                from ragas.metrics.collections import Faithfulness
            except Exception as e:
                result["faithfulness_import_error"] = repr(e)
        from ragas.llms import LangchainLLMWrapper
        try:
            import importlib.metadata as _im
            result["ragas_version"] = _im.version("ragas")
        except Exception:
            pass
    except Exception as e:
        result["error"] = "import_failed: " + repr(e)
        _write_out(args.out, result)
        print(f"[RAGAS] {args.side} 依赖导入失败，已写降级结果：{result['error']}")
        return

    # ---- 准备 Faithfulness 所需 response（report 字段优先，缺失则 LLM 生成）----
    try:
        responses, source_counts, gen_errors = _build_responses(rows, args.side, llm)
        result["response_source_counts"] = source_counts
        result["response_generation_errors"] = gen_errors
    except Exception as e:
        result["faithfulness_error"] = "response_build_failed: " + repr(e)
        responses = [""] * len(rows)

    # ---- ContextRecall：全量 rows，口径与改造前一致 ----
    try:
        ds_cr = Dataset.from_dict({
            "user_input": [r["question"] for r in rows],
            "retrieved_contexts": [r[args.side]["contexts"] for r in rows],
            "reference": [r["ground_truth"] for r in rows],
        })
        res = evaluate(
            ds_cr,
            metrics=[ContextRecall()],
            llm=LangchainLLMWrapper(llm),
            embeddings=embedding,
            show_progress=True,
        )
        result["context_recall"] = _score(res["context_recall"])
        result["n_context_recall"] = len(rows)
        print(f"[RAGAS] {args.side} ContextRecall = {result['context_recall']}")
    except Exception as e:
        result["context_recall_error"] = repr(e)
        print(f"[RAGAS] {args.side} ContextRecall 评估失败：{e!r}")

    # ---- Faithfulness：仅对有非空 response 的样本子集评估 ----
    fa_idx = [i for i, x in enumerate(responses) if str(x).strip()]
    if Faithfulness is not None and fa_idx:
        try:
            ds_fa = Dataset.from_dict({
                "user_input": [rows[i]["question"] for i in fa_idx],
                "retrieved_contexts": [rows[i][args.side]["contexts"] for i in fa_idx],
                "response": [responses[i] for i in fa_idx],
                "reference": [rows[i]["ground_truth"] for i in fa_idx],
            })
            fa_res = evaluate(
                ds_fa,
                metrics=[Faithfulness()],
                llm=LangchainLLMWrapper(llm),
                embeddings=embedding,
                show_progress=True,
            )
            # ragas 0.4.4 的聚合口径：只要有一条样本评分失败就整体返回 NaN。
            # 这里改为从 per-sample 结果里忽略 NaN 求均值，并记录失败条数，避免"20 条全 nan"的假象。
            fa_value = None
            nan_count = None
            try:
                df_fa = fa_res.to_pandas()
                col = df_fa["faithfulness"]
                valid = col.dropna()
                nan_count = int(col.isna().sum())
                if len(valid) > 0:
                    fa_value = round(float(valid.mean()), 4)
                else:
                    fa_value = None
            except Exception as e:  # noqa: BLE001
                result["faithfulness_aggregate_error"] = repr(e)
                fa_value = _score(fa_res["faithfulness"])
            result["faithfulness"] = fa_value
            result["faithfulness_nan_count"] = nan_count
            result["n_faithfulness"] = len(fa_idx)
            result["faithfulness_available"] = True
            print(f"[RAGAS] {args.side} Faithfulness = {fa_value} "
                  f"(n={len(fa_idx)}, nan={nan_count})")
        except Exception as e:
            result["faithfulness_available"] = False
            result["faithfulness_error"] = repr(e)
            print(f"[RAGAS] {args.side} Faithfulness 评估失败：{e!r}")
    else:
        result["faithfulness_available"] = False
        if Faithfulness is None:
            result["faithfulness_error"] = result.get("faithfulness_import_error") or "Faithfulness metric unavailable"
        else:
            result["faithfulness_error"] = "no non-empty response to score"

    _write_out(args.out, result)


if __name__ == "__main__":
    main()
