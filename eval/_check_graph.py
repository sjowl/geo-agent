# -*- coding: utf-8 -*-
"""
图构建 + 双轨路由端到端冒烟检查（不启动常驻服务、不调用大模型）。

阶段A：import core.agent 触发 builder.compile()，校验节点注册；
       若节点未注册 / add_edge 指向不存在的节点 / 导入缺失，compile 阶段会直接抛异常。
阶段B：静态核对关键 add_edge 接线（不依赖不同 langgraph 版本的 graph.edges API）。
阶段C：复用已编译 graph，经 fastapi_server.run_graph_sync 跑两条纯本地高频短句
       （你好 / 谢谢），验证“规则白名单 -> answer 短路 -> FastAPI 取答案”全链路；
       这两条走 direct_reply 短路，不调用大模型、不检索、不联网。

运行（在项目根 <project-root> 下）：
    .venv\\Scripts\\python.exe eval\\_check_graph.py

说明：import core.agent 会按 core.rag 顶层逻辑加载本地 BGE 模型与 Chroma 向量库，首次较慢；
若出现 hf-mirror 429 限流提示，模型权重仍会从本地缓存加载，不影响本检查。
"""
import sys
import os
import re
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)


def main():
    # ---------- 阶段A：图构建 / 编译 ----------
    import core.agent as a

    g = a.graph
    nodes = sorted(g.nodes)
    print("GRAPH_BUILD_OK")
    print("NODES:", nodes)
    for must in ("router", "rag_search_node", "constraint_parse", "memory_filter",
                 "budget_check", "timeline_plan", "plan_validate", "answer",
                 "memory_extract", "weather_only_node", "tool_node"):
        assert must in nodes, f"图中缺少节点: {must}"

    # ---------- 阶段B：静态核对关键边 ----------
    src = open(os.path.join(_ROOT, "core", "agent.py"), encoding="utf-8").read()

    def has_edge(s, d):
        # 目标端点允许带引号（"answer"）或为常量（END 不带引号）
        pat = r'add_edge\(\s*["\']%s["\']\s*,\s*["\']?%s["\']?' % (re.escape(s), re.escape(d))
        return re.search(pat, src) is not None

    edge_checks = [
        ("rag_search_node", "constraint_parse"),
        # #P2-3：constraint_parse → memory_filter 改为条件边（规划问题才走重链路），
        # 这里改为校验条件边函数存在 + memory_filter 仍接在预算链前面
        ("memory_filter", "budget_check"),
        ("budget_check", "timeline_plan"),
        ("timeline_plan", "plan_validate"),
        ("plan_validate", "answer"),
        ("weather_only_node", "answer"),
        ("weather_filter", "answer"),
        ("answer", "memory_extract"),
        ("memory_extract", "END"),
    ]
    for s, d in edge_checks:
        ok = has_edge(s, d)
        print(f"EDGE {s} -> {d}: {ok}")
        assert ok, f"缺少接线边: {s} -> {d}"
    assert "def after_constraint" in src and "needs_planning_chain" in src, \
        "缺少 #P2-3 条件边（constraint_parse -> memory_filter/answer）"

    # ---------- 阶段C：双轨短路端到端（纯本地）----------
    import fastapi_server
    from core.routing import rule_route

    for q in ("你好", "谢谢"):
        rule = rule_route(q)
        assert rule is not None and rule.get("direct_reply"), f"规则未命中: {q}"
        out = fastapi_server.run_graph_sync(q, {})
        # run_graph_sync 现在返回 dict（answer/map_url/review_required/citations…）
        ans = out.get("answer", "") if isinstance(out, dict) else str(out)
        print(f"[E2E] {q!r} -> {ans!r}")
        assert ans and rule["direct_reply"] in ans, f"端到端未返回规则短路话术: {q}"

    print("E2E_ROUTE_OK")
    print("CHECK_DONE")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("CHECK_FAIL")
        traceback.print_exc()
        sys.exit(1)
