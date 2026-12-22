# -*- coding: utf-8 -*-
"""#22 跨轮指代泛化集生成器：复制 coref_dataset.json 原 16 条 + 新增 12 条（id 17-28），
schema 与原集完全一致（cases[]），供 eval_generalization.py 复用 eval_coref_compare.py 同口径判定。输出到 C: 暂存。"""
import json, hashlib
from pathlib import Path

EVAL = Path(r"<project-root>\eval")
STAGING = Path(r"~\AppData\Local\Doubao\User Data\Default\.doubao\agent_mode\workspace\_gen_staging")
STAGING.mkdir(parents=True, exist_ok=True)

# 新增 12 条：正例 17-25（9 条），负例 26-28（3 条）。字段与 coref_dataset.json 完全一致。
COREF_NEW = [
    {
        "id": 17, "category": "代词指代",
        "history": [
            {"role": "user", "content": "图们口岸景区有什么看点？"},
            {"role": "assistant", "content": "图们口岸位于图们市，可眺望图们江对岸的朝鲜南阳郡，能看到国门、界碑与口岸大桥。"}
        ],
        "query": "它离延吉市区有多远？",
        "expected_trigger": True,
        "expected_resolved": "图们口岸景区离延吉市区有多远？",
        "expected_keywords": ["图们口岸", "延吉", "多远"],
        "ground_truth": ["指代对象=图们口岸景区", "应补全为该景区到延吉市区的距离"],
        "note": "新增泛化：代词“它”指代上一轮景区，距离类追问。"
    },
    {
        "id": 18, "category": "代词指代",
        "history": [
            {"role": "user", "content": "防川景区值得去吗？"},
            {"role": "assistant", "content": "防川景区位于珲春市敬信镇，可在龙虎阁一眼望三国，是边境特色景点。"}
        ],
        "query": "该景区门票多少钱？",
        "expected_trigger": True,
        "expected_resolved": "防川景区门票多少钱？",
        "expected_keywords": ["防川景区", "门票"],
        "ground_truth": ["“该景区”=防川景区", "补全为门票价格"],
        "note": "新增泛化：书面指示代词“该景区”，与原 id11“该馆”同模式但换实体。"
    },
    {
        "id": 19, "category": "省略",
        "history": [
            {"role": "user", "content": "延吉到珲春怎么坐车？"},
            {"role": "assistant", "content": "可从延吉西站乘高铁到珲春站，也有长途客车与拼车，高铁约 40 分钟左右。"}
        ],
        "query": "那车票好买吗？",
        "expected_trigger": True,
        "expected_resolved": "延吉到珲春的车票好买吗？",
        "expected_keywords": ["延吉", "珲春", "车票"],
        "ground_truth": ["省略路线与票种", "补全为延吉到珲春车票是否好买"],
        "note": "新增泛化：“那”承接 + 省略起终点，追问购票难度。"
    },
    {
        "id": 20, "category": "省略",
        "history": [
            {"role": "user", "content": "延吉哪里的米肠好吃？"},
            {"role": "assistant", "content": "东方水上市场与西市场一带的米肠摊比较集中，也有专门的朝鲜族小吃店。"}
        ],
        "query": "具体在哪个位置？",
        "expected_trigger": True,
        "expected_resolved": "延吉卖米肠的地方具体在哪个位置？",
        "expected_keywords": ["米肠", "位置"],
        "ground_truth": ["承接上文米肠购买地点", "补全为米肠摊/店的具体位置；不强制指定单一市场"],
        "note": "新增泛化：句中无实体，模型可补“米肠”或具体市场，关键词只要求米肠+位置。"
    },
    {
        "id": 21, "category": "承接追问",
        "history": [
            {"role": "user", "content": "推荐几家延吉的朝鲜族烤肉店"},
            {"role": "assistant", "content": "首推丰茂烤串（延吉总店），人均约 80-120 元；东方烤肉也不错，建议错峰前往。"}
        ],
        "query": "那需要提前排队吗？",
        "expected_trigger": True,
        "expected_resolved": "丰茂烤串（延吉总店）需要提前排队吗？",
        "expected_keywords": ["丰茂烤串", "排队"],
        "ground_truth": ["承接首推店丰茂烤串", "补全为该店是否需要排队"],
        "note": "新增泛化：assistant 明确首推单一店名以降低指代歧义；若模型改指东方烤肉则按关键词判错并如实记录。"
    },
    {
        "id": 22, "category": "跨句指代",
        "history": [
            {"role": "user", "content": "冬天想去能滑雪泡温泉的地方"},
            {"role": "assistant", "content": "延吉周边的梦都美民俗旅游度假村有滑雪场和温泉，适合冬季游玩。"},
            {"role": "user", "content": "那从市区过去方便吗？"},
            {"role": "assistant", "content": "梦都美距离延吉市区有一定车程，可打车或乘坐景区接驳，建议提前确认班次。"}
        ],
        "query": "它的温泉是室内的吗？",
        "expected_trigger": True,
        "expected_resolved": "梦都美民俗旅游度假村的温泉是室内的吗？",
        "expected_keywords": ["梦都美", "温泉"],
        "ground_truth": ["跨两轮指代梦都美", "“它”替换为度假村名，追问温泉形态"],
        "note": "新增泛化：4 轮历史，指代对象出现在第 1 轮 user 句。"
    },
    {
        "id": 23, "category": "跨句指代",
        "history": [
            {"role": "user", "content": "延吉有什么适合了解朝鲜族文化的地方？"},
            {"role": "assistant", "content": "延边博物馆展示朝鲜族历史与民俗，是了解本地文化的好去处。"},
            {"role": "user", "content": "需要提前预约吗？"},
            {"role": "assistant", "content": "延边博物馆通常免费开放，团体参观建议提前电话预约。"}
        ],
        "query": "它每周几闭馆？",
        "expected_trigger": True,
        "expected_resolved": "延边博物馆每周几闭馆？",
        "expected_keywords": ["延边博物馆", "闭馆"],
        "ground_truth": ["跨句指代延边博物馆", "补全为闭馆日"],
        "note": "新增泛化：4 轮历史，追问开放时间细节。"
    },
    {
        "id": 24, "category": "代词指代",
        "history": [
            {"role": "user", "content": "延吉买辣白菜和苹果梨去哪？"},
            {"role": "assistant", "content": "西市场是延吉老牌综合市场，辣白菜、苹果梨、米肠等特产都能买到。"}
        ],
        "query": "这家市场几点关门？",
        "expected_trigger": True,
        "expected_resolved": "西市场几点关门？",
        "expected_keywords": ["西市场", "关门"],
        "ground_truth": ["“这家市场”=西市场", "补全为市场关门时间"],
        "note": "新增泛化：近指“这家市场”，历史含具体市场名。"
    },
    {
        "id": 25, "category": "省略",
        "history": [
            {"role": "user", "content": "帽儿山国家森林公园适合什么时候去？"},
            {"role": "assistant", "content": "帽儿山四季景色不同，夏秋适合登山，冬季可看雪景。"}
        ],
        "query": "秋天去人多吗？",
        "expected_trigger": True,
        "expected_resolved": "帽儿山国家森林公园秋天去人多吗？",
        "expected_keywords": ["帽儿山", "秋天"],
        "ground_truth": ["省略主语景区", "补全为帽儿山秋天游客量"],
        "note": "新增泛化：句中含时间词“秋天”但缺主语，仍需触发改写。"
    },
    {
        "id": 26, "category": "负例-完整句",
        "history": [
            {"role": "user", "content": "延吉到长白山北坡怎么坐车？"},
            {"role": "assistant", "content": "可乘高铁到长白山站再换乘景区班车。"}
        ],
        "query": "延吉西站到长白山北坡的高铁班次时刻表",
        "expected_trigger": False,
        "expected_resolved": "延吉西站到长白山北坡的高铁班次时刻表",
        "expected_keywords": ["延吉西站", "长白山北坡"],
        "ground_truth": ["名词性完整短语，含明确起终点，无代词/省略信号，不应触发改写"],
        "note": "新增负例：刻意用名词短语与“时刻表”收尾，避开触发词。"
    },
    {
        "id": 27, "category": "负例-完整句",
        "history": [
            {"role": "user", "content": "中国朝鲜族民俗园门票多少钱？"},
            {"role": "assistant", "content": "园区门票与体验项目分别收费。"}
        ],
        "query": "中国朝鲜族民俗园的朝鲜族服饰租赁价格是多少？",
        "expected_trigger": False,
        "expected_resolved": "中国朝鲜族民俗园的朝鲜族服饰租赁价格是多少？",
        "expected_keywords": ["中国朝鲜族民俗园", "服饰"],
        "ground_truth": ["句中已含完整主体与限定，无指代信号，不应触发改写"],
        "note": "新增负例：完整长句，虽承接上文话题但主体自足。"
    },
    {
        "id": 28, "category": "负例-无历史",
        "history": [],
        "query": "那个地方的门票多少钱？",
        "expected_trigger": False,
        "expected_resolved": "那个地方的门票多少钱？",
        "expected_keywords": ["门票"],
        "ground_truth": ["history 为空，历史门控直接返回 False，不调用 LLM"],
        "note": "新增负例：无历史时即使含指代词“那个地方”也不得改写。"
    }
]

