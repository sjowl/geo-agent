# -*- coding: utf-8 -*-
"""#15b 可选鉴权隔离冒烟（在 --rm 临时容器内运行，挂载 <project-root>:/app）。

设计：
- 父进程按用例逐个 spawn 子进程（sys.executable __file__ --child），每个子进程在
  import fastapi_server 之前注入该用例的 AUTH_* 环境变量，避免模块级全局污染
  （fastapi_server 在 import 时读取 AUTH_ENABLED/AUTH_TOKEN/AUTH_JWT_SECRET）。
- 子进程用 fastapi.testclient.TestClient 打隔离请求，回传 CASE_RESULT JSON 行。
- 父进程汇总断言并写 /app/eval/distributed_smoke_auth.json（即宿主 <project-root>\\eval\\）。

用例覆盖：
1. AUTH_ENABLED=false 无 token：GET /reviews/pending、POST /chat 空体 → 均不得 401/403；
2. 开启 + 无 token → 401；
3. 开启 + 错误 Bearer → 401；
4. 开启 + 过期 JWT（HS256，exp 过去）→ 401；
5. 开启 + 合法 JWT 但 scope 不含目标 review_id（POST /chat 带 review_id）→ 403；
6. 开启 + scope=* 合法 JWT：GET /reviews/pending 放行、POST /chat 仅过鉴权（缺字段 422）；
7. 静态 token：正确放行、错误 401。

注意：本脚本不 restart 现网 yanji_agent_api；所有请求只在临时容器进程内的 TestClient 发生。
"""
import os
import sys
import json
import time
import subprocess
import datetime

OUT_JSON = "/app/eval/distributed_smoke_auth.json"
IMAGE_ID = os.environ.get("SMOKE_IMAGE_ID", "yanji-geo-agent:latest")
CONTAINER_MODE = os.environ.get("SMOKE_CONTAINER", "--rm temp (<project-root>:/app)")

# 临时容器离线兜底：模型缓存由 docker run -v <project-root>\model_cache:/root/.cache 挂载；
# 禁止 transformers 联网（本轮实测 hf-mirror 429 限流会让 import fastapi_server 崩溃）。
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

FUTURE_EXP = int(time.time()) + 3600
PAST_EXP = int(time.time()) - 3600


def _jwt(payload, secret="smoke-secret"):
    import jwt  # 临时容器 pip install PyJWT
    return jwt.encode(payload, secret, algorithm="HS256")


def build_cases():
    expired = _jwt({"sub": "u-exp", "exp": PAST_EXP})
    scoped = _jwt({"sub": "u-scoped", "exp": FUTURE_EXP, "scopes": ["reviews:read"]})
    wildcard = _jwt({"sub": "u-wild", "exp": FUTURE_EXP, "scopes": ["*"]})
    return [
        {
            "name": "disabled_no_token_pending",
            "env": {"AUTH_ENABLED": "false"},
            "request": {"method": "GET", "path": "/reviews/pending"},
            "expect": {"not_in": [401, 403]},
        },
        {
            "name": "disabled_no_token_chat_validation",
            "env": {"AUTH_ENABLED": "false"},
            "request": {"method": "POST", "path": "/chat", "json": {}},
            "expect": {"not_in": [401, 403]},
        },
        {
            "name": "enabled_missing_token",
            "env": {"AUTH_ENABLED": "true"},
            "request": {"method": "GET", "path": "/reviews/pending"},
            "expect": {"status_in": [401]},
        },
        {
            "name": "enabled_bad_token",
            "env": {"AUTH_ENABLED": "true", "AUTH_TOKEN": "static-secret-x"},
            "request": {"method": "GET", "path": "/reviews/pending",
                        "headers": {"Authorization": "Bearer garbage.token.xxx"}},
            "expect": {"status_in": [401]},
        },
        {
            "name": "enabled_expired_jwt",
            "env": {"AUTH_ENABLED": "true", "AUTH_JWT_SECRET": "smoke-secret"},
            "request": {"method": "GET", "path": "/reviews/pending",
                        "headers": {"Authorization": "Bearer " + expired}},
            "expect": {"status_in": [401]},
        },
        {
            "name": "enabled_jwt_scope_forbidden_chat",
            "env": {"AUTH_ENABLED": "true", "AUTH_JWT_SECRET": "smoke-secret"},
            "request": {"method": "POST", "path": "/chat",
                        "headers": {"Authorization": "Bearer " + scoped},
                        "json": {"session_id": "s-smoke", "query": "x", "review_id": "r-other"}},
            "expect": {"status_in": [403]},
        },
        {
            "name": "enabled_jwt_wildcard_pass_pending",
            "env": {"AUTH_ENABLED": "true", "AUTH_JWT_SECRET": "smoke-secret"},
            "request": {"method": "GET", "path": "/reviews/pending",
                        "headers": {"Authorization": "Bearer " + wildcard}},
            "expect": {"not_in": [401, 403]},
        },
        {
            "name": "enabled_jwt_wildcard_chat_passes_auth",
            "env": {"AUTH_ENABLED": "true", "AUTH_JWT_SECRET": "smoke-secret"},
            "request": {"method": "POST", "path": "/chat",
                        "headers": {"Authorization": "Bearer " + wildcard},
                        "json": {"review_id": "r-ok"}},
            "expect": {"not_in": [401, 403]},
        },
        {
            "name": "static_token_correct_pass",
            "env": {"AUTH_ENABLED": "true", "AUTH_TOKEN": "static-secret-x"},
            "request": {"method": "GET", "path": "/reviews/pending",
                        "headers": {"Authorization": "Bearer static-secret-x"}},
            "expect": {"not_in": [401, 403]},
        },
        {
            "name": "static_token_wrong_401",
            "env": {"AUTH_ENABLED": "true", "AUTH_TOKEN": "static-secret-x"},
            "request": {"method": "GET", "path": "/reviews/pending",
                        "headers": {"Authorization": "Bearer wrong-token"}},
            "expect": {"status_in": [401]},
        },
    ]


