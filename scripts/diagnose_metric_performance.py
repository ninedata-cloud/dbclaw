"""Ablations of an owned completed metric benchmark; restores its temporary index."""
import argparse
import asyncio
import cProfile
from datetime import timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import pstats
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import insert, select
from scripts.benchmark_metric_stores import Benchmark, Digest, PASSWORD, SCHEMA, Server, TABLES


class Diagnosis:
    def __init__(self, root, args, kind):
        self.root, self.args, self.kind = root, args, kind
        self.server = Server(kind, args, root / kind)
        self.conn = self.engine = None
        self.golden = {}
        self.report = {"engine": kind, "queries": [], "index_experiment": {}}
        self.index_created = False

    async def fetch(self, sql):
        if self.kind == "postgresql":
            rows = await self.conn.fetch(sql)
            return list(rows[0].keys()) if rows else [], [tuple(row) for row in rows]
        async with self.conn.cursor() as cursor:
            await cursor.execute(sql)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            return columns, list(await cursor.fetchall())

    async def execute(self, sql):
        if self.kind == "postgresql":
            return await self.conn.execute(sql)
        async with self.conn.cursor() as cursor:
            await cursor.execute(sql)

    async def counters(self):
        if self.kind != "wodenbase":
            return {}
        out = {}
        for key in ("Handler_read_rnd_next", "Innodb_rows_read"):
            _, rows = await self.fetch(f"SHOW SESSION STATUS LIKE '{key}'")
            if rows:
                out[key] = int(rows[0][1])
        return out

    async def explain(self, sql):
        prefix = "EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " if self.kind == "postgresql" else "EXPLAIN ANALYZE FORMAT=JSON "
        try:
            _, rows = await self.fetch(prefix + sql)
            value = rows[0][0]
            return json.loads(value) if isinstance(value, str) else value
        except Exception as exc:
            return {"error": repr(exc)}

    @staticmethod
    def keys(columns, rows):
        owner = columns.index("datasource_id" if "datasource_id" in columns else "host_id")
        stamp = columns.index("collected_at")
        return [(row[owner], str(row[stamp].replace(tzinfo=None))) for row in rows]

    async def measure(self, name, family, sql, statement=None, repetitions=7):
        columns, rows = await self.fetch(sql)
        keys = self.keys(columns, rows)
        if family not in self.golden:
            self.golden[family] = keys
        assert keys == self.golden[family], (name, len(keys), len(self.golden[family]))
        record = {"name": name, "family": family, "sql": sql, "rows": len(rows)}
        before = await self.counters()
        raw, decode = [], []
        for _ in range(repetitions):
            started = time.perf_counter()
            columns, rows = await self.fetch(sql)
            raw.append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            if "data" in columns:
                pos = columns.index("data")
                decoded = [json.loads(r[pos]) if isinstance(r[pos], (str, bytes)) else r[pos] for r in rows]
                assert all(isinstance(value, dict) for value in decoded)
            decode.append((time.perf_counter() - started) * 1000)
            assert self.keys(columns, rows) == keys
        after = await self.counters()
        record.update(raw_fetch_ms=raw, json_decode_ms=decode,
                      median_raw_ms=round(statistics.median(raw), 4), median_json_decode_ms=round(statistics.median(decode), 4),
                      counters_per_query={key: (after[key] - before[key]) / repetitions for key in before})
        record["analyze"] = await self.explain(sql)
        if statement is not None:
            samples = []
            async with self.engine.connect() as conn:
                for _ in range(repetitions + 1):
                    started = time.perf_counter()
                    result = (await conn.execute(statement)).all()
                    samples.append((time.perf_counter() - started) * 1000)
                    assert len(result) == len(rows)
            record["sqlalchemy_core_ms"] = samples[1:]
            record["median_sqlalchemy_core_ms"] = round(statistics.median(samples[1:]), 4)
        record["correct"] = True
        self.report["queries"].append(record)
        self.save()
        print(self.kind, name, "rows", len(rows), "raw", record["median_raw_ms"], "json", record["median_json_decode_ms"],
              "core", record.get("median_sqlalchemy_core_ms"), record["counters_per_query"], flush=True)
        return record

    def save(self):
        (self.root / f"other_performance_{self.kind}.json").write_text(json.dumps(self.report, ensure_ascii=False, indent=2, default=str))

    async def cli_probe(self, sql):
        if self.kind != "wodenbase":
            return
        args = ["/opt/homebrew/opt/mysql-client/bin/mysql", "--host=127.0.0.1", f"--port={self.server.port}",
                "--user=root", "--ssl-mode=DISABLED", "--batch", "--raw", "--skip-column-names", SCHEMA]
        samples = []
        count = 20
        for _ in range(3):
            started = time.perf_counter()
            result = await asyncio.to_thread(subprocess.run, args, input=(sql + ";\n") * count,
                text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env={**os.environ, "MYSQL_PWD": PASSWORD})
            assert result.returncode == 0, result.stderr
            samples.append((time.perf_counter() - started) * 1000 / count)
        self.report["mysql_cli_host_full"] = {"per_query_ms_including_startup": samples, "queries_per_process": count,
                                              "scope": "same text protocol and query, C client, output discarded; not identical typed Python materialization"}

    async def prepare_probe(self, sql):
        if self.kind != "wodenbase":
            return
        body = sql.replace("datasource_id=18", "datasource_id=?")
        async with self.conn.cursor() as cur:
            await cur.execute("PREPARE diag_metric_point FROM %s", (body,))
            await cur.execute("SET @diag_metric_source=18")
        samples = []
        for _ in range(100):
            started = time.perf_counter()
            _, rows = await self.fetch("EXECUTE diag_metric_point USING @diag_metric_source")
            samples.append((time.perf_counter() - started) * 1000)
            assert len(rows) == 1
        await self.execute("DEALLOCATE PREPARE diag_metric_point")
        self.report["sql_prepare_point"] = {"median_ms": statistics.median(samples), "samples_ms": samples,
                                             "scope": "SQL PREPARE/EXECUTE, not binary MySQL protocol"}

    async def profile(self, sql):
        profiler = cProfile.Profile()
        profiler.enable()
        for _ in range(30):
            columns, rows = await self.fetch(sql)
            pos = columns.index("data")
            _ = [json.loads(row[pos]) for row in rows]
        profiler.disable()
        path = self.root / f"other_client_{self.kind}.prof"
        profiler.dump_stats(path)
        stats = pstats.Stats(profiler)
        entries = sorted(stats.stats.items(), key=lambda item: item[1][2], reverse=True)[:40]
        self.report["client_profile"] = [{"function": list(key), "calls": value[1], "self_seconds": value[2], "cumulative_seconds": value[3]} for key, value in entries]
        if self.kind == "wodenbase":
            async def loop():
                deadline = time.perf_counter() + 2.5
                while time.perf_counter() < deadline:
                    await self.fetch(sql)
            task = asyncio.create_task(loop())
            await asyncio.sleep(.1)
            proc = await asyncio.create_subprocess_exec("/usr/bin/sample", str(self.server.proc.pid), "2", "1", "-file",
                str(self.root / "other_host_cpu_sample.txt"), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await proc.communicate()
            await task
            self.report["server_profile"] = {"returncode": proc.returncode, "output": output.decode()[-1000:]}

    async def compile_probe(self):
        generator = Benchmark(self.args, self.server)
        totals = {name: 0.0 for name in ["generation_ms", "statement_build_ms", "compile_ms", "bind_processors_ms", "mysql_literal_format_ms", "digest_ms"]}
        count = 10
        for batch in range(count):
            tick = time.perf_counter()
            rows = [generator.row("datasource", 1000001 + batch * 500 + i) for i in range(500)]
            now = time.perf_counter();totals["generation_ms"] += (now - tick) * 1000;tick = now
            statement = insert(TABLES["datasource"]).values(rows)
            now = time.perf_counter();totals["statement_build_ms"] += (now - tick) * 1000;tick = now
            compiled = statement.compile(dialect=self.engine.dialect)
            now = time.perf_counter();totals["compile_ms"] += (now - tick) * 1000;tick = now
            params = compiled.params
            processed = {key: compiled._bind_processors[key](value) if key in compiled._bind_processors else value for key,value in params.items()}
            now = time.perf_counter();totals["bind_processors_ms"] += (now - tick) * 1000;tick = now
            if self.kind == "wodenbase":
                async with self.conn.cursor() as cur:
                    params_for_driver = tuple(processed[key] for key in compiled.positiontup) if compiled.positional else processed
                    _ = cur.mogrify(str(compiled), params_for_driver)
            now = time.perf_counter();totals["mysql_literal_format_ms"] += (now - tick) * 1000;tick = now
            digest = Digest()
            for row in rows:
                digest.add({field: row[field] for field in generator.fields("datasource")})
            totals["digest_ms"] += (time.perf_counter() - tick) * 1000
        self.report["client_batch_cpu_probe"] = {"rows_per_batch": 500, "batches": count,
            "mean_ms_per_batch": {key: value/count for key,value in totals.items()},
            "scope": "no INSERT executed; approximates serial client CPU work, not server or driver binary encoding"}

    async def run(self):
        try:
            self.report["startup"] = await self.server.start("other_performance_diagnosis")
            self.conn = await self.server.raw_connect(SCHEMA)
            self.engine = self.server.engine()
            if self.kind == "wodenbase":
                await self.execute("SET SESSION max_execution_time=10000")
            _, rows = await self.fetch("SELECT MAX(collected_at) FROM datasource_metric")
            ds_end = rows[0][0]
            _, rows = await self.fetch("SELECT MAX(collected_at) FROM host_metric")
            host_end = rows[0][0]
            def stamp(value, minutes):
                return (value + timedelta(seconds=1) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S.%f")
            ds1, ds24, host24 = stamp(ds_end, 60), stamp(ds_end, 1440), stamp(host_end, 1440)
            ds = TABLES["datasource"]
            host = TABLES["host"]
            cases = [
                ("latest_id_full", "latest_id", "SELECT * FROM datasource_metric WHERE datasource_id=18 AND metric_type='db_status' ORDER BY id DESC LIMIT 1", select(ds).where(ds.c.datasource_id==18,ds.c.metric_type=='db_status').order_by(ds.c.id.desc()).limit(1)),
                ("latest_time_full", "latest_time", "SELECT * FROM datasource_metric WHERE datasource_id=18 AND metric_type='db_status' ORDER BY collected_at DESC,id DESC LIMIT 1", select(ds).where(ds.c.datasource_id==18,ds.c.metric_type=='db_status').order_by(ds.c.collected_at.desc(),ds.c.id.desc()).limit(1)),
                ("ds_1h_full", "ds_1h", f"SELECT * FROM datasource_metric WHERE datasource_id=18 AND collected_at>='{ds1}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("ds_24h_full", "ds_24h", f"SELECT * FROM datasource_metric WHERE datasource_id=18 AND collected_at>='{ds24}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("host_24h_full", "host_24h", f"SELECT * FROM host_metric WHERE host_id=18 AND collected_at>='{host24}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("ds_24h_nojson", "ds_24h", f"SELECT id,datasource_id,metric_type,collected_at,created_at,updated_at FROM datasource_metric WHERE datasource_id=18 AND collected_at>='{ds24}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("host_24h_nojson", "host_24h", f"SELECT id,host_id,cpu_usage,memory_usage,disk_usage,collected_at,created_at,updated_at FROM host_metric WHERE host_id=18 AND collected_at>='{host24}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("host_24h_keys", "host_24h", f"SELECT host_id,collected_at FROM host_metric WHERE host_id=18 AND collected_at>='{host24}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("ds_1h_typed", "ds_1h", f"SELECT * FROM datasource_metric WHERE datasource_id=18 AND metric_type='db_status' AND collected_at>='{ds1}' ORDER BY collected_at DESC LIMIT 1000", None),
                ("ds_24h_typed", "ds_24h", f"SELECT * FROM datasource_metric WHERE datasource_id=18 AND metric_type='db_status' AND collected_at>='{ds24}' ORDER BY collected_at DESC LIMIT 1000", None),
            ]
            # Typed Core statements use exactly the same time window.
            from datetime import datetime
            for index, table, cutoff, owner in [(2,ds,ds1,ds.c.datasource_id),(3,ds,ds24,ds.c.datasource_id),(4,host,host24,host.c.host_id)]:
                name,family,sql,_=cases[index]
                cutoff_dt=datetime.strptime(cutoff,"%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
                cases[index]=(name,family,sql,select(table).where(owner==18,table.c.collected_at>=cutoff_dt).order_by(table.c.collected_at.desc()).limit(1000))
            for case in cases:
                await self.measure(*case, repetitions=50 if case[0].startswith("latest") else 7)
            await self.prepare_probe(cases[1][2])
            await self.cli_probe(cases[4][2])
            await self.profile(cases[4][2])
            # Reversible schema experiment only in the owned benchmark.
            await self.execute("CREATE INDEX bench_diag_ds_time ON datasource_metric (datasource_id,collected_at DESC,id DESC)")
            self.index_created = True
            for index in [2,3]:
                name,family,sql,statement=cases[index]
                await self.measure(name+"_extra_index",family,sql,statement)
                if self.kind == "wodenbase":
                    forced=sql.replace("FROM datasource_metric ","FROM datasource_metric FORCE INDEX (bench_diag_ds_time) ")
                    await self.measure(name+"_forced_extra_index",family,forced)
            await self.execute("ANALYZE TABLE datasource_metric" if self.kind=="wodenbase" else "ANALYZE datasource_metric")
            for index in [2,3,8,9]:
                name,family,sql,statement=cases[index]
                await self.measure(name+"_fresh_stats",family,sql)
            await self.execute("DROP INDEX bench_diag_ds_time ON datasource_metric" if self.kind=="wodenbase" else "DROP INDEX bench_diag_ds_time")
            self.index_created = False
            self.report["temporary_index_removed"] = True
            for index in [2,3]:
                name,family,sql,statement=cases[index]
                await self.measure(name+"_restored",family,sql)
            await self.execute("CREATE INDEX bench_diag_ds_id ON datasource_metric (datasource_id,metric_type,id DESC)")
            try:
                name,family,sql,statement=cases[0]
                await self.measure("latest_id_exact_index",family,sql,statement,repetitions=50)
            finally:
                await self.execute("DROP INDEX bench_diag_ds_id ON datasource_metric" if self.kind=="wodenbase" else "DROP INDEX bench_diag_ds_id")
            self.report["latest_id_index_removed"] = True
            await self.compile_probe()
            self.report["completed"] = True
        finally:
            if self.index_created:
                await self.execute("DROP INDEX bench_diag_ds_time ON datasource_metric" if self.kind=="wodenbase" else "DROP INDEX bench_diag_ds_time")
                self.report["temporary_index_removed"] = True
            if self.engine:
                await self.engine.dispose()
            if self.conn:
                self.conn.close() if self.kind=="wodenbase" else await self.conn.close()
            await self.server.stop()
            self.save()


async def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-dir",required=True,type=Path)
    opts=parser.parse_args()
    root=opts.benchmark_dir.resolve()
    assert any(root.is_relative_to(p.resolve()) for p in [Path('/tmp'),Path(tempfile.gettempdir())])
    assert root.name.startswith('dbclaw-metric-benchmark')
    args=argparse.Namespace(**json.loads((root/'environment.json').read_text())['parameters'])
    for key in ['wodenbase_binary','postgres_bin','work_dir']:setattr(args,key,Path(getattr(args,key)))
    for kind in ['wodenbase','postgresql']:
        assert json.loads((root/kind/'report.json').read_text())['completed']
        await Diagnosis(root,args,kind).run()


if __name__=='__main__':
    asyncio.run(main())
