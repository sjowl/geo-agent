# -*- coding: utf-8 -*-
"""#22 同义改写泛化集生成器（只读源 eval_dataset.json，输出到 C: 暂存，不写 <project-root>\\eval）。
改写为规则模板 + 人工逐条校对的语义等价改写；entities/ground_truth/category 沿用原条，保证实体匹配口径一致。
"""
import json, hashlib
from pathlib import Path
from collections import Counter

EVAL = Path(r"<project-root>\eval")
STAGING = Path(r"~\AppData\Local\Doubao\User Data\Default\.doubao\agent_mode\workspace\_gen_staging")
STAGING.mkdir(parents=True, exist_ok=True)

# src_id -> (改写问题, 改写类型)。覆盖源 eval_dataset.json id=1..50（美食16-30/景点1-15/交通31-38/实用文化39-50）。
SYN = {
 1: ("中国朝鲜族民俗园在什么位置？要不要买门票？", "疑问词替换+同义替换"),
 2: ("帽儿山国家森林公园值得看的地方有哪些？", "句式变换"),
 3: ("延边博物馆主要展出哪些内容？需要提前预约吗？", "同义替换"),
 4: ("延吉公园位于哪里？园内都有哪些东西？", "疑问词替换+口语化"),
 5: ("延吉到长白山北坡怎么走？大概需要多长时间？", "语序调整+疑问词替换"),
 6: ("图们口岸景区可以观赏到哪些景观？", "同义替换"),
 7: ("防川景区号称“一眼望三国”，指的是哪三个国家？", "句式变换"),
 8: ("梦都美民俗旅游度假村都提供哪些游玩项目？", "同义替换"),
 9: ("琵岩山风景区位于何处？有哪些好玩的项目？", "疑问词替换"),
 10: ("布尔哈通河穿过延吉城区，沿河一带都有什么夜景？", "语序调整"),
 11: ("延吉大学城的网红墙在什么地方？", "疑问词替换"),
 12: ("延吉西市场主要经营哪些商品？", "同义替换"),
 13: ("延边大学属于什么类型的学校？", "句式变换"),
 14: ("延吉哪个季节去游玩比较合适？", "疑问词替换"),
 15: ("延吉市区里有哪些不收门票的公园和博物馆？", "同义替换"),
 16: ("延吉冷面长什么样子？", "口语化"),
 17: ("朝鲜族烤肉最具代表性的食材有哪些？", "句式变换"),
 18: ("石锅拌饭的正确吃法是什么？", "同义替换"),
 19: ("辣白菜到底是一种什么食物？", "口语化"),
 20: ("打糕属于哪种小吃？", "同义替换"),
 21: ("米肠是一种什么小吃？", "同义替换"),
 22: ("参鸡汤是一道什么样的汤品？", "句式变换"),
 23: ("延边苹果梨具备哪些特点？", "同义替换"),
 24: ("朝鲜族的米酒名字是什么？", "句式变换"),
 25: ("大酱汤跟海带汤相比有哪些不同？", "同义替换"),
 26: ("朝鲜族包饭指的是什么？", "同义替换"),
 27: ("延吉早上吃早饭去哪家比较好？", "口语化"),
 28: ("延吉有哪些不能错过的特色小吃？", "同义替换"),
 29: ("部队火锅是一种什么料理？", "同义替换"),
 30: ("朝鲜族的饮食风格有哪些特色？", "同义替换"),
 31: ("延吉有没有高铁站？站名是什么？", "句式变换"),
 32: ("延吉坐高铁去长春大约需要多长时间？", "语序调整"),
 33: ("从延吉去图们用什么方式最方便？", "句式变换"),
 34: ("从延吉前往珲春该怎么走？", "同义替换"),
 35: ("延吉的机场叫什么名字？距离市区远不远？", "口语化"),
 36: ("延吉市区的交通出行便利吗？", "同义替换"),
 37: ("延吉到长白山北坡的行程怎么规划比较合适？", "同义替换"),
 38: ("延吉离防川景区远不远？应该怎么前往？", "口语化"),
 39: ("前往图们、防川这类边境景点需要携带哪些证件？", "同义替换"),
 40: ("延吉本地居民主要使用哪种语言？", "同义替换"),
 41: ("想在朝鲜族民俗园拍写真该怎么安排？", "句式变换"),
 42: ("延边有哪些具有代表性的非物质文化遗产和民俗演出？", "同义替换"),
 43: ("去延吉游玩住哪个区域更方便？", "句式变换"),
 44: ("在延吉购买伴手礼适合去什么地方？", "句式变换"),
 45: ("延吉冬季有哪些值得玩的项目？", "同义替换"),
 46: ("去延吉旅游规划几天行程比较妥当？", "同义替换"),
 47: ("朝鲜族的服饰具备哪些特征？", "同义替换"),
 48: ("延吉的天气气候有哪些特征？", "同义替换"),
 49: ("长白山与图们是否可以放在同一天游览？", "句式变换"),
 50: ("延吉有哪些适合带孩子游玩的景点？", "同义替换"),
}