def child_main():
    """子进程：按 CASE_SPEC 发单个 TestClient 请求并打印 CASE_RESULT。"""
    spec = json.loads(os.environ["CASE_SPEC"])
    from fastapi.testclient import TestClient
    import fastapi_server as fs  # noqa: F401（导入即按本进程环境变量完成鉴权配置）
    client = TestClient(fs.app)
    req = spec["request"]
    kwargs = {"headers": req.get("headers", {})}
    if "json" in req:
        kwargs["json"] = req["json"]
    resp = getattr(client, req["method"].lower())(req["path"], **kwargs)
    print("CASE_RESULT " + json.dumps({
        "status": resp.status_code,
        "body_excerpt": resp.text[:800],
    }, ensure_ascii=False))
    sys.exit(0)


def run_case(case):
    env = dict(os.environ)
    env.update(case["env"])
    env["CASE_SPEC"] = json.dumps(case, ensure_ascii=False)
    t0 = time.time()
    try:
        p = subprocess.run(
            [sys.executable, __file__, "--child"],
            capture_output=True, text=True, env=env, cwd="/app", timeout=120,
            encoding="utf-8", errors="replace",
        )
        dur = round(time.time() - t0, 2)
        line = ""
        for ln in (p.stdout or "").splitlines():
            if ln.startswith("CASE_RESULT "):
                line = ln[len("CASE_RESULT "):]
                break
        if not line:
            return {
                "name": case["name"], "env": case["env"], "request": case["request"],
                "expected": case["expect"], "actual_status": None,
                "actual_body_excerpt": "", "pass": False,
                "detail": "child 未返回 CASE_RESULT；exit=%s stderr_tail=%s" % (
                    p.returncode, (p.stderr or "")[-1200:]),
                "duration_s": dur,
            }
        got = json.loads(line)
        status = got.get("status")
        if "status_in" in case["expect"]:
            ok = status in case["expect"]["status_in"]
            rule = "status in %s" % case["expect"]["status_in"]
        else:
            ok = status not in case["expect"]["not_in"]
            rule = "status not in %s" % case["expect"]["not_in"]
        return {
            "name": case["name"], "env": case["env"], "request": case["request"],
            "expected": case["expect"], "actual_status": status,
            "actual_body_excerpt": got.get("body_excerpt", ""),
            "pass": bool(ok), "detail": "assert %s -> %s" % (rule, "PASS" if ok else "FAIL"),
            "duration_s": dur,
            "child_exit_code": p.returncode,
        }
    except subprocess.TimeoutExpired:
        return {
            "name": case["name"], "env": case["env"], "request": case["request"],
            "expected": case["expect"], "actual_status": None,
            "actual_body_excerpt": "", "pass": False,
            "detail": "child timeout 120s", "duration_s": round(time.time() - t0, 2),
        }
    except Exception as e:  # noqa: BLE001
        return {
            "name": case["name"], "env": case["env"], "request": case["request"],
            "expected": case["expect"], "actual_status": None,
            "actual_body_excerpt": "", "pass": False,
            "detail": "parent error: %r" % e, "duration_s": round(time.time() - t0, 2),
        }


def main():
    if "--child" in sys.argv:
        child_main()
        return
    versions = {}
    for mod in ("jwt", "httpx", "fastapi", "starlette"):
        try:
            m = __import__(mod)
            versions[mod] = getattr(m, "__version__", "unknown")
        except Exception as e:  # noqa: BLE001
            versions[mod] = "MISSING:%r" % e
    cases = build_cases()
    results = []
    for c in cases:
        r = run_case(c)
        results.append(r)
        print("[%s] %s -> %s" % ("PASS" if r["pass"] else "FAIL", r["name"], r.get("actual_status")))
    all_pass = all(r["pass"] for r in results)
    doc = {
        "task": "#15b distributed auth smoke",
        "timestamp": datetime.datetime.now().astimezone().isoformat(),
        "image_id": IMAGE_ID,
        "container_mode": CONTAINER_MODE,
        "service_restarted_for_23": False,
        "pip_packages_versions": versions,
        "test_client": "fastapi.testclient.TestClient (in-process, no port, no restart of yanji_agent_api)",
        "cases": results,
        "all_pass": all_pass,
        "notes": [
            "AUTH_ENABLED=false 时 _protected_deps() 返回 []，路由零拦截；",
            "JWT 模式要求 PyJWT（仅安装于本 --rm 临时容器，销毁即净，未污染运行容器）；",
            "scope 越权绑定仅在 POST /chat 且请求体携带 review_id 时触发（fastapi_server.py _auth_dependency）；",
            "用例 8 合法 JWT 仅验证鉴权放行，请求体缺 session_id/query，预期在鉴权通过后由 Pydantic 返回 422，不触发 LLM/图执行；",
            "现网 yanji_agent_api 未 restart，本结果不代表现网进程已加载 #23 鉴权代码。",
        ],
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    print("AUTH_SMOKE_DONE all_pass=%s cases=%d" % (all_pass, len(results)))
    print("WROTE " + OUT_JSON)


if __name__ == "__main__":
    main()