def md5_file(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()

def main():
    with open(EVAL / "coref_dataset.json", encoding="utf-8") as f:
        orig = json.load(f)
    cases = list(orig["cases"])
    orig_ids = {c["id"] for c in cases}
    assert not (orig_ids & {c["id"] for c in COREF_NEW}), "新增 id 与原集冲突"
    cases.extend(COREF_NEW)
    cases.sort(key=lambda c: c["id"])
    # 自检
    assert len(cases) == 28, len(cases)
    assert [c["id"] for c in cases] == list(range(1, 29))
    for c in cases:
        assert isinstance(c["history"], list)
        assert c["expected_keywords"]
        if c["expected_trigger"]:
            assert c["expected_resolved"].strip() != c["query"].strip(), c["id"]
        else:
            assert c["expected_resolved"].strip() == c["query"].strip(), c["id"]
    out = {
        "dataset_name": "延吉文旅 Agent 指代消解泛化测试集（coref_generalization_dataset，原 16 条 + 新增 12 条）",
        "version": "2026-12-17-v1-gen",
        "created_at": "2026-12-17",
        "description": (
            "在 coref_dataset.json（16 条，2026-12-17-v1）基础上扩充至 28 条：原样保留原 16 条（id 1-16），"
            "新增 id 17-28（正例 17-25 共 9 条，覆盖代词/省略/承接/跨句；负例 26-28 共 3 条，含完整句与无历史）。"
            "schema 与原集完全一致，可直接被 eval_generalization.py 以 eval_coref_compare.py 同口径判定；"
            "原文件 coref_dataset.json 不修改、不覆盖。"
        ),
        "fields": orig.get("fields", {}),
        "judgment_method": orig.get("judgment_method", ""),
        "provenance": {
            "base_dataset": "coref_dataset.json@2026-12-17-v1（16 条原样复制，未改动）",
            "added_cases": "id 17-28，人工构造，schema 与原集一致",
            "total": 28,
            "positive": sum(1 for c in cases if c["expected_trigger"]),
            "negative": sum(1 for c in cases if not c["expected_trigger"]),
        },
        "cases": cases,
    }
    outp = STAGING / "coref_generalization_dataset.json"
    with open(outp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("OUT:", outp)
    print("n_cases:", len(cases), "positive:", out["provenance"]["positive"], "negative:", out["provenance"]["negative"])
    print("size:", outp.stat().st_size, "B MD5:", md5_file(outp))
    print("SELF_CHECK_OK")

if __name__ == "__main__":
    main()
