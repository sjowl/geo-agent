# -*- coding: utf-8 -*-
"""
模块 ③④⑤ 不联网自测脚本（无需加载大模型 / 向量库 / 高德 API）。

运行（在项目根 <project-root> 下）：
    .venv\\Scripts\\python.exe eval\\_selftest_modules.py

覆盖：
  ③ core/routing.py  rule_route   双轨路由（白名单 / 正则 / 兜底）
  ⑤ core/tools.py    safe_parse_json  JSON 安全解析
  ④ core/tools.py    validate_plan    预算 / 通勤 / 时间窗 / 点位数量物理校验
"""
import sys
import os

# 把项目根目录加入 sys.path，保证 `from core.xxx import ...` 可用
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from core.routing import rule_route
from core.tools import safe_parse_json, validate_plan, extract_constraints


def line(t=""):
    print(t)


line("===== (3) 双轨路由 rule_route =====")
route_cases = [
    "你好",
    "您好呀",
    "hi",
    "谢谢",
    "再见",
    "延吉天气怎么样",
    "明天延吉会不会下雨",
    "延吉天气好的景点推荐",
    "帮我规划一个三天的延吉行程，预算2000",
    "延吉有什么好玩的美食",
]
for q in route_cases:
    r = rule_route(q)
    if r is None:
        line(f"[LLM兜底] {q}")
    else:
        reply = str(r.get("direct_reply"))[:24]
        line(f"[{r['intent']}/{r['rule']}] {q} -> {reply} | date={r.get('query_date')} | {r['elapsed_ms']:.3f}ms")

line("")
line("===== (5) JSON 安全解析 safe_parse_json =====")
line(str(safe_parse_json('```json\n{"a": 1}\n```')))
line(str(safe_parse_json('{"b": 2}')))
line(str(safe_parse_json('前缀文字 {"c": 3} 后缀')))
line(str(safe_parse_json('不是json', default={"error": "fallback"})))

line("")
line("===== (4) 物理校验 validate_plan =====")
# 1) 正常方案
ok_plan = {"stops": [{"name": "延吉公园", "stay_min": 60}, {"name": "延边博物馆", "stay_min": 90}]}
ok_amap = {"taxi_fee": 30, "distances": [2.5, 3.1], "durations_min": [10, 12]}
r1 = validate_plan(ok_plan, budget=500, amap_data=ok_amap,
                   time_window={"start": "09:00", "end": "18:00"}, person_num=2)
line(f"[正常] ok={r1['ok']} cost={r1['total_cost']} min={r1['total_minutes']} "
     f"stops={r1['stop_count']} errors={r1['errors']} warnings={r1['warnings']}")

# 2) 超预算
bad_amap = {"taxi_fee": 600, "distances": [10], "durations_min": [20]}
r2 = validate_plan(ok_plan, budget=500, amap_data=bad_amap, time_window=None)
line(f"[超预算] ok={r2['ok']} errors={r2['errors']}")

# 3) 时间窗超限
long_plan = {"stops": [{"name": "A", "stay_min": 120}, {"name": "B", "stay_min": 120}, {"name": "C", "stay_min": 120}]}
long_amap = {"taxi_fee": 20, "distances": [2, 2, 2], "durations_min": [10, 10, 10]}
r3 = validate_plan(long_plan, budget=500, amap_data=long_amap,
                   time_window={"start": "09:00", "end": "12:00"})
line(f"[时间窗] ok={r3['ok']} min={r3['total_minutes']} errors={r3['errors']}")

# 4) 单日点位过多
many = {"stops": [{"name": f"S{i}", "stay_min": 30} for i in range(7)]}
r4 = validate_plan(many, budget=9999,
                    amap_data={"taxi_fee": 10, "distances": [1] * 6, "durations_min": [5] * 6},
                    time_window=None)
line(f"[点位过多] ok={r4['ok']} stops={r4['stop_count']} errors={r4['errors']}")

# 5) strict 模式应抛异常
try:
    validate_plan(ok_plan, budget=10, amap_data=bad_amap, strict=True)
    line("[strict] 未抛异常（异常！）")
except ValueError as e:
    line(f"[strict] 已按预期抛 ValueError: {e}")

line("")
line("===== (4-补) 行程约束解析 extract_constraints =====")
constraint_cases = [
    ("帮我规划三天延吉行程，预算2000元，早上9点到下午6点",
     {"budget_limit": 2000.0, "time_window": {"start": "09:00", "end": "18:00"}}),
    ("预算5000，9:00-18:00 玩",
     {"budget_limit": 5000.0, "time_window": {"start": "09:00", "end": "18:00"}}),
    ("不超过1500块，上午10点到晚上8点",
     {"budget_limit": 1500.0, "time_window": {"start": "10:00", "end": "20:00"}}),
    ("2000元以内，10:30-14:00",
     {"budget_limit": 2000.0, "time_window": {"start": "10:30", "end": "14:00"}}),
    ("延吉有什么好玩的", {}),
    ("玩3天", {}),
    ("花费3小时逛公园", {}),
]
_cfail = 0
for q, expect in constraint_cases:
    got = extract_constraints(q)
    ok = got == expect
    if not ok:
        _cfail += 1
    line(f"[{'OK' if ok else 'FAIL'}] {q} -> {got} (期望 {expect})")
if _cfail:
    raise AssertionError(f"约束解析有 {_cfail} 条用例未通过")

line("")
line("自测完成。")
