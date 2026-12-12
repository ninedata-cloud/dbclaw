"""Read-only SQL ablations against an owned completed metric benchmark."""
import argparse
import asyncio
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.benchmark_metric_stores import SCHEMA, Server


def normalized(rows):
    def value(v):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return v
        return v
    return sorted(tuple(value(v) for v in row) for row in rows)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-dir", type=Path, required=True)
    opts = parser.parse_args()
    root = opts.benchmark_dir.resolve()
    assert any(root.is_relative_to(p.resolve()) for p in (Path('/tmp'), Path(tempfile.gettempdir())))
    assert root.name.startswith("dbclaw-metric-benchmark")
    args = argparse.Namespace(**json.loads((root / "environment.json").read_text())["parameters"])
    for key in ("wodenbase_binary", "postgres_bin", "work_dir"):
        setattr(args, key, Path(getattr(args, key)))
    assert json.loads((root / "wodenbase/report.json").read_text())["completed"]
    server = Server("wodenbase", args, root / "wodenbase")
    identity_path = root / "binaries.json"
    identity = json.loads(identity_path.read_text()) if identity_path.is_file() else {}
    report = {"queries": [], "source_revision": identity.get("wodenbase_source_commit"), "binary_identity": identity.get("wodenbase")}
    conn = None
    output = root / "latest_diagnosis.json"
    try:
        report["startup"] = await server.start("latest_diagnosis")
        report["server_pid"] = server.proc.pid
        conn = await server.raw_connect(SCHEMA)
        async with conn.cursor() as cur:
            await cur.execute("SET SESSION max_execution_time=10000")
            await cur.execute("SELECT COUNT(*) FROM datasource_metric")
            report["metric_rows"] = (await cur.fetchone())[0]
        fields = "JSON_EXTRACT(m.data,'$.cpu_usage') AS cpu_usage, JSON_EXTRACT(m.data,'$.qps') AS qps, JSON_EXTRACT(m.data,'$.connections_active') AS connections_active"
        tail = "AND m.metric_type='db_status' ORDER BY m.collected_at DESC,m.id DESC LIMIT 1"
        typed = "__TYPED_CONST(1, '[\"Long\",1,null,null,null,null,null,null,2]')"
        oracle, oracle_ids = [], []
        for sid in range(1, 101):
            async with conn.cursor() as cur:
                await cur.execute(f"SELECT m.id,{fields} FROM datasource_metric m WHERE m.datasource_id={sid} {tail}")
                row = await cur.fetchone()
                oracle_ids.append((sid, row[0]))
                oracle.append((sid, *row[1:]))
        oracle = normalized(oracle)
        oracle_ids = normalized(oracle_ids)

        async def counters():
            out = {}
            async with conn.cursor() as cur:
                for name in ("Handler_read_rnd_next", "Innodb_rows_read"):
                    await cur.execute(f"SHOW SESSION STATUS LIKE '{name}'")
                    rows = await cur.fetchall()
                    if rows:
                        out[name] = int(rows[0][1])
            return out

        async def run(label, sql, expected, repetitions=1, plan=False):
            record = {"label": label, "sql": sql, "timings_ms": []}
            if plan:
                try:
                    async with conn.cursor() as cur:
                        await cur.execute("EXPLAIN " + sql)
                        record["plan"] = {"columns": [d[0] for d in cur.description], "rows": await cur.fetchall()}
                except Exception as exc:
                    record["explain_error"] = repr(exc)
            for _ in range(repetitions):
                before = await counters()
                started = time.perf_counter()
                try:
                    async with conn.cursor() as cur:
                        await cur.execute(sql)
                        got = await cur.fetchall()
                    elapsed = (time.perf_counter() - started) * 1000
                    assert normalized(got) == expected, (label, got[:2], expected[:2])
                    record["timings_ms"].append(round(elapsed, 3))
                    record["rows_returned"] = len(got)
                    record["correct"] = True
                except AssertionError:
                    raise
                except Exception as exc:
                    record["error"] = repr(exc)
                    record["failed_after_ms"] = round((time.perf_counter() - started) * 1000, 3)
                after = await counters()
                record.setdefault("scan_counters", []).append({k: after[k] - before[k] for k in before if k in after})
                if record.get("error"):
                    break
            if record["timings_ms"]:
                record["median_ms"] = round(statistics.median(record["timings_ms"]), 3)
            report["queries"].append(record)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
            print(label, record.get("median_ms"), record.get("scan_counters"), record.get("error", "PASS"), flush=True)
            return record

        await run("literal_point", f"SELECT 1,{fields} FROM datasource_metric m WHERE m.datasource_id=1 {tail}", oracle[:1], 5, True)
        await run("typed_constant_point", f"SELECT 1,{fields} FROM datasource_metric m WHERE m.datasource_id={typed} {tail}", oracle[:1], 3, True)
        await run("typed_plus_literal_point", f"SELECT 1,{fields} FROM datasource_metric m WHERE m.datasource_id={typed} AND m.datasource_id=1 {tail}", oracle[:1], 3, True)

        def lateral(n, inner_fields=fields, outer="x.cpu_usage,x.qps,x.connections_active", extra=""):
            return (f"SELECT d.id,{outer} FROM (SELECT id FROM datasource WHERE is_deleted=false AND id<={n}) d "
                    f"JOIN LATERAL (SELECT {inner_fields} FROM datasource_metric m "
                    f"WHERE m.datasource_id=d.id {extra} {tail}) x ON true")
        for n in (1, 5, 20):
            await run(f"lateral_json_{n}", lateral(n), oracle[:n])
        await run("lateral_one_plus_literal", lateral(1, extra="AND m.datasource_id=1"), oracle[:1], 3)
        await run("lateral_id_only_20", lateral(20, "m.id AS mid", "x.mid"), oracle_ids[:20])
        outside = "JSON_EXTRACT(x.data,'$.cpu_usage'),JSON_EXTRACT(x.data,'$.qps'),JSON_EXTRACT(x.data,'$.connections_active')"
        await run("lateral_json_outside_20", lateral(20, "m.data AS data", outside), oracle[:20])

        # Same statement/transaction view, constant bounds per UNION branch.
        branches = [f"(SELECT {sid} AS datasource_id,{fields} FROM datasource_metric m WHERE m.datasource_id={sid} {tail})" for sid in range(1, 101)]
        await run("literal_union_100", " UNION ALL ".join(branches), oracle, 5)

        # Collect a native CPU stack sample while the original 100-source shape
        # executes. Its cost is diagnostic only, not a clean latency sample.
        original = f"SELECT d.id,x.cpu_usage,x.qps,x.connections_active FROM datasource d JOIN LATERAL (SELECT {fields} FROM datasource_metric m WHERE m.datasource_id=d.id {tail}) x ON true WHERE d.is_deleted=false"
        task = asyncio.create_task(run("original_lateral_100_profiled", original, oracle))
        await asyncio.sleep(.2)
        if not task.done():
            profile = await asyncio.create_subprocess_exec("/usr/bin/sample", str(server.proc.pid), "2", "1", "-file", str(root / "latest_cpu_sample.txt"), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            stdout, _ = await profile.communicate()
            report["profile"] = {"returncode": profile.returncode, "output": stdout.decode()[-1000:]}
        else:
            report["profile"] = {"skipped": "query completed before the sampling window; no idle-process profile used"}
        await task
        report["completed"] = True
    finally:
        if conn:
            conn.close()
        await server.stop()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    await inspect_postgres(root, args, report)


async def inspect_postgres(root, args, report):
    server = Server("postgresql", args, root / "postgresql")
    conn = None
    try:
        report["postgresql_startup"] = await server.start("latest_diagnosis")
        conn = await server.raw_connect(SCHEMA)
        sql = """SELECT d.id,x.cpu_usage,x.qps,x.connections_active
        FROM datasource d JOIN LATERAL (
            SELECT m.data['cpu_usage'] AS cpu_usage,m.data['qps'] AS qps,
                   m.data['connections_active'] AS connections_active
            FROM datasource_metric m
            WHERE m.datasource_id=d.id AND m.metric_type='db_status'
            ORDER BY m.collected_at DESC,m.id DESC LIMIT 1
        ) x ON true WHERE d.is_deleted=false"""
        plans = []
        for _ in range(2):
            value = await conn.fetchval("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + sql)
            plans.append(json.loads(value) if isinstance(value, str) else value)
        report["postgresql_analyze"] = {"sql": sql, "plans": plans}
        print("PostgreSQL EXPLAIN ANALYZE captured", flush=True)
    finally:
        if conn:
            await conn.close()
        await server.stop()
        (root / "latest_diagnosis.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    asyncio.run(main())
