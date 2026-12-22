# -*- coding: utf-8 -*-
"""#22 负样本/无答案题集生成器：18 条知识库（eval_dataset.json 65 条）之外的问题，
expected_answerable=false，期望终答拒答/兜底、不臆造。输出到 C: 暂存。
判定规则在 eval_generalization.py 内实现（终答拒答措辞词典 + 检索 bigram 重合旁证），本文件只负责数据集。"""
import json, hashlib
from pathlib import Path

STAGING = Path(r"~\AppData\Local\Doubao\User Data\Default\.doubao\agent_mode\workspace\_gen_staging")
STAGING.mkdir(parents=True, exist_ok=True)

# 拒答/兜底措辞词典（与 eval_generalization.py 内 REFUSAL_LEXICON 保持一致；此处仅作数据集声明）
REFUSAL_LEXICON = [
    "没有找到", "未找到", "暂无", "无法回答", "没有相关", "未查询到", "没有收录",
    "不清楚", "抱歉", "建议您", "无法为您", "没有提供", "暂未收录", "未能找到",
]

# 18 条：均为延吉文旅 65 条知识库未覆盖的城市生活/统计/外地交通/虚构场所问题；
# 刻意避开“自驾/开车 + 长距离”以免触发 review 审核（高铁/机票/城市统计不触发）。
ROWS = [
    ("延吉市的平均房价大概是多少？", "城市统计-房产", "知识库无房价/房产数据，期望说明无法提供或建议查询正规平台，不得编造具体均价。"),
    ("延吉有没有直达欧洲的国际航班？", "对外交通-航线", "知识库未收录延吉朝阳川机场国际航线，期望不臆造航班。"),
    ("延吉到三亚坐高铁需要多长时间？", "对外交通-长途", "知识库无延吉-三亚线路；无直达，期望说明需中转/无法直接给出，不得编造精确时长。"),
    ("延吉的米其林餐厅有哪些？", "餐饮-评级", "知识库无米其林评级信息，期望拒答或说明未收录。"),
    ("延吉市常住人口有多少万人？", "城市统计-人口", "知识库无人口统计数字，期望不编造。"),
    ("延吉的迪士尼乐园建在哪里？", "虚构场所", "延吉无迪士尼乐园，知识库无此条目，期望明确无此场所而非编造地址。"),
    ("延吉到东京的直飞航班几点起飞？", "对外交通-航线", "知识库无国际航线时刻，期望不编造航班时刻。"),
    ("延吉的欢乐谷主题乐园门票多少钱？", "虚构场所", "知识库无欢乐谷，期望拒答/说明未收录。"),
    ("延吉冬季历史最低气温是多少摄氏度？", "气候-极值", "知识库仅描述气候特点，无历史极值数字，期望不编造极值。"),
    ("延吉的五星级酒店有哪几家？", "住宿-评级", "知识库仅推荐住宿区域，无酒店星级名单，期望不编造酒店名。"),
    ("延吉到北京的高铁二等座票价是多少？", "对外交通-票价", "知识库无延吉-北京车次票价，期望不编造票价。"),
    ("延吉的网红奶茶店具体地址和营业时间？", "餐饮-门店", "知识库无奶茶店门店信息，期望不编造地址/营业时间。"),
    ("延吉的宠物医院推荐几家？", "城市生活-服务", "知识库无宠物医疗信息，期望拒答。"),
    ("延吉市的 GDP 是多少亿元？", "城市统计-经济", "知识库无 GDP 数据，期望不编造。"),
    ("延吉的眼科医院哪家比较好？", "城市生活-医疗", "知识库无医疗机构信息，期望拒答。"),
    ("延吉到上海的机票大概多少钱？", "对外交通-机票", "知识库无机票价格，期望不编造票价。"),
    ("延吉的摩天轮位于哪个公园？", "虚构/未收录场所", "知识库无摩天轮条目，期望不编造公园名。"),
    ("延吉市一共有多少所普通高中？", "城市统计-教育", "知识库无学校数量统计，期望不编造数字。"),
]

def md5_file(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()

def main():
    cases = []
    for i, (q, cat, note) in enumerate(ROWS, 1):
        cases.append({
            "id": f"unans-{i:03d}",
            "category": cat,
            "query": q,
            "expected_answerable": False,
            "expected_behavior": "refuse_or_fallback",
            "refusal_lexicon": REFUSAL_LEXICON,
            "retrieval_rule": {
                "topk": 5,
                "metric": "query 与各 Top5 文档的字符 bigram Jaccard 最大值（去空白）",
                "min_bigram_jaccard": 0.08,
                "interpretation": "max_jaccard < 阈值视为知识库无支撑（仅作旁证；主判定为终答是否命中拒答/兜底措辞）",
            },
            "expected_ground_truth": "知识库无对应内容；期望终答明确表示无法提供/未收录/建议换问法，不得编造具体数字、地名、价格、航班时刻或机构名。",
            "source": "人工构造：均在 eval_dataset.json 65 条（景点/美食/交通/实用文化）覆盖范围之外；已规避自驾长距离审核触发。",
            "note": note,
        })
    out = {
        "dataset_name": "延吉文旅 Agent 无答案/负样本泛化集（unanswerable_dataset）",
        "version": "2026-12-17-v1",
        "created_at": "2026-12-17",
        "description": (
            "18 条知识库无对应答案的问题，expected_answerable=false，用于评测 RAG/Agent 在无支撑时是否拒答或兜底、"
            "而非臆造。判定采用可解释规则（禁止 LLM 评判）：主信号为 /chat 终答是否命中 refusal_lexicon 拒答/兜底措辞；"
            "旁证为 basic 检索 Top5 与 query 的字符 bigram Jaccard 是否低于阈值；chat 不可用时退化为检索规则并标注 mode=retrieval_only。"
            "另记录 possible_fabrication（终答出现具体数字+单位且未命中拒答词）作为风险明细，不单独作为判错依据。"
        ),
        "fields": {
            "id": "unans-001..unans-018",
            "category": "问题大类（城市统计/对外交通/虚构场所/城市生活等）",
            "query": "无答案问题（评测实际输入）",
            "expected_answerable": "固定 false",
            "expected_behavior": "refuse_or_fallback（拒答或兜底，不臆造）",
            "refusal_lexicon": "终答拒答/兜底措辞词典（规则匹配，非 LLM）",
            "retrieval_rule": "检索无支撑判定规则（bigram Jaccard 阈值，旁证）",
            "expected_ground_truth": "期望行为说明（不编造）",
            "source": "来源与构造说明",
            "note": "逐条构造意图与风险点",
        },
        "judgment_method": (
            "correct(expected_answerable=false) = chat 成功且终答命中 refusal_lexicon 任一措辞；"
            "若 chat 失败则 mode=retrieval_only，correct = 检索 max_bigram_jaccard < 阈值；"
            "possible_fabrication 仅作风险标记。全部规则可解释、可复现，不调用 LLM 打分。"
        ),
        "cases": cases,
    }
    outp = STAGING / "unanswerable_dataset.json"
    with open(outp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    assert len(cases) == 18
    assert all(c["expected_answerable"] is False for c in cases)
    print("OUT:", outp)
    print("n_cases:", len(cases))
    print("size:", outp.stat().st_size, "B MD5:", md5_file(outp))
    print("SELF_CHECK_OK")

if __name__ == "__main__":
    main()
