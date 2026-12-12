"""Isolated DBClaw metric benchmark with native servers and full-row recovery checks.

Starts only NEW data directories. Does not connect to an existing deployment.
SQL timings include SQLAlchemy/driver execution and result materialization.
"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import socket
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiomysql
import asyncpg
from sqlalchemy import bindparam, event, insert, select, text, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from backend.database import Base, metadata_connect_args
from backend.models.datasource import Datasource
from backend.models.datasource_metric import DatasourceMetric
from backend.models.host_metric import HostMetric


SCHEMA = "dbclaw_poc_metricbench"
PASSWORD = "poc-metric-local-only"
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
TABLES = {"datasource": DatasourceMetric.__table__, "host": HostMetric.__table__}
MASK = (1 << 256) - 1


def canonical(value):
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [canonical(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (float, Decimal, int)):
        return {"number": str(Decimal(str(value)).normalize())}
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return value


class Digest:
    def __init__(self):
        self.rows = self.xor = self.sum = 0

    def add(self, row):
        encoded = json.dumps(canonical(row), ensure_ascii=False, separators=(",", ":")).encode()
        value = int.from_bytes(hashlib.sha256(encoded).digest(), "big")
        self.rows += 1
        self.xor ^= value
        self.sum = (self.sum + value) & MASK

    def value(self):
        return {"rows": self.rows, "sha256_xor": f"{self.xor:064x}", "sha256_sum": f"{self.sum:064x}"}


def summary(samples, seconds, **extra):
    samples = sorted(samples)
    def percentile(p):
        return round(samples[max(0, math.ceil(len(samples) * p) - 1)] * 1000, 3) if samples else None
    return {"samples": len(samples), "elapsed_seconds": round(seconds, 3),
            "operations_per_second": round(len(samples) / seconds, 3) if seconds else 0,
            "p50_ms": percentile(.50), "p95_ms": percentile(.95), "max_ms": percentile(1), **extra}


class Server:
    def __init__(self, kind, args, root):
        self.kind, self.args, self.root = kind, args, root
        self.data = root / "data"
        self.port = args.wodenbase_port if kind == "wodenbase" else args.postgres_port
        self.proc = self.log = None
        self.starts = []

    async def initialize(self):
        self.root.mkdir()
        if self.kind == "postgresql":
            result = await asyncio.to_thread(subprocess.run,
                [str(self.args.postgres_bin / "initdb"), "-D", str(self.data), "-U", "bench", "-A", "trust", "--no-locale", "--encoding=UTF8"],
                capture_output=True, text=True)
            (self.root / "initdb.log").write_text(result.stdout + result.stderr)
            if result.returncode:
                raise RuntimeError(result.stderr)
            socket_dir = self.root / "socket"
            # Darwin limits Unix socket paths to 103 bytes. All workload
            # connections use TCP; keep the optional local socket in-run.
            if len(str(socket_dir / f".s.PGSQL.{self.port}").encode()) > 100:
                socket_dir = self.root.parent / "pgsocket"
            socket_dir.mkdir()
            with (self.data / "postgresql.conf").open("a") as out:
                out.write(f"""
