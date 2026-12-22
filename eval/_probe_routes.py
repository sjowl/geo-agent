# -*- coding: utf-8 -*-
"""
_probe_routes.py —— #9 审核专项前置校准（只读，不写任何宿主/容器文件）。
容器内运行：
  docker exec -w /app yanji_agent_api python eval_bench/_probe_routes.py
第二批：补充 3.0h 边界候选 + 地理编码坐标调试。
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.agent import get_route_api, get_location_coordinate

PAIRS = [
    ("延吉", "蛟河市"),
    ("延吉", "磐石市"),
    ("延吉", "梅河口市"),
    ("延吉", "白山市"),
    ("延吉", "辽源市"),
    ("延吉", "四平市"),
    ("延吉", "抚顺市"),
    ("延吉", "丹东市"),
    ("延吉", "牡丹江市"),
    ("延吉", "绥芬河市"),
    ("延吉", "珲春市"),
    ("延吉", "图们市"),
    ("延吉", "和龙市"),
    ("延吉", "安图县"),
    ("延吉", "龙井市"),
    ("延吉", "长白山北坡景区"),
    ("延吉", "二道白河镇"),
    ("延吉", "延吉朝阳川国际机场"),
    ("延吉", "延边大学"),
    ("延吉", "中国朝鲜族民俗园"),
    ("延吉", "长春龙嘉国际机场"),
    ("延吉", "敦化市"),
    ("延吉", "汪清县"),
]

print("==== GEOCODE DEBUG ====")
for name in ["沈阳", "牡丹江", "大连", "珲春", "图们", "和龙", "安图", "龙井", "长白山",
             "长白山北坡景区", "中国朝鲜族民俗园", "延边大学", "延吉朝阳川机场", "延吉朝阳川国际机场"]:
    try:
        print(name, "->", get_location_coordinate(name))
    except Exception as e:
        print(name, "GEO_ERROR", repr(e))

print("==== ROUTE PROBE BATCH2 ====")
for o, d in PAIRS:
    t0 = time.time()
    try:
        r = get_route_api(o, d)
    except Exception as e:
        r = {"error": f"probe_exception:{e!r}"}
    dt = round(time.time() - t0, 2)
    row = {"origin": o, "destination": d, "elapsed_s": dt, **r}
    print(json.dumps(row, ensure_ascii=False), flush=True)

print("==== SUMMARY ====")
for o, d in PAIRS:
    pass
