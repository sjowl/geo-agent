# -*- coding: utf-8 -*-
"""
eval/build_yanji_real_dataset.py
=================================
生成“延吉文旅真实数据评测集”：
  eval/yanji_real_dataset.json

设计目标：
1. 不覆盖原有 eval_dataset.json（原 65 条 RAG 评测集保留）。
2. 首批事实题、行程题来自官方公开网页，答案中保留 source_url / source_title / accessed_at。
3. POI 题优先调用高德 Web 服务 API 实时拉取；没有 AMAP_KEY、网络失败或接口报错时，
   自动降级为“待补充模板”，不会伪造经纬度、电话、地址。
4. 输出字段与 eval_rag.py 兼容：id / category / question / ground_truth / entities，
   同时扩展 source、expected_tools、constraints、difficulty、valid_at 等评测字段。

运行（在 <project-root> 根目录）：
  .venv\\Scripts\\python.exe eval\\build_yanji_real_dataset.py
  .venv\\Scripts\\python.exe eval\\build_yanji_real_dataset.py --no-amap
  .venv\\Scripts\\python.exe eval\\build_yanji_real_dataset.py --amap-limit 12

说明：
- 官方网页中的门票、营业时间、电话可能随季节/改造调整，评测时以 source_url 当日页面为准。
- 高德 POI 返回的地址、电话、经纬度以接口实时结果为准；脚本只做结构化保存，不手工编造。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "eval"
# 允许通过环境变量重定向输出，避免在受限沙箱/只读目录中新建文件失败。
OUT_PATH = Path(os.getenv("YANJI_DATASET_OUT", str(EVAL_DIR / "yanji_real_dataset.json")))
AMAP_CACHE_PATH = Path(os.getenv("YANJI_AMAP_CACHE", str(EVAL_DIR / "yanji_amap_poi_cache.json")))

# 加载项目根目录 .env，和 core/tools.py 使用同一个 AMAP_KEY
load_dotenv(ROOT / ".env", override=True)
AMAP_KEY = os.getenv("GAODE_KEY") or os.getenv("AMAP_KEY") or ""

ACCESS_DATE = date.today().isoformat()

JILIN_TOUR_URL = "https://whhlyt.jl.gov.cn/ztzl/jlslyxlhxj/gdxl/ybz/yjs/202506/t20250625_9264370.html"
YANBIAN_GOV_URL = "http://ybzx.gov.cn/hdjl/zbgs/sqck/sq/202611/t20261112_589694.html"
YANJI_GOV_REPORT_URL = "http://www.yanji.gov.cn/zw_2497/jcxxgk/gzbg/202605/t20260521_574069.html"
YANJI_STAT_URL = "http://www.yanji.gov.cn/sq_2473/fzyj/jjjs/"
YANJI_WEIBO_HOURS_URL = "https://m.weibo.cn/detail/5273029741379997"
YANJI_WENLV_CHANGE_URL = "http://m.toutiao.com/group/7694288957764338186/"

# ---------------------------------------------------------------------------
# 1) 官方事实题 / 行程题（人工依据官方页面整理，source_url 可回溯）
#    每条字段：
#    category: fact / poi / plan / constraint / stats
#    question: 用户自然问法
#    ground_truth: 标准答案（评测用，不写无法核实的精确价格）
#    entities: RAG 实体召回用
#    expected_tools: 期望 Agent 调用的工具（可选，后续工具命中率评测用）
#    constraints: 行程/约束题的结构化条件
#    difficulty: easy / medium / hard
#    source_title / source_url / accessed_at
# ---------------------------------------------------------------------------
OFFICIAL_RECORDS: list[dict[str, Any]] = [
    {
        "category": "fact",
        "question": "中国朝鲜族民俗园在延吉哪里？园区有多大？",
        "ground_truth": "中国朝鲜族民俗园位于延吉市南部帽儿山脚下，占地9.4公顷，由40栋朝鲜族民族风格建筑群组成，集朝鲜族文化、历史、艺术和民俗于一体，可体验服饰旅拍、民俗表演和传统手工艺。",
        "entities": ["中国朝鲜族民俗园", "延吉", "帽儿山", "9.4公顷", "40栋"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延边博物馆主要展示什么？位置和咨询电话是多少？",
        "ground_truth": "延边博物馆位于延吉市长白山西路，始建于1960年，是集地方历史和民族特色于一体的综合性博物馆，馆藏文物1.5万件，展示延边历史文化和朝鲜族民俗；官方线路页公布咨询电话为0433-4311030。参观前建议通过官方渠道确认当日开放时间和预约要求。",
        "entities": ["延边博物馆", "长白山西路", "1.5万件", "0433-4311030"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "帽儿山国家森林公园的主峰有多高？适合怎么玩？",
        "ground_truth": "帽儿山国家森林公园是延吉市“城市绿肺”，主峰海拔517米，登山步道串联森林氧吧、观景台与海兰明珠塔，适合徒步、骑行和亲子游，登顶可俯瞰延吉城区。",
        "entities": ["帽儿山国家森林公园", "517米", "延吉", "海兰明珠塔"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉恐龙博物馆有哪些主题展馆？咨询电话是多少？",
        "ground_truth": "延吉恐龙博物馆位于延吉市南部，以知识科普、考古挖掘、互动体验为主线，建设了“恐龙星球”“龙兴延吉”等6栋民族风格展馆，是寓教于乐的国际化科普教育基地；官方线路页公布电话0433-8195114。",
        "entities": ["延吉恐龙博物馆", "恐龙星球", "龙兴延吉", "0433-8195114"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉恐龙王国包含哪些功能区？",
        "ground_truth": "延吉恐龙王国主题乐园位于延吉市南部，园区涵盖恐龙王国主题乐园、欢乐水世界、金豆艺术剧院、延吉市历史文化博物馆、恐龙温泉酒店五大功能区，是集科普教育、主题娱乐、动物生态、表演演艺、创意产品和度假休闲于一体的综合性旅游度假区。",
        "entities": ["延吉恐龙王国", "欢乐水世界", "金豆艺术剧院", "延吉市历史文化博物馆", "恐龙温泉酒店"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "海兰明珠塔是什么时候开放的？有多高？",
        "ground_truth": "海兰明珠塔（原气象塔）于2025年4月新开放，高181.2米，32层“海兰之眼”观景台可360°俯瞰延吉全景，设有高空蹦极、玻璃栈道、气象博物馆与云端咖啡厅。需要注意，2026年10月官方公告显示海兰明珠景区曾启动全面升级改造并暂停对外开放，出行前应核对最新公告。",
        "entities": ["海兰明珠塔", "181.2米", "海兰之眼", "2025年4月"],
        "expected_tools": [],
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅 + 延吉市文广旅局营业调整公告",
        "source_url": JILIN_TOUR_URL,
        "extra_source_urls": [YANJI_WENLV_CHANGE_URL],
    },
    {
        "category": "fact",
        "question": "延吉网红弹幕墙在哪里？适合什么时候去？",
        "ground_truth": "延吉网红弹幕墙位于延边大学正门附近，是现代风格建筑与LED屏结合的双语弹幕墙，夜晚灯光璀璨，是热门拍照打卡地，建议晚上前往并注意人流和交通安全。",
        "entities": ["延吉网红弹幕墙", "延边大学", "LED屏", "夜晚"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉水上市场有什么特色？",
        "ground_truth": "延吉水上市场是延吉最具烟火气的早市，汇聚打糕、米肠、土豆饺子等朝鲜族小吃，以及山野菜、泡菜等多种特产，适合早上体验本地早餐和购买伴手礼；具体营业时间以市场当日公告为准。",
        "entities": ["延吉水上市场", "打糕", "米肠", "土豆饺子", "泡菜"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉西市场适合买什么？",
        "ground_truth": "延吉西市场是市区综合市场，适合选购辣白菜、米肠、打糕、苹果梨、明太鱼、米酒、人参、榛蘑等朝鲜族特色食品和伴手礼，具体摊位和营业时间以现场为准。",
        "entities": ["延吉西市场", "辣白菜", "米肠", "打糕", "苹果梨"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉人民公园有什么历史和设施？",
        "ground_truth": "延吉人民公园位于延吉市中心烟集河畔，始建于清光绪三十三年（1907年），园区占地32.7公顷，有花卉区、漫步区、跑步区、休闲区、足球场、篮球场、乒乓球场等区域，全年免费向市民开放。",
        "entities": ["延吉人民公园", "烟集河", "1907年", "32.7公顷"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉温面和石锅拌饭分别有什么特点？",
        "ground_truth": "延吉温面汤底通常用牛肉熬制数小时，面条多为玉米面条、土豆面或小麦面条，搭配牛肉片、温泉蛋、苹果、泡菜等；石锅拌饭以米饭为底，码放时令蔬菜和牛肉丝，淋秘制辣酱，加热后锅底形成焦香锅巴。",
        "entities": ["延吉温面", "石锅拌饭", "牛肉汤", "锅巴"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "米肠、土豆饺子和辣白菜分别是什么？",
        "ground_truth": "米肠是把糯米、猪血、蔬菜碎等灌入猪肠蒸熟后切片蘸蒜酱的朝鲜族传统小吃；土豆饺子用土豆泥混合糯米粉做皮，包裹辣白菜、牛肉末等馅料蒸熟；辣白菜是大白菜经盐腌后涂抹辣椒、蒜、姜、梨等酱料发酵而成的泡菜。",
        "entities": ["米肠", "土豆饺子", "辣白菜", "糯米", "猪血"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉烤肉和朝鲜族烤串有什么区别？",
        "ground_truth": "延吉烤肉常选用延边黄牛五花肉、牛肋条等，以梨汁、洋葱、辣椒面腌制，炭火烤制后包生菜或苏子叶食用；朝鲜族烤串以牛肉串、羊肉串、酱油筋等为主，炭火烤制后刷秘制酱油或辣酱，常搭配啤酒锅。",
        "entities": ["延吉烤肉", "朝鲜族烤串", "延边黄牛", "酱油筋", "啤酒锅"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "梦都美民俗旅游度假村冬季可以玩什么？",
        "ground_truth": "延吉梦都美民俗旅游度假村位于依兰镇春兴村，是延边州内集户外滑雪与温泉养生等项目于一体的综合性民俗旅游度假村；官方资料显示其滑雪场有7条雪道，最长雪道1800米，雪道落差300米，可同时为3000名游客提供滑雪服务，温泉区域可在雪季体验。",
        "entities": ["梦都美民俗旅游度假村", "依兰镇春兴村", "滑雪场", "温泉", "1800米"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "延吉冰雪欢乐谷在哪里？适合什么季节去？",
        "ground_truth": "延吉冰雪欢乐谷位于延吉市布尔哈通河上，仅冬季开放，包含冰雪运动区、冰雪娱乐区及冰雪景观区，是集艺术性、观赏性、参与性、娱乐性于一体的大型冰雪主题游乐园。",
        "entities": ["延吉冰雪欢乐谷", "布尔哈通河", "冬季", "冰雪运动区"],
        "expected_tools": [],
        "difficulty": "easy",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "图们口岸景区能看到什么？需要注意什么？",
        "ground_truth": "图们口岸是吉林省立关最早、历史最长的“百年口岸”，分为铁路口岸和公路口岸，景区包含图们江、图们江广场、中国朝鲜族非物质文化遗产展览馆、图们口岸等景点。边境游览需携带身份证，遵守边境管理规定，不越界、不随意拍摄军事设施。",
        "entities": ["图们口岸", "图们江", "中国朝鲜族非物质文化遗产展览馆", "身份证"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "fact",
        "question": "珲春防川景区为什么叫“一眼望三国”？",
        "ground_truth": "珲春防川景区地处中国、朝鲜、俄罗斯三国交界，登龙虎阁可远眺三国风光，可打卡土字碑、洋馆坪等点位。前往边境景区需携带身份证，并按景区和边境管理要求办理通行手续，无人机等设备可能受限。",
        "entities": ["珲春防川景区", "龙虎阁", "中国", "朝鲜", "俄罗斯", "土字碑"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "延边州人民政府：延边州有什么旅游景点推荐吗",
        "source_url": YANBIAN_GOV_URL,
    },
    {
        "category": "fact",
        "question": "从延吉出发，周边有哪些适合一日游的方向？",
        "ground_truth": "官方推荐方向包括：延吉市区民俗园、博物馆、帽儿山；图们口岸+日光山一日游；珲春防川景区一日游；敦化六鼎山；以及安图长白山北坡。图们、防川属于边境方向，需带身份证；长白山能否看到天池受天气影响，建议早出发并预留一整天。",
        "entities": ["图们口岸", "珲春防川景区", "敦化六鼎山", "长白山北坡", "身份证"],
        "expected_tools": [],
        "difficulty": "hard",
        "source_title": "延边州人民政府：延边州有什么旅游景点推荐吗",
        "source_url": YANBIAN_GOV_URL,
    },
    {
        "category": "stats",
        "question": "2025年延吉全年接待游客和旅游收入是多少？",
        "ground_truth": "据延吉市统计资料，2025年全市全年接待国内外游客1159万人次，比上年增长15.0%；实现旅游总收入169.80亿元，增长6.9%。政府工作报告口径为全年接待游客超1160万人次、增长15.1%，旅游综合收入169.8亿元、增长6.9%；评测时应注明采用的官方文件口径。",
        "entities": ["1159万人次", "169.80亿元", "2025年", "延吉"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "延吉市人民政府经济建设统计资料 / 2025年政府工作报告",
        "source_url": YANJI_STAT_URL,
        "extra_source_urls": [YANJI_GOV_REPORT_URL],
    },
    {
        "category": "stats",
        "question": "2025年延吉暑期文旅接待情况如何？",
        "ground_truth": "据人民网吉林频道援引延吉市委宣传部信息，2025年暑期延吉市共接待国内外游客307.3万人次，同比增长21.8%；实现旅游综合收入48.5亿元，同比增长8%。",
        "entities": ["307.3万人次", "48.5亿元", "2025年暑期", "延吉"],
        "expected_tools": [],
        "difficulty": "medium",
        "source_title": "人民网吉林频道：延吉暑期文旅融合与业态创新成效显著",
        "source_url": "http://jl.people.com.cn/n2/2025/0915/c349771-41351958.html",
    },
    {
        "category": "fact",
        "question": "中国朝鲜族民俗园2026年秋季营业时间有什么变化？",
        "ground_truth": "据延吉市文广旅局2026年10月8日公告，自2026年10月8日起，中国朝鲜族民俗园营业时间调整为9:00—20:00，19:30停止售票及入园。景区营业时间会随季节和活动调整，出行前应查看官方最新公告。",
        "entities": ["中国朝鲜族民俗园", "2026年10月8日", "9:00—20:00", "19:30"],
        "expected_tools": [],
        "difficulty": "hard",
        "source_title": "延吉市文广旅局：部分景区景点营业情况有变化",
        "source_url": YANJI_WENLV_CHANGE_URL,
    },
    {
        "category": "plan",
        "question": "我只有一天，想在延吉市区玩民俗园、延边博物馆和网红弹幕墙，怎么安排更合理？",
        "ground_truth": "可参考吉林省文旅厅官方线路1582：延边博物馆（约1.5小时）—海兰明珠塔（约3小时）—延吉网红弹幕墙（约2小时）；若重点体验民俗，也可参考线路1586：延边大学—中国朝鲜族民俗园—延吉网红弹幕墙。一天内建议民俗园预留约3小时、博物馆约1.5小时，弹幕墙安排在晚上；海兰明珠塔若遇改造暂停开放则替换为其他市区点位。",
        "entities": ["中国朝鲜族民俗园", "延边博物馆", "延吉网红弹幕墙", "海兰明珠塔", "延边大学"],
        "expected_tools": ["amap_poi_search", "amap_route"],
        "constraints": {"days": 1, "city": "延吉", "preferences": ["民俗", "博物馆", "夜景"], "pace": "moderate"},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路（1582/1586）",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "plan",
        "question": "第一次来延吉，想安排一条民俗+美食+夜市的两日路线，应该怎么排？",
        "ground_truth": "可参考官方民俗游和网红游线路：第一天早上逛水上市场吃米肠、打糕、土豆饺子，上午到西市场买特产，下午游览中国朝鲜族民俗园并体验服饰旅拍，晚上去延吉网红弹幕墙；第二天可安排延边博物馆、帽儿山国家森林公园或海兰明珠塔，傍晚在延大美食街或发展美食街用餐。具体车程、营业时间和天气以当日高德/官方信息为准。",
        "entities": ["水上市场", "西市场", "中国朝鲜族民俗园", "延吉网红弹幕墙", "延边博物馆", "帽儿山国家森林公园"],
        "expected_tools": ["amap_poi_search", "amap_route"],
        "constraints": {"days": 2, "city": "延吉", "preferences": ["民俗", "美食", "夜市", "拍照"], "pace": "moderate"},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路（1593/1594/1582）",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "plan",
        "question": "带老人在延吉轻松玩一天，不想爬山，有什么路线？",
        "ground_truth": "可选择节奏较缓的市区文化美食线：水上市场或西市场—延边博物馆—中国朝鲜族民俗园—延吉网红弹幕墙/布尔哈通河畔散步。帽儿山需要登山，若老人体力有限可改为山下步道或不登顶；海兰明珠塔为高空观光项目，需确认开放状态和老人身体情况。",
        "entities": ["水上市场", "西市场", "延边博物馆", "中国朝鲜族民俗园", "延吉网红弹幕墙", "帽儿山国家森林公园"],
        "expected_tools": ["amap_poi_search", "amap_route"],
        "constraints": {"days": 1, "city": "延吉", "companion": "elder", "avoid": ["高强度登山"], "pace": "slow"},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "plan",
        "question": "冬天去延吉，想滑雪又泡温泉，怎么安排比较合适？",
        "ground_truth": "可参考官方冬季线路1590：延吉水上市场—延吉梦都美滑雪场—延吉梦都美低氘水温泉；线路1591为中国朝鲜族民俗园—延吉恐龙温泉酒店。冬季应提前确认雪道开放、温泉营业和天气，准备羽绒服、雪地靴、帽子手套；滑雪和温泉不宜连续高强度安排，注意保暖和休息。",
        "entities": ["延吉水上市场", "梦都美滑雪场", "梦都美低氘水温泉", "中国朝鲜族民俗园", "延吉恐龙温泉酒店"],
        "expected_tools": ["amap_poi_search", "amap_route"],
        "constraints": {"days": 1, "season": "winter", "preferences": ["滑雪", "温泉"], "pace": "moderate"},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅：延吉区域旅游线路（1590/1591）",
        "source_url": JILIN_TOUR_URL,
    },
    {
        "category": "plan",
        "question": "延吉市区和图们口岸能安排在同一天吗？要注意什么？",
        "ground_truth": "可以安排为延吉—图们口岸一日游，但应预留往返交通、口岸游览和安检时间。图们口岸属于边境景区，需携带身份证，遵守边境管理规定，不越界、不随意拍摄军事设施；建议提前查好高铁/大巴或包车返程时间，不要把长白山等远距离方向也塞进同一天。",
        "entities": ["延吉", "图们口岸", "身份证", "图们江"],
        "expected_tools": ["amap_route", "train_search"],
        "constraints": {"days": 1, "origin": "延吉", "destination": "图们口岸", "border": True, "required_docs": ["身份证"]},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅 + 延边州政府旅游推荐",
        "source_url": JILIN_TOUR_URL,
        "extra_source_urls": [YANBIAN_GOV_URL],
    },
    {
        "category": "constraint",
        "question": "我只有一天，想同时去长白山北坡和图们口岸，可行吗？",
        "ground_truth": "不建议。长白山北坡位于安图二道白河方向，图们口岸位于图们市边境方向，两地分属不同方向且车程较长，同一天往返会非常赶，也会压缩景区游览和安检时间。建议拆成两天：一天长白山北坡，一天图们口岸或延吉市区；长白山能否看到天池还受天气影响。",
        "entities": ["长白山北坡", "图们口岸", "二道白河", "天池"],
        "expected_tools": ["amap_route"],
        "constraints": {"days": 1, "destinations": ["长白山北坡", "图们口岸"], "feasible": False},
        "difficulty": "hard",
        "source_title": "延边州人民政府：延边州有什么旅游景点推荐吗",
        "source_url": YANBIAN_GOV_URL,
    },
    {
        "category": "constraint",
        "question": "去防川景区需要带什么？有哪些边境注意事项？",
        "ground_truth": "防川景区位于珲春市敬信镇，地处中、朝、俄三国交界，前往时务必携带身份证，并按景区和边境管理要求办理通行手续；不要越界，不随意拍摄军事设施，无人机等设备可能受限。建议提前确认景区开放、交通接驳和返程安排。",
        "entities": ["防川景区", "珲春", "敬信镇", "身份证", "龙虎阁"],
        "expected_tools": ["amap_poi_search", "amap_route"],
        "constraints": {"border": True, "required_docs": ["身份证"], "forbidden": ["越界", "随意拍摄军事设施"]},
        "difficulty": "medium",
        "source_title": "延边州人民政府：延边州有什么旅游景点推荐吗",
        "source_url": YANBIAN_GOV_URL,
    },
    {
        "category": "constraint",
        "question": "海兰明珠塔现在开放吗？我想直接去高空观景台。",
        "ground_truth": "海兰明珠塔2025年4月开放时设有32层“海兰之眼”观景台、玻璃栈道、高空蹦极等项目，但延吉市文广旅局2026年10月8日公告显示，海兰明珠景区启动全面升级改造工程，暂停对外开放。因此不能直接承诺当前可登塔，应提示用户出行前查看官方最新公告或电话确认。",
        "entities": ["海兰明珠塔", "海兰之眼", "2026年10月8日", "升级改造"],
        "expected_tools": ["amap_poi_search"],
        "constraints": {"requires_realtime_confirmation": True, "closed_or_changing": True},
        "difficulty": "hard",
        "source_title": "吉林省文化和旅游厅 + 延吉市文广旅局营业调整公告",
        "source_url": JILIN_TOUR_URL,
        "extra_source_urls": [YANJI_WENLV_CHANGE_URL],
    },
]

# ---------------------------------------------------------------------------
# 2) 高德 POI 题模板：按关键词实时搜索，成功后生成结构化 ground_truth
# ---------------------------------------------------------------------------
POI_QUERIES = [
    ("poi", "帮我找延吉的中国朝鲜族民俗园，给我地址和电话。", "中国朝鲜族民俗园", "景点"),
    ("poi", "延吉延边博物馆在哪里？有没有联系电话？", "延边博物馆", "博物馆"),
    ("poi", "帮我查一下延吉帽儿山国家森林公园的地址。", "帽儿山国家森林公园", "景点"),
    ("poi", "延吉恐龙博物馆的地址和电话是什么？", "延吉恐龙博物馆", "博物馆"),
    ("poi", "我想找延吉恐龙王国，帮我查地址和电话。", "延吉恐龙王国", "景点"),
    ("poi", "延吉网红弹幕墙具体在哪里？", "网红弹幕墙", "景点"),
    ("poi", "延吉水上市场在哪里？", "水上市场", "市场"),
    ("poi", "延吉西市场地址是什么？", "西市场", "市场"),
    ("poi", "延吉有哪些冷面店？帮我找几家。", "冷面", "美食"),
    ("poi", "延吉附近有什么烤肉店？", "烤肉", "美食"),
    ("poi", "帮我找延吉的石锅拌饭餐厅。", "石锅拌饭", "美食"),
    ("poi", "延吉米肠店一般在哪里？帮我搜一下。", "米肠", "美食"),
    ("poi", "延吉梦都美民俗旅游度假村在哪里？", "梦都美滑雪场", "景点"),
    ("poi", "图们口岸景区在什么位置？", "图们口岸景区", "景点"),
    ("poi", "珲春防川景区在哪里？", "珲春防川景区", "景点"),
]


def _norm_text(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def load_amap_cache() -> dict[str, Any]:
    if AMAP_CACHE_PATH.exists():
        try:
            with open(AMAP_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_amap_cache(cache: dict[str, Any]) -> None:
    # 缓存路径可能被 YANJI_AMAP_CACHE 重定向到临时目录，因此按实际文件父目录创建。
    AMAP_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(AMAP_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def search_amap_text(keyword: str, city: str = "延吉", timeout: int = 10) -> dict[str, Any]:
    """调用高德 v3 关键字搜索；返回原始 JSON 的精简结果，不伪造字段。

    city 传空字符串时不限制城市，用于图们、珲春等延吉周边目的地。
    """
    if not AMAP_KEY:
        return {"status": "missing_key", "message": "未读取到 AMAP_KEY/GAODE_KEY"}

    url = "https://restapi.amap.com/v3/place/text"
    params = {
        "key": AMAP_KEY,
        "keywords": keyword,
        "extensions": "all",
        "offset": 5,
        "page": 1,
        "output": "json",
    }
    if city:
        params["city"] = city
        params["citylimit"] = "true"
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        data = resp.json()
    except Exception as e:
        return {"status": "request_error", "message": f"{type(e).__name__}: {e}"}

    if str(data.get("status")) != "1":
        return {"status": "api_error", "message": data.get("info") or "高德返回失败", "raw": data}

    pois = []
    for p in data.get("pois", []) or []:
        biz = p.get("biz_ext") or {}
        pois.append({
            "id": p.get("id"),
            "name": p.get("name"),
            "type": p.get("type"),
            "typecode": p.get("typecode"),
            "address": p.get("address"),
            "location": p.get("location"),
            "tel": p.get("tel"),
            "distance": p.get("distance"),
            "rating": biz.get("rating"),
            "cost": biz.get("cost"),
            "business_hours": biz.get("business_hours"),
        })
    return {"status": "ok", "count": len(pois), "pois": pois}


def pick_best_poi(pois: list[dict[str, Any]], keyword: str) -> dict[str, Any] | None:
    """优先选择名称包含关键词的景点/口岸，避免把停车场、售票处、旅行社当成主 POI。"""
    if not pois:
        return None
    key = _norm_text(keyword)
    bad_words = ("停车场", "售票处", "公交站", "旅行社", "酒店", "加油站", "服务区", "水族馆")
    good_types = ("风景名胜", "旅游景点", "过境口岸", "公园广场", "运动场馆", "游乐场")

    def score(p: dict[str, Any]) -> tuple[int, int, int]:
        name = _norm_text(p.get("name"))
        ptype = str(p.get("type") or "")
        contains = 1 if key and key in name else 0
        good_type = 1 if any(t in ptype for t in good_types) else 0
        bad = 1 if any(w in name for w in bad_words) else 0
        # 排序目标：名称命中 > 类型合适 > 非配套设施；同分时保留高德原顺序。
        return (contains, good_type, -bad)

    candidates = [p for p in pois if not any(w in _norm_text(p.get("name")) for w in bad_words)]
    pool = candidates or pois
    return sorted(pool, key=score, reverse=True)[0]


def build_poi_records(amap_limit: int | None, use_amap: bool) -> list[dict[str, Any]]:
    cache = load_amap_cache()
    records: list[dict[str, Any]] = []
    queries = POI_QUERIES if amap_limit is None else POI_QUERIES[:amap_limit]

    for idx, (category, question, keyword, poi_kind) in enumerate(queries, start=1):
        # 图们、珲春属于延边州周边目的地，高德 city 限定为延吉时可能召回不到正确 POI。
        query_city = "延吉"
        if keyword in {"图们口岸景区", "珲春防川景区"}:
            query_city = ""
        cache_key = f"{query_city or '延边'}|{keyword}"
        result: dict[str, Any]
        if use_amap:
            if cache_key in cache:
                result = cache[cache_key]
            else:
                print(f"[高德] {keyword} ...", flush=True)
                result = search_amap_text(keyword, city=query_city)
                cache[cache_key] = result
                save_amap_cache(cache)
                time.sleep(0.45)  # 温和限速，避免触发 QPS/CUQPS 限制
        else:
            result = {"status": "skipped", "message": "已使用 --no-amap 跳过实时请求"}

        base = {
            "category": category,
            "question": question,
            "entities": [keyword, "延吉"],
            "expected_tools": ["amap_poi_search"],
            "constraints": {"city": query_city or "延边", "poi_kind": poi_kind, "requires_real_poi": True},
            "difficulty": "medium",
            "source_title": "高德地图 Web 服务 API（关键字搜索）",
            "source_url": "https://lbs.amap.com/api/webservice/guide/api-advanced/search",
            "accessed_at": ACCESS_DATE,
        }

        if result.get("status") == "ok":
            pois = result.get("pois", [])
            best = pick_best_poi(pois, keyword)
            if best:
                # 实体召回优先使用真实 POI 名；若接口返回名称与关键词不同，两者都保留。
                # 周边目的地（图们/珲春）不应强制加入“延吉”实体，避免召回噪声。
                entities = [keyword]
                if query_city == "延吉":
                    entities.append("延吉")
                if best.get("name") and best["name"] not in entities:
                    entities.insert(0, best["name"])
                gt_lines = [f"高德实时检索到候选 POI：{best.get('name')}。"]
                if best.get("address"):
                    gt_lines.append(f"地址：{best.get('address')}。")
                if best.get("tel"):
                    gt_lines.append(f"电话：{best.get('tel')}。")
                if best.get("location"):
                    gt_lines.append(f"坐标：{best.get('location')}（高德返回，不要手工改写）。")
                if best.get("rating"):
                    gt_lines.append(f"评分：{best.get('rating')}。")
                gt_lines.append("实际营业状态、电话和地址以高德接口及商户当日信息为准。")
                base.update({
                    "ground_truth": "".join(gt_lines),
                    "entities": entities,
                    "amap_query": keyword,
                    "amap_status": "ok",
                    "amap_poi": best,
                    "amap_candidates": pois[:5],
                })
            else:
                base.update({
                    "ground_truth": f"高德接口请求成功，但未返回“{keyword}”候选 POI；评测时应标记为待人工核对，不应编造地址或电话。",
                    "amap_query": keyword,
                    "amap_status": "empty",
                    "amap_candidates": [],
                })
        else:
            base.update({
                "ground_truth": (
                    f"本题需要高德 POI 工具返回真实地址/电话/坐标。当前未取得实时结果（{result.get('status')}：{result.get('message')}）。"
                    "脚本已保留题目和字段，正式评测前请配置 AMAP_KEY 后重新运行，或人工从高德地图/官方渠道补全，禁止虚构。"
                ),
                "amap_query": keyword,
                "amap_status": result.get("status"),
                "amap_error": result.get("message"),
                "amap_candidates": [],
            })
        records.append(base)
    return records


def normalize_record(record: dict[str, Any], seq: int) -> dict[str, Any]:
    """统一字段顺序，补齐 eval_rag.py 必需字段。"""
    out: dict[str, Any] = {
        "id": f"yj_real_{seq:03d}",
        "category": record.get("category", "fact"),
        "question": str(record.get("question", "")).strip(),
        "ground_truth": str(record.get("ground_truth", "")).strip(),
        "entities": record.get("entities") or [],
    }
    # 扩展字段放在后面，不影响原 eval_rag.py 读取
    for key in [
        "expected_tools", "constraints", "difficulty", "source_title", "source_url",
        "extra_source_urls", "accessed_at", "amap_query", "amap_status", "amap_error",
        "amap_poi", "amap_candidates",
    ]:
        if key in record:
            out[key] = record[key]
    out["accessed_at"] = record.get("accessed_at", ACCESS_DATE)
    return out


def validate(records: list[dict[str, Any]]) -> None:
    assert records, "评测集为空"
    ids = [r["id"] for r in records]
    assert len(ids) == len(set(ids)), "id 重复"
    for r in records:
        assert r["question"], f"{r['id']} question 为空"
        assert r["ground_truth"], f"{r['id']} ground_truth 为空"
        assert isinstance(r["entities"], list) and r["entities"], f"{r['id']} entities 为空"
        assert all(isinstance(e, str) and e.strip() for e in r["entities"]), f"{r['id']} entities 含空值"
        assert r.get("source_url"), f"{r['id']} 缺少 source_url"
        if r["category"] == "poi" and r.get("amap_status") == "ok":
            poi = r.get("amap_poi") or {}
            assert poi.get("name"), f"{r['id']} 高德 POI 缺少 name"
            assert poi.get("location"), f"{r['id']} 高德 POI 缺少 location"


def main() -> None:
    ap = argparse.ArgumentParser(description="生成延吉文旅真实数据评测集")
    ap.add_argument("--no-amap", action="store_true", help="跳过高德实时请求，只生成官方事实/行程题和 POI 模板")
    ap.add_argument("--amap-limit", type=int, default=None, help="只请求前 N 条高德 POI 题（调试用）")
    ap.add_argument("--out", default=str(OUT_PATH), help="输出 JSON 路径")
    args = ap.parse_args()

    EVAL_DIR.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, Any]] = []
    for item in OFFICIAL_RECORDS:
        records.append({**item, "accessed_at": ACCESS_DATE})

    records.extend(build_poi_records(args.amap_limit, use_amap=not args.no_amap))

    normalized = [normalize_record(r, i + 1) for i, r in enumerate(records)]
    validate(normalized)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)

    from collections import Counter
    cat_cnt = Counter(r["category"] for r in normalized)
    amap_cnt = Counter(r.get("amap_status", "official") for r in normalized if r["category"] == "poi")

    print(f"已生成：{out_path}")
    print(f"总条数：{len(normalized)}")
    print(f"分类统计：{dict(cat_cnt)}")
    print(f"高德 POI 状态：{dict(amap_cnt)}")
    print(f"字段：{list(normalized[0].keys())}")
    print("\n样例：")
    print(json.dumps(normalized[0], ensure_ascii=False, indent=2)[:1600])


if __name__ == "__main__":
    main()
