# -*- coding: utf-8 -*-
"""#15c 静态检查（PG/Redis 镜像拉取失败时的 static_only 路径）。

在 root 辅助容器内运行（-v <project-root>:/geo）：
  python /geo/eval/_dist_static_check.py
检查项：
  1) 两份 compose YAML 可解析、postgres/redis 位于 distributed profile、健康检查/卷声明；
  2) docker/postgres/init/01_init.sql 与 core/store.py 的 _PG_SCHEMA 逐表逐列对齐；
  3) requirements.optional.txt 条目；
  4) .env.example 含 #23 全部新配置键。
结果写 /geo/eval/_dist_static_check.json 并打印。
"""
import json
import re
import datetime
from pathlib import Path

import yaml

ROOT = Path("/geo")
out = {"task": "#15c static checks (live pull blocked)", "timestamp": datetime.datetime.now().astimezone().isoformat()}

# ---------- 1. compose ----------
doc = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
ov = yaml.safe_load((ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8"))
svcs = doc.get("services", {})
pg = svcs.get("postgres", {})
rd = svcs.get("redis", {})
out["checks"] = {
    "compose": {
        "main_services": sorted(svcs.keys()),
        "postgres_image": pg.get("image"),
        "redis_image": rd.get("image"),
        "postgres_profiles": pg.get("profiles"),
        "redis_profiles": rd.get("profiles"),
        "postgres_healthcheck": bool(pg.get("healthcheck")),
        "redis_healthcheck": bool(rd.get("healthcheck")),
        "postgres_ports": pg.get("ports"),
        "redis_ports": rd.get("ports"),
        "top_volumes": sorted((doc.get("volumes") or {}).keys()),
        "override_services": sorted((ov.get("services") or {}).keys()),
    }
}

# ---------- 2. SQL vs _PG_SCHEMA ----------
store_text = (ROOT / "core/store.py").read_text(encoding="utf-8")
sql_text = (ROOT / "docker/postgres/init/01_init.sql").read_text(encoding="utf-8")
m = re.search(r"_PG_SCHEMA\s*=\s*('''|\"\"\")(.*?)\1", store_text, re.S)
pg_block = m.group(2) if m else store_text


def extract_tables(text):
    tables = {}
    for tm in re.finditer(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\((.*?)\)\s*;",
        text, re.S | re.I,
    ):
        name = tm.group(1).lower()
        cols = {}
        for line in tm.group(2).splitlines():
            line = line.strip().rstrip(",")
            if not line or line.upper().startswith(("PRIMARY KEY", "FOREIGN KEY", "UNIQUE", "CHECK", "CONSTRAINT")):
                continue
            cm = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z]+(?:\s*\([^)]*\))?)", line)
            if cm:
                cols[cm.group(1).lower()] = re.sub(r"\s+", " ", cm.group(2)).upper()
        tables[name] = cols
    return tables


pg_schema = extract_tables(pg_block)
sql_schema = extract_tables(sql_text)
rows = []
for t in sorted(set(pg_schema) | set(sql_schema)):
    a = pg_schema.get(t, {})
    b = sql_schema.get(t, {})
    only_pg = sorted(set(a) - set(b))
    only_sql = sorted(set(b) - set(a))
    type_diff = sorted(
        c for c in set(a) & set(b)
        if a[c].split("(")[0].strip() != b[c].split("(")[0].strip()
    )
    rows.append({
        "table": t,
        "in_store_schema": t in pg_schema,
        "in_init_sql": t in sql_schema,
        "columns_store": sorted(a),
        "columns_sql": sorted(b),
        "only_in_store": only_pg,
        "only_in_sql": only_sql,
        "type_diff": type_diff,
        "match": bool(t in pg_schema and t in sql_schema and not only_pg and not only_sql and not type_diff),
    })
out["checks"]["schema_alignment"] = {
    "tables": rows,
    "all_match": len(rows) >= 5 and all(r["match"] for r in rows),
}

# ---------- 3. requirements.optional.txt ----------
req = (ROOT / "requirements.optional.txt").read_text(encoding="utf-8")
pkgs = [ln.strip() for ln in req.splitlines() if ln.strip() and not ln.strip().startswith("#")]
out["checks"]["requirements_optional"] = {"entries": pkgs, "count": len(pkgs)}

# ---------- 4. .env.example ----------
env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
keys = [
    ln.split("=", 1)[0].strip()
    for ln in env_ex.splitlines()
    if ln.strip() and not ln.strip().startswith("#") and "=" in ln
]
need = ["STATE_BACKEND", "DATABASE_URL", "STATE_LOCK_BACKEND", "REDIS_URL",
        "AUTH_ENABLED", "AUTH_TOKEN", "AUTH_JWT_SECRET"]
out["checks"]["env_example"] = {"keys": keys, "missing": [k for k in need if k not in keys]}

compose_ok = (
    out["checks"]["compose"]["postgres_profiles"] == ["distributed"]
    and out["checks"]["compose"]["redis_profiles"] == ["distributed"]
    and out["checks"]["compose"]["postgres_healthcheck"]
    and out["checks"]["compose"]["redis_healthcheck"]
)
out["static_only_pass"] = bool(
    compose_ok
    and out["checks"]["schema_alignment"]["all_match"]
    and not out["checks"]["env_example"]["missing"]
)
out["live_smoke_executed"] = False
out["blockers"] = [
    "docker pull postgres:16-alpine / redis:7-alpine 失败：registry-1.docker.io 连接超时（本机无 HTTPS 代理），本机镜像列表无这两个镜像；",
    "因此未启动 geo-smoke-* 容器、未执行 PG 条件 UPDATE...RETURNING 抢占与 Redis SET NX PX+Lua 实跑；",
    "最小解锁：配置可用镜像代理或手动 docker pull 成功后，按 docs/分布式存储迁移指南.md 第 4 节与任务 c.2 步骤实跑。",
]

(ROOT / "eval/_dist_static_check.json").write_text(
    json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps(out, ensure_ascii=False, indent=2))