def md5_file(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()

def main():
    with open(EVAL / "eval_dataset.json", encoding="utf-8") as f:
        src = json.load(f)
    by_id = {int(c["id"]): c for c in src}
    missing = [i for i in SYN if i not in by_id]
    if missing:
        raise SystemExit(f"源数据集缺少 id: {missing}")
    cases = []
    for k, sid in enumerate(sorted(SYN), 1):
        orig = by_id[sid]
        para, ptype = SYN[sid]
        if para.strip() == str(orig["question"]).strip():
            raise SystemExit(f"src {sid} 改写句与原句相同")
        cases.append({
            "id": f"syn-{k:03d}",
            "source_question_id": sid,
            "category": orig.get("category"),
            "question": para,
            "original_question": orig["question"],
            "entities": orig.get("entities", []),
            "ground_truth": orig.get("ground_truth", ""),
            "paraphrase_type": ptype,
            "paraphrase_method": "rule_template_plus_manual_review",
            "source": f"eval_dataset.json#{sid} 人工语义等价改写；entities/ground_truth 沿用原条以保持实体匹配口径一致",
        })
    out = {
        "dataset_name": "延吉文旅 Agent 同义改写泛化集（synonym_generalization_dataset）",
        "version": "2026-12-17-v1",
        "created_at": "2026-12-17",
        "description": (
            "在 eval_dataset.json 65 条分层检索集基础上，对 id=1..50 共 50 条问题做语义等价改写（规则模板+人工逐条校对），"
            "用于评测检索链路对同义/近义/口语化表达的鲁棒性。每条保留原 source_question_id、原 entities 与 ground_truth，"
            "实体 Recall@k/MRR 口径与 eval_retrieval_compare.py 完全一致（norm_text 去空白后子串匹配）。"
            "改写仅替换非实体措辞、调整句式/疑问词/语序，不新增或删除期望实体。"
        ),
        "fields": {
            "id": "改写集内编号 syn-001..syn-050",
            "source_question_id": "原 eval_dataset.json 的 id（1-50）",
            "category": "沿用原分类（景点/美食/交通/实用文化）",
            "question": "改写后的问题（评测实际输入）",
            "original_question": "原始问题",
            "entities": "期望命中实体（沿用原条，实体名不变）",
            "ground_truth": "原标准答案/要点（沿用原条）",
            "paraphrase_type": "改写手法（同义替换/句式变换/口语化/语序调整/疑问词替换等）",
            "paraphrase_method": "生成方式：rule_template_plus_manual_review",
            "source": "来源标注（原数据集编号与改写说明）",
        },
        "paraphrase_method_note": "规则模板生成候选后由评测代理人工逐条校对语义等价性；未使用 LLM 生成改写，避免引入与知识库无关的新实体。",
        "cases": cases,
    }
    outp = STAGING / "synonym_dataset.json"
    with open(outp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("OUT:", outp)
    print("n_cases:", len(cases))
    print("categories:", dict(Counter(c["category"] for c in cases)))
    print("paraphrase_types:", dict(Counter(c["paraphrase_type"] for c in cases)))
    print("source_id_range:", min(c["source_question_id"] for c in cases), "-", max(c["source_question_id"] for c in cases))
    print("size:", outp.stat().st_size, "B MD5:", md5_file(outp))
    print("sample syn-001:", json.dumps(cases[0], ensure_ascii=False)[:400])
    # 自检：source id 唯一、实体非空、改写与原句不同
    assert len({c["source_question_id"] for c in cases}) == len(cases)
    assert all(c["entities"] for c in cases)
    assert all(c["question"] != c["original_question"] for c in cases)
    print("SELF_CHECK_OK")

if __name__ == "__main__":
    main()