listen_addresses = '127.0.0.1'
port = {self.port}
unix_socket_directories = '{socket_dir}'
shared_buffers = '1GB'
work_mem = '16MB'
maintenance_work_mem = '128MB'
max_connections = 40
fsync = on
synchronous_commit = on
full_page_writes = on
wal_sync_method = 'fsync_writethrough'
max_wal_size = '4GB'
checkpoint_timeout = '5min'
timezone = 'UTC'
statement_timeout = '{self.args.query_timeout}s'
jit = off
""")

    async def raw_connect(self, database=None):
        if self.kind == "postgresql":
            return await asyncpg.connect(host="127.0.0.1", port=self.port, user="bench",
                                         database=database or "postgres", timeout=3, ssl=False)
        return await aiomysql.connect(host="127.0.0.1", port=self.port, user="root", password=PASSWORD,
                                      db=database, autocommit=True, connect_timeout=3, charset="utf8mb4")

    async def start(self, label):
        path = self.root / f"{label}.log"
        self.log = path.open("w")
        started = time.perf_counter()
        if self.kind == "wodenbase":
            command = [str(self.args.wodenbase_binary), "--data-dir", str(self.data), "--host", "127.0.0.1", "--port", str(self.port)]
            env = {**os.environ, "WB_ROOT_PASSWORD": PASSWORD, "WB_MEMORY_TARGET": str(2 * 1024**3),
                   "WB_DURABILITY": "strict", "WB_WAL_SYNC_METHOD": "fullfsync"}
        else:
            command = [str(self.args.postgres_bin / "postgres"), "-D", str(self.data)]
            env = dict(os.environ)
        self.proc = subprocess.Popen(command, env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(1200):
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.kind} startup failed: {path.read_text()[-2500:]}")
            try:
                conn = await self.raw_connect()
                if self.kind == "postgresql":
                    await conn.execute("SELECT 1")
                    await conn.close()
                else:
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT 1")
                        await cur.fetchone()
                    conn.close()
                break
            except (OSError, asyncpg.PostgresError, aiomysql.Error):
                await asyncio.sleep(.05)
        else:
            raise RuntimeError(f"Startup readiness timed out: {path}")
        record = {"label": label, "sql_ready_seconds": round(time.perf_counter() - started, 4),
                  "index_rebuild_messages": path.read_text().count("index startup rebuild required")}
        record["recovery_log"] = [line for line in path.read_text().splitlines()
                                  if "recovery completed" in line or "redo done" in line or "redo is not required" in line]
        record["index_redo_fallback_messages"] = path.read_text().count("skipped index redo")
        self.starts.append(record)
        print(f"{self.kind}: SQL ready {label} {record}", flush=True)
        return record

    async def stop(self, crash=False):
        started = time.perf_counter()
        if self.proc and self.proc.poll() is None:
            if crash:
                # PG immediate shutdown skips the final checkpoint and aborts
                # all of this cluster's children. Never signal other clusters.
                if self.kind == "postgresql":
                    self.proc.send_signal(signal.SIGQUIT)
                else:
                    self.proc.kill()
            else:
                self.proc.terminate()
            try:
                await asyncio.to_thread(self.proc.wait, timeout=60)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                await asyncio.to_thread(self.proc.wait, timeout=15)
                raise RuntimeError(f"{self.kind} did not stop in 60 seconds")
            if not crash and self.proc.returncode != 0:
                raise RuntimeError(f"{self.kind} shutdown failed: {self.proc.returncode}")
        if self.log:
            self.log.close()
        self.proc = self.log = None
        return round(time.perf_counter() - started, 4)

    async def create_database(self):
        conn = await self.raw_connect()
        if self.kind == "postgresql":
            try:
                await conn.execute(f"CREATE DATABASE {SCHEMA}")
            finally:
                await conn.close()
        else:
            try:
                async with conn.cursor() as cur:
                    await cur.execute(f"CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin")
            finally:
                conn.close()

    def engine(self):
        if self.kind == "postgresql":
            url = f"postgresql+asyncpg://bench@127.0.0.1:{self.port}/{SCHEMA}"
        else:
            url = f"mysql+aiomysql://root:{PASSWORD}@127.0.0.1:{self.port}/{SCHEMA}"
        engine = create_async_engine(url, pool_size=8, max_overflow=0, pool_pre_ping=True,
                                     connect_args=metadata_connect_args(url))
        if self.kind == "wodenbase":
            @event.listens_for(engine.sync_engine, "connect")
            def configure_connection(connection, record):
                cursor = connection.cursor()
                cursor.execute(f"SET SESSION max_execution_time={int(self.args.query_timeout * 1000)}")
                cursor.close()
        return engine


class Benchmark:
    def __init__(self, args, server):
        self.args, self.server = args, server
        self.engine = None
        self.expected = {kind: Digest() for kind in TABLES}
        self.next_id = {kind: 1 for kind in TABLES}
        self.loaded = {kind: 0 for kind in TABLES}
        self.acks = {kind: [] for kind in TABLES}
        self.report = {"engine": server.kind, "load": [], "queries": [], "writes": [], "verification": [], "starts": server.starts}
        if server.kind == "wodenbase":
            self.report["launch_settings"] = {"WB_MEMORY_TARGET": str(2 * 1024**3), "WB_DURABILITY": "strict", "WB_WAL_SYNC_METHOD": "fullfsync"}

    def row(self, kind, number):
        entities = self.args.sources if kind == "datasource" else self.args.hosts
        data = {"seq": number, "cpu_usage": (number % 1000) / 10, "qps": number % 10000,
                "connections_active": number % 100 + 7, "tps": number % 700,
                "memory_usage": (number % 900) / 10, "disk_usage": (number % 800) / 10,
                "bytes_received": number * 97, "bytes_sent": number * 61,
                "buffer_hit_ratio": .9876, "replication_lag": number % 5,
                "network": {"eth0": {"rx": number * 11, "tx": number * 13}},
                "disks": [{"device": "nvme0", "read_iops": number % 400, "write_iops": number % 200}],
                "status": "正常", "padding": "metric-snapshot-" * 5}
        row = {"id": number, "collected_at": EPOCH + timedelta(minutes=(number - 1) // entities, microseconds=number % 1000), "data": data}
        if kind == "datasource":
            row.update(datasource_id=(number - 1) % entities + 1, metric_type="db_status")
        else:
            row.update(host_id=(number - 1) % entities + 1,
                       cpu_usage=Decimal(number % 1000000) / 10000,
                       memory_usage=Decimal(number % 900000) / 10000,
                       disk_usage=Decimal(number % 800000) / 10000)
        return row

    @staticmethod
    def fields(kind):
        return ["id", "datasource_id", "metric_type", "collected_at", "data"] if kind == "datasource" else [
            "id", "host_id", "cpu_usage", "memory_usage", "disk_usage", "collected_at", "data"]

    def add_expected(self, kind, row):
        self.expected[kind].add({key: row[key] for key in self.fields(kind)})

    async def setup(self):
        await self.server.initialize()
        await self.server.start("initial")
        await self.server.create_database()
        self.engine = self.server.engine()
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[Datasource.__table__, *TABLES.values()]))
            await conn.execute(insert(Datasource.__table__), [
                {"id": i, "name": f"benchmark-{i}", "db_type": "mysql", "host": "127.0.0.1", "port": 1,
                 "tags": [], "is_deleted": False, "is_active": True, "metric_source": "system"}
                for i in range(1, self.args.sources + 1)])
            self.report["version"] = await conn.scalar(text("SELECT VERSION()"))
            if self.server.kind == "postgresql":
                keys = ("shared_buffers", "work_mem", "fsync", "synchronous_commit", "full_page_writes", "wal_sync_method", "max_parallel_workers_per_gather", "jit")
                self.report["settings"] = {k: await conn.scalar(text(f"SHOW {k}")) for k in keys}
            else:
                comment = await conn.scalar(text("SELECT @@version_comment"))
                assert "wodenbase" in comment.lower(), comment
                settings = {}
                for key in ("wb_durability", "wb_wal_sync_method", "wb_memory_target_mb", "transaction_isolation"):
                    result = await conn.execute(text(f"SHOW VARIABLES LIKE '{key}'"))
                    settings[key] = [list(row) for row in result.all()]
                self.report["settings"] = settings
        self.report["mean_payload_bytes_sample"] = sum(len(json.dumps(self.row("datasource", i)["data"], ensure_ascii=False).encode()) for i in range(1, 101)) / 100

    async def load(self, kind, target, label):
        count = target - self.loaded[kind]
        queue = asyncio.Queue()
        start = self.next_id[kind]
        for begin in range(start, start + count, self.args.batch):
            queue.put_nowait((begin, min(begin + self.args.batch, start + count)))
        samples, errors = [], []
        started = time.perf_counter()
        async def worker():
            async with self.engine.connect() as conn:
                while not queue.empty() and not errors:
                    begin, end = queue.get_nowait()
                    rows = [self.row(kind, i) for i in range(begin, end)]
                    statement = insert(TABLES[kind]).values(rows)
                    timer = time.perf_counter()
                    try:
                        await conn.execute(statement)
                        await conn.commit()
                    except Exception as exc:
                        errors.append(repr(exc))
                        raise
                    samples.append(time.perf_counter() - timer)
                    for row in rows:
                        self.add_expected(kind, row)
        await asyncio.gather(*(worker() for _ in range(4)))
        elapsed = time.perf_counter() - started
        self.loaded[kind] = target
        self.next_id[kind] = start + count
        record = summary(samples, elapsed, label=label, table=kind, rows=count,
                         rows_per_second=round(count / elapsed, 2), batch_rows=self.args.batch, concurrency=4, errors=errors)
        self.report["load"].append(record)
        self.save_latencies("load", record, samples)
        self.save()
        print(f"{self.server.kind}: LOAD {label}/{kind} {count} rows {record['rows_per_second']} rows/s", flush=True)

    async def analyze(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("SET LOCAL statement_timeout=0" if self.server.kind == "postgresql" else "SET SESSION max_execution_time=0"))
            for table in TABLES.values():
                await conn.execute(text(f"ANALYZE {table.name}" if self.server.kind == "postgresql" else f"ANALYZE TABLE {table.name}"))
            if self.server.kind == "wodenbase":
                await conn.execute(text(f"SET SESSION max_execution_time={int(self.args.query_timeout * 1000)}"))

    def queries(self):
        ds, host = TABLES["datasource"], TABLES["host"]
        latest_id = select(ds).where(ds.c.datasource_id == bindparam("entity"), ds.c.metric_type == "db_status").order_by(ds.c.id.desc()).limit(1)
        latest_time = select(ds).where(ds.c.datasource_id == bindparam("entity"), ds.c.metric_type == "db_status").order_by(ds.c.collected_at.desc(), ds.c.id.desc()).limit(1)
        lateral = select(ds.c.data["cpu_usage"].label("cpu_usage"), ds.c.data["qps"].label("qps"), ds.c.data["connections_active"].label("connections_active")).where(
            ds.c.datasource_id == Datasource.id, ds.c.metric_type == "db_status").order_by(ds.c.collected_at.desc(), ds.c.id.desc()).limit(1).correlate(Datasource).lateral("latest_metric")
        batch = select(Datasource.id, lateral.c.cpu_usage, lateral.c.qps, lateral.c.connections_active).select_from(Datasource).join(lateral, true()).where(Datasource.is_deleted == False)
        history = select(ds).where(ds.c.datasource_id == bindparam("entity"), ds.c.collected_at >= bindparam("start")).order_by(ds.c.collected_at.desc()).limit(1000)
        host_history = select(host).where(host.c.host_id == bindparam("entity"), host.c.collected_at >= bindparam("start")).order_by(host.c.collected_at.desc()).limit(1000)
        return {"latest_by_id": (latest_id, "datasource", 0), "latest_by_time": (latest_time, "datasource", 0),
                "latest_batch": (batch, "datasource", -1), "history_ds_1h": (history, "datasource", 60),
                "history_ds_24h": (history, "datasource", 1440), "history_host_24h": (host_history, "host", 1440)}

    def query_parameters(self, kind, minutes, iteration):
        entities = self.args.sources if kind == "datasource" else self.args.hosts
        entity = (iteration * 37 + 17) % entities + 1
        end_step = (self.loaded[kind] - 1) // entities
        start = EPOCH + timedelta(minutes=end_step - minutes, seconds=1)
        return {"entity": entity, "start": start}

    def validate_query(self, name, kind, minutes, params, rows):
        entities = self.args.sources if kind == "datasource" else self.args.hosts
        last_step = (self.loaded[kind] - 1) // entities
        if name == "latest_batch":
            assert len(rows) == entities
            for row in rows:
                number = max([last_step * entities + row[0]] +
                             [i for i in self.acks[kind] if (i - 1) % entities + 1 == row[0]])
                assert float(row[1]) == (number % 1000) / 10 and int(row[2]) == number % 10000
            return
        if minutes == 0:
            expected = [max([last_step * entities + params["entity"]] +
                            [i for i in self.acks[kind] if (i - 1) % entities + 1 == params["entity"]])]
        else:
            expected = [step * entities + params["entity"] for step in range(last_step, max(-1, last_step - minutes), -1)][:1000]
            expected = sorted(expected + [i for i in self.acks[kind] if (i - 1) % entities + 1 == params["entity"]], reverse=True)[:1000]
        assert [row[0] for row in rows] == expected, (name, params, [r[0] for r in rows[:3]], expected[:3], len(rows), len(expected))

    async def read_suite(self, stage):
        for name, (statement, kind, minutes) in self.queries().items():
            if name in self.args.skip_queries.split(","):
                continue
            async with self.engine.connect() as conn:
                compiled = statement.compile(dialect=self.engine.dialect)
                self.report.setdefault("query_sql", {})[name] = str(compiled)
                params = self.query_parameters(kind, minutes, 0)
                bound = statement.params(**params).compile(dialect=self.engine.dialect, compile_kwargs={"literal_binds": True})
                try:
                    plan = await conn.execute(text("EXPLAIN " + str(bound)))
                    plan_record = {"columns": list(plan.keys()), "rows": [list(row) for row in plan.all()]}
                except Exception as exc:
                    plan_record = {"error": repr(exc)}
                    await conn.rollback()
                self.report.setdefault("query_plans", {}).setdefault(stage, {})[name] = plan_record
                try:
                    rows = (await asyncio.wait_for(conn.execute(statement, params), timeout=self.args.query_timeout + 2)).all()
                    self.validate_query(name, kind, minutes, params, rows)
                except AssertionError:
                    raise
                except Exception as exc:
                    self.report.setdefault("warmup_errors", []).append({"stage": stage, "query": name, "error": repr(exc)})
            for concurrency in (1, 8):
                samples, errors = [], []
                started = time.perf_counter()
                deadline = started + self.args.query_seconds
                async def worker(number):
                    i = number
                    async with self.engine.connect() as conn:
                        while time.perf_counter() < deadline or i < concurrency:
                            params = self.query_parameters(kind, minutes, i)
                            timer = time.perf_counter()
                            try:
                                result = await asyncio.wait_for(conn.execute(statement, params), timeout=self.args.query_timeout + 2)
                                rows = result.all()
                                elapsed = time.perf_counter() - timer
                                self.validate_query(name, kind, minutes, params, rows)
                            except AssertionError:
                                raise
                            except Exception as exc:
                                errors.append(repr(exc))
                                break
                            samples.append(elapsed)
                            i += concurrency
                await asyncio.gather(*(worker(i) for i in range(concurrency)))
                record = summary(samples, time.perf_counter() - started, stage=stage, query=name, concurrency=concurrency, errors=errors)
                self.report["queries"].append(record)
                self.save_latencies("queries", record, samples)
                self.save()
                print(f"{self.server.kind}: READ {stage}/{name} c={concurrency}: p50={record['p50_ms']} p95={record['p95_ms']} n={len(samples)} errors={len(errors)}", flush=True)
                # Keep timeout/error outcomes as benchmark findings and continue
                # the other workloads plus full recovery verification.

    async def write_workload(self, kind, concurrency, row_count, batch=1, label="steady"):
        samples, errors = [], []
        acknowledged = 0
        allocated = 0
        started = time.perf_counter()
        async def worker():
            nonlocal acknowledged, allocated
            async with self.engine.connect() as conn:
                while allocated < row_count and not errors:
                    take = min(batch, row_count - allocated)
                    allocated += take
                    begin = self.next_id[kind]
                    self.next_id[kind] += take
                    rows = [self.row(kind, i) for i in range(begin, begin + take)]
                    statement = insert(TABLES[kind]).values(rows)
                    timer = time.perf_counter()
                    try:
                        await conn.execute(statement)
                        await conn.commit()
                    except Exception as exc:
                        errors.append(repr(exc))
                        break
                    samples.append(time.perf_counter() - timer)
                    for row in rows:
                        self.add_expected(kind, row)
                        self.acks[kind].append(row["id"])
                    acknowledged += len(rows)
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - started
        record = summary(samples, elapsed, table=kind, concurrency=concurrency, batch_rows=batch, label=label,
                         acknowledged_rows=acknowledged, rows_per_second=round(acknowledged / elapsed, 2), errors=errors)
        self.report["writes"].append(record)
        self.save_latencies("writes", record, samples)
        self.save()
        print(f"{self.server.kind}: WRITE {label}/{kind} c={concurrency} {record['rows_per_second']} rows/s p95={record['p95_ms']} errors={len(errors)}", flush=True)
        if errors:
            raise RuntimeError(f"Write workload failed: {record}")

    async def verify(self, label):
        for kind, table in TABLES.items():
            started = time.perf_counter()
            actual = Digest()
            fields = self.fields(kind)
            async with self.engine.connect() as conn:
                await conn.execute(text("SET LOCAL statement_timeout=0" if self.server.kind == "postgresql" else "SET SESSION max_execution_time=0"))
                result = await conn.stream(select(*(table.c[field] for field in fields)))
                async for partition in result.partitions(1000):
                    for row in partition:
                        actual.add(dict(zip(fields, row)))
            expected = self.expected[kind].value()
            assert actual.value() == expected, (label, kind, expected, actual.value())
            self.report["verification"].append({"label": label, "table": kind,
                "scan_and_hash_seconds": round(time.perf_counter() - started, 3), "expected": expected,
                "actual": actual.value(), "passed": True})
            self.save()
            print(f"{self.server.kind}: VERIFY {label}/{kind} {actual.rows} rows PASS", flush=True)

    async def recovery(self):
        await self.verify("before_restart")
        await self.engine.dispose()
        self.report["clean_shutdown_seconds"] = await self.server.stop()
        disk = await asyncio.to_thread(subprocess.run, ["du", "-sk", str(self.server.data)], capture_output=True, text=True)
        self.report["data_directory_allocated_bytes_after_shutdown"] = int(disk.stdout.split()[0]) * 1024
        start = await self.server.start("clean_restart")
        self.engine = self.server.engine()
        await self.first_business_query(start)
        await self.verify("after_clean_restart")
        await self.verify_index_reads("after_clean_restart")

        # Put acknowledged commits and an unfinished transaction in the WAL
        # immediately before the crash, rather than crashing an idle checkpoint.
        await self.write_workload("datasource", 4, self.args.hot_rows, batch=100, label="pre_crash_hot_wal")
        tx = await self.engine.connect()
        row = self.row("datasource", self.next_id["datasource"] + 100)
        await tx.execute(insert(TABLES["datasource"]).values(row))
        await tx.execute(update(TABLES["datasource"]).where(TABLES["datasource"].c.id == 1).values(data={"uncommitted": True}))
        self.report["uncommitted_probe"] = {"insert_id": row["id"], "updated_id": 1}
        self.report["acknowledged_ids_file"] = "acknowledged_ids.json"
        (self.server.root / "acknowledged_ids.json").write_text(json.dumps(self.acks))
        self.save()
        await self.server.stop(crash=True)
        try:
            await tx.close()
        except Exception:
            pass  # The connection was intentionally interrupted.
        await self.engine.dispose()
        start = await self.server.start("crash_restart")
        self.engine = self.server.engine()
        await self.first_business_query(start)
        await self.verify("after_crash_restart")
        await self.verify_index_reads("after_crash_restart")
        # Primary-key enforcement and a new committed write after recovery.
        async with self.engine.connect() as conn:
            try:
                await conn.execute(insert(TABLES["datasource"]).values(self.row("datasource", 1)))
                await conn.commit()
            except IntegrityError:
                await conn.rollback()
            else:
                raise AssertionError("Primary key did not reject duplicate after recovery")
            new_id = self.next_id["datasource"] + 1000
            new = self.row("datasource", new_id)
            await conn.execute(insert(TABLES["datasource"]).values(new))
            await conn.commit()
            fields = self.fields("datasource")
            got = (await conn.execute(select(*(TABLES["datasource"].c[f] for f in fields)).where(TABLES["datasource"].c.id == new_id))).one()
            assert canonical(dict(zip(fields, got))) == canonical({f: new[f] for f in fields})
        self.report["post_recovery_pk_and_write_passed"] = True
        self.save()

    async def first_business_query(self, record):
        started = time.perf_counter()
        table = TABLES["datasource"]
        statement = select(table.c.id, table.c.data).where(
            table.c.datasource_id == 1, table.c.metric_type == "db_status"
        ).order_by(table.c.collected_at.desc(), table.c.id.desc()).limit(1)
        async with self.engine.connect() as conn:
            row = (await conn.execute(statement)).one()
        expected = max([self.loaded["datasource"] - self.args.sources + 1] +
                       [i for i in self.acks["datasource"] if (i - 1) % self.args.sources == 0])
        assert row[0] == expected and row[1]["seq"] == expected
        record["first_metric_query_seconds"] = round(time.perf_counter() - started, 4)
        record["first_metric_query_passed"] = True
        self.save()

    async def verify_index_reads(self, label):
        checks, skipped, errors = 0, [], []
        for name, (statement, kind, minutes) in self.queries().items():
            if name in self.args.skip_queries.split(",") or any(r["query"] == name and r["errors"] for r in self.report["queries"]):
                skipped.append(name)
                continue
            async with self.engine.connect() as conn:
                for i in range(1 if name == "latest_batch" else 10):
                    params = self.query_parameters(kind, minutes, i)
                    try:
                        result = await asyncio.wait_for(conn.execute(statement, params), timeout=self.args.query_timeout + 2)
                        self.validate_query(name, kind, minutes, params, result.all())
                        checks += 1
                    except AssertionError:
                        raise
                    except Exception as exc:
                        errors.append({"query": name, "error": repr(exc)})
                        break
        self.report.setdefault("recovery_index_reads", []).append({"label": label, "successful_checks": checks,
                                                                   "known_slow_queries_skipped": skipped, "errors": errors})
        self.save()

    def save(self):
        (self.server.root / "report.json").write_text(json.dumps(self.report, ensure_ascii=False, indent=2, default=str))

    def save_latencies(self, category, record, samples):
        with (self.server.root / "latencies.jsonl").open("a") as out:
            out.write(json.dumps({"category": category, "summary": record,
                                  "latency_ms": [round(t * 1000, 6) for t in samples]}, default=str) + "\n")

    async def run(self):
        try:
            await self.setup()
            for scale, ds_rows, host_rows in (
                ("100k", min(self.args.datasource_rows, 100000), min(self.args.host_rows, 25000)),
                ("full", self.args.datasource_rows, self.args.host_rows),
            ):
                if scale == "full" and ds_rows == self.loaded["datasource"] and host_rows == self.loaded["host"]:
                    continue
                await self.load("datasource", ds_rows, scale)
                await self.load("host", host_rows, scale)
                await self.analyze()
                await self.read_suite(scale)
            for concurrency in (1, 4, 8):
                await self.write_workload("datasource", concurrency, self.args.write_rows)
            await self.write_workload("host", 4, self.args.write_rows)
            await self.recovery()
            self.report["completed"] = True
            self.report["correctness_passed"] = True
            self.report["query_error_count"] = sum(len(r["errors"]) for r in self.report["queries"])
        finally:
            if self.engine:
                await self.engine.dispose()
            await self.server.stop()
            self.save()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wodenbase-binary", required=True, type=Path)
    parser.add_argument("--postgres-bin", default=Path("/opt/homebrew/opt/postgresql@18/bin"), type=Path)
    parser.add_argument("--work-dir", required=True, type=Path, help="Must not exist")
    parser.add_argument("--datasource-rows", default=1000000, type=int)
    parser.add_argument("--host-rows", default=250000, type=int)
    parser.add_argument("--sources", default=100, type=int)
    parser.add_argument("--hosts", default=25, type=int)
    parser.add_argument("--batch", default=500, type=int)
    parser.add_argument("--query-seconds", default=3., type=float)
    parser.add_argument("--write-rows", default=4000, type=int)
    parser.add_argument("--hot-rows", default=10000, type=int)
    parser.add_argument("--query-timeout", default=10., type=float)
    parser.add_argument("--skip-queries", default="", help="For framework smoke tests only; leave empty in published runs")
    parser.add_argument("--wodenbase-port", default=18768, type=int)
    parser.add_argument("--postgres-port", default=18769, type=int)
    parser.add_argument("--engines", default="wodenbase,postgresql")
    args = parser.parse_args()
    assert args.datasource_rows % args.sources == 0 and args.host_rows % args.hosts == 0
    assert 0 < args.batch <= 1000 and args.wodenbase_binary.is_file()
    for port in (args.wodenbase_port, args.postgres_port):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))
    args.work_dir = args.work_dir.resolve()
    args.work_dir.mkdir(parents=True, exist_ok=False)
    args.wodenbase_binary = args.wodenbase_binary.resolve()
    metadata = {"platform": platform.platform(), "cpu_count": os.cpu_count(), "parameters": vars(args),
                "cache_policy": "Warm reads after load/ANALYZE; process restarts preserve OS filesystem cache",
                "scope": "SQLAlchemy Core + async driver; no HTTP, no TimescaleDB, no hard process memory/CPU caps"}
    (args.work_dir / "environment.json").write_text(json.dumps(metadata, indent=2, default=str))
    for kind in args.engines.split(","):
        assert kind in ("wodenbase", "postgresql")
        server = Server(kind, args, args.work_dir / kind)
        await Benchmark(args, server).run()
    if set(args.engines.split(",")) == {"wodenbase", "postgresql"}:
        reports = {kind: json.loads((args.work_dir / kind / "report.json").read_text()) for kind in ("wodenbase", "postgresql")}
        cross = []
        for left, right in zip(reports["wodenbase"]["verification"], reports["postgresql"]["verification"]):
            assert (left["label"], left["table"]) == (right["label"], right["table"])
            assert left["actual"] == right["actual"], (left, right)
            cross.append({"label": left["label"], "table": left["table"], "rows": left["actual"]["rows"], "passed": True})
        (args.work_dir / "cross_engine_verification.json").write_text(json.dumps(cross, indent=2))
        print("PASS cross-engine full-row digests match at every recovery checkpoint", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
