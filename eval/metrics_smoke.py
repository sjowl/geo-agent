# -*- coding: utf-8 -*-
"""#25 /metrics 冒烟（在 yanji_agent_api 容器内跑，直连 127.0.0.1:8000）。

验证点：
  1) GET /metrics 返回 200 且为 Prometheus 文本（含 # HELP / app_uptime_seconds）；
  2) 先打两次 /config/capabilities，再抓 /metrics，http_requests_total 里能看到该路由；
  3) route 标签使用路由模板，不含高基数（不复现 session_id 原值）；
  4) GET /metrics/summary 返回 200，结构里含 uptime_seconds 与 http_total；
  5) /metrics 自身不计数（抓多次不增长）。
结果写 /app/eval_bench/metrics_smoke.json。
"""
import json
import re
import time
import urllib.request

BASE = "http://127.0.0.1:8000"
OUT = "/app/eval_bench/metrics_smoke.json"


def get(path, timeout=10):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def metric_value(text, name, **labels):
    """在 Prometheus 文本里取指定指标（带标签精确匹配）的数值。"""
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        if not line.startswith(name):
            continue
        if labels:
            ok = True
            for k, v in labels.items():
                if ('%s="%s"' % (k, v)) not in line:
                    ok = False
                    break
            if not ok:
                continue
        try:
            return float(line.rsplit(" ", 1)[1])
        except Exception:  # noqa: BLE001
            continue
    return None


def main():
    res = {"task": "#25 metrics smoke", "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "cases": {}}

    # 1) 基础可用性
    st, body = get("/metrics")
    res["cases"]["metrics_200"] = {"pass": st == 200, "status": st}
    res["cases"]["has_help_and_uptime"] = {
        "pass": ("# HELP app_uptime_seconds" in body) and ("app_uptime_seconds" in body)
    }

    before = metric_value(body, "http_requests_total",
                          route="/config/capabilities", status="200") or 0.0

    # 2) 打两次业务请求
    get("/config/capabilities")
    get("/config/capabilities")

    st2, body2 = get("/metrics")
    after = metric_value(body2, "http_requests_total",
                         route="/config/capabilities", status="200") or 0.0
    res["cases"]["request_counter_increments"] = {
        "pass": st2 == 200 and after >= before + 2,
        "before": before, "after": after,
    }

    # 3) 路由模板（无高基数 session_id 原值）
    raw_paths = re.findall(r'route="([^"]+)"', body2)
    bad = [p for p in raw_paths if re.search(r"/sessions/[0-9a-zA-Z_-]{6,}", p)]
    res["cases"]["route_template_labels"] = {"pass": len(bad) == 0, "bad_labels": bad[:5]}

    # 4) 结构化快照
    st3, body3 = get("/metrics/summary")
    ok3 = False
    try:
        j = json.loads(body3)
        ok3 = st3 == 200 and "uptime_seconds" in j and "http_total" in j
    except Exception:  # noqa: BLE001
        ok3 = False
    res["cases"]["summary_json"] = {"pass": ok3, "status": st3}

    # 5) /metrics 自身不计数：连续抓 3 次，http_requests_total 里不应出现 /metrics
    for _ in range(3):
        get("/metrics")
    st4, body4 = get("/metrics")
    self_counted = 'route="/metrics"' in body4
    res["cases"]["metrics_not_self_counted"] = {"pass": not self_counted}

    res["all_pass"] = all(c.get("pass") for c in res["cases"].values())
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    print("METRICS_SMOKE_JSON", OUT, "all_pass=", res["all_pass"])
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
