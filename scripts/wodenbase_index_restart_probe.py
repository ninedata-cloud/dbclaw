"""Reproduce empty-index startup repair and verify B-tree recovery in isolation.

Uses a NEW data directory, starts its own Wodenbase, kills only that child,
and deliberately removes one of its own test indexes while it is stopped.
Never point this at an existing data directory or a business instance.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

import aiomysql


PASSWORD = "poc-index-local-only"
SCHEMA = "dbclaw_poc_index_probe"


class Probe:
    def __init__(self, binary, root, port, rows):
        self.binary, self.root, self.port = binary, root, port
        self.data = root / "data"
        self.proc = None
        self.log = None
        self.expected = {i: (i, f"code-{i:06}", i % 23, f"value-{i}-中文") for i in range(rows)}
        self.empty_expected = []
        self.report = {"rows": rows, "binary": str(binary), "cycles": [], "checks": []}

    async def connect(self, database=None, autocommit=True):
        return await aiomysql.connect(
            host="127.0.0.1", port=self.port, user="root", password=PASSWORD,
            db=database, charset="utf8mb4", autocommit=autocommit, connect_timeout=2,
        )

    async def start(self, label):
        path = self.root / f"{label}.log"
        self.log = path.open("w")
        started = time.monotonic()
        self.proc = subprocess.Popen(
            [str(self.binary), "--host", "127.0.0.1", "--port", str(self.port), "--data-dir", str(self.data)],
            env={**os.environ, "WB_ROOT_PASSWORD": PASSWORD, "WB_MEMORY_TARGET": "536870912"},
            stdout=self.log, stderr=subprocess.STDOUT,
        )
        for _ in range(100):
            if self.proc.poll() is not None:
                raise RuntimeError(f"Server exited: {path.read_text()[-3000:]}")
            try:
                conn = await self.connect()
                conn.close()
                break
            except (OSError, aiomysql.OperationalError):
                await asyncio.sleep(0.2)
        else:
            raise RuntimeError(f"Server did not become ready: {path}")
        text = path.read_text()
        repairs = re.findall(r"index startup rebuild required at (\S+):", text)
        cycle = {"label": label, "startup_seconds": round(time.monotonic() - started, 3),
                 "missing_index_paths": [str(Path(p).relative_to(self.data)) for p in repairs]}
        if repairs:
            assert text.index("index startup rebuild required") < text.index("listening on")
        self.report["cycles"].append(cycle)
        print(f"START {label}: {len(repairs)} index repairs", flush=True)
        return cycle

    async def stop(self, crash=False):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill() if crash else self.proc.terminate()
            await asyncio.to_thread(self.proc.wait, timeout=30)
            if not crash:
                assert self.proc.returncode == 0, self.proc.returncode
        if self.log:
            self.log.close()
        self.proc = self.log = None

    async def sql(self, sql, parameters=None):
        conn = await self.connect(SCHEMA)
        try:
            async with conn.cursor() as cursor:
                await cursor.execute(sql, parameters)
                return await cursor.fetchall()
        finally:
            conn.close()

    def snapshot_files(self):
        return sorted(str(p.relative_to(self.data)) for p in (self.data / "objects/indexes").rglob("*.idx"))

    async def setup(self):
        conn = await self.connect()
        try:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT VERSION(), @@version_comment")
                version = await cursor.fetchone()
                assert "wodenbase" in " ".join(version).lower(), version
                self.report["version"] = list(version)
                await cursor.execute(f"CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin")
                await cursor.execute(f"USE {SCHEMA}")
                await cursor.execute("CREATE TABLE empty_inline (id BIGINT PRIMARY KEY, code VARCHAR(64), bucket INT, UNIQUE KEY uq_code(code), KEY idx_bucket(bucket))")
                await cursor.execute("CREATE TABLE explicit_index (id BIGINT PRIMARY KEY, bucket INT)")
                await cursor.execute("CREATE INDEX idx_bucket ON explicit_index(bucket)")
                await cursor.execute("CREATE TABLE populated (id BIGINT PRIMARY KEY, code VARCHAR(64) NOT NULL, bucket INT, payload VARCHAR(128), UNIQUE KEY uq_code(code), KEY idx_bucket(bucket), KEY idx_bucket_id(bucket,id))")
                await cursor.executemany("INSERT INTO populated VALUES (%s,%s,%s,%s)", list(self.expected.values()))
                await cursor.execute("CREATE TABLE rolled_back (id BIGINT PRIMARY KEY, code VARCHAR(64) UNIQUE)")
                await cursor.execute("BEGIN")
                await cursor.execute("INSERT INTO rolled_back VALUES (1,'rolled-back')")
                await cursor.execute("ROLLBACK")
                await cursor.execute("CREATE TABLE emptied (id BIGINT PRIMARY KEY, code VARCHAR(64) UNIQUE)")
                await cursor.execute("INSERT INTO emptied VALUES (1,'deleted')")
                await cursor.execute("DELETE FROM emptied")
                await cursor.execute("CREATE DATABASE dbclaw_poc_index_dropped")
                await cursor.execute("CREATE TABLE dbclaw_poc_index_dropped.empty_dropped (id BIGINT PRIMARY KEY, code VARCHAR(64) UNIQUE)")
                await cursor.execute("DROP DATABASE dbclaw_poc_index_dropped")
                await cursor.execute("SELECT TABLE_ID,NAME FROM information_schema.INNODB_TABLES")
                self.table_names = {int(i): name for i, name in await cursor.fetchall()}
                self.report["table_names"] = self.table_names
        finally:
            conn.close()
        self.report["before_first_restart_files"] = self.snapshot_files()
        expected_counts = {"empty_inline": 0, "explicit_index": 1, "populated": 4,
                           "rolled_back": 2, "emptied": 2}
        for name, expected_count in expected_counts.items():
            sid = next(i for i, table in self.table_names.items() if table == f"{SCHEMA}/{name}")
            actual = [p for p in self.report["before_first_restart_files"]
                      if p.startswith(f"objects/indexes/{sid}/")]
            assert len(actual) == expected_count, (name, actual)

    async def verify(self, label):
        indexes = "PRIMARY,uq_code,idx_bucket,idx_bucket_id"
        expected = sorted(self.expected.values())
        scan = await self.sql(f"SELECT id,code,bucket,payload FROM populated IGNORE INDEX ({indexes}) ORDER BY id")
        assert list(scan) == expected, f"{label}: heap differs from Python oracle"
        for index in indexes.split(","):
            actual = await self.sql(f"SELECT id,code,bucket,payload FROM populated FORCE INDEX ({index}) ORDER BY id")
            assert actual == scan, (label, index)
        conn = await self.connect(SCHEMA)
        try:
            async with conn.cursor() as cursor:
                for index in ("idx_bucket", "idx_bucket_id"):
                    for bucket in (0, 7, 22, 99):
                        query = f"SELECT id,code,bucket,payload FROM populated FORCE INDEX ({index}) WHERE bucket=%s ORDER BY id"
                        await cursor.execute(query, (bucket,))
                        assert list(await cursor.fetchall()) == [r for r in expected if r[2] == bucket]
                    await cursor.execute(f"EXPLAIN SELECT id FROM populated FORCE INDEX ({index}) WHERE bucket=7")
                    plan = [dict(zip([c[0].lower() for c in cursor.description], r)) for r in await cursor.fetchall()]
                    assert any(str(row.get("key", "")).lower() == index for row in plan), plan
                for index, predicate, value in (("PRIMARY", "id", 7), ("uq_code", "code", "code-000007")):
                    await cursor.execute(f"SELECT id,code,bucket,payload FROM populated FORCE INDEX ({index}) WHERE {predicate}=%s", (value,))
                    assert list(await cursor.fetchall()) == [r for r in expected if r[0] == 7]
                try:
                    await cursor.execute("INSERT INTO populated VALUES (9000000,'code-000007',0,'duplicate')")
                except aiomysql.IntegrityError as exc:
                    assert exc.args[0] == 1062
                else:
                    raise AssertionError("Unique constraint did not reject duplicate")
                # A read can itself lazily materialize an empty index. Leave
                # never-used tables untouched until the first startup repair.
                if label != "before_restart":
                    for index in ("PRIMARY", "uq_code", "idx_bucket"):
                        await cursor.execute(f"SELECT id,code,bucket FROM empty_inline FORCE INDEX ({index}) ORDER BY id")
                        assert list(await cursor.fetchall()) == self.empty_expected, index
                    for table in ("explicit_index", "rolled_back", "emptied"):
                        await cursor.execute(f"SELECT COUNT(*) FROM {table}")
                        assert (await cursor.fetchone())[0] == 0, table
        finally:
            conn.close()
        digest = hashlib.sha256(json.dumps(expected, ensure_ascii=False).encode()).hexdigest()
        self.report["checks"].append({"label": label, "rows": len(scan), "digest": digest,
                                      "heap_oracle": True, "forced_indexes": 4,
                                      "secondary_explain_checked": True, "unique_constraint": True})
        print(f"PASS {label}: {len(scan)} rows, heap/index/oracle equality, unique constraint", flush=True)

    async def run(self):
        try:
            await self.start("initial")
            await self.setup()
            await self.verify("before_restart")
            await self.stop()
            self.report["after_first_shutdown_files"] = self.snapshot_files()
            assert self.report["before_first_restart_files"] == self.report["after_first_shutdown_files"]
            cycle = await self.start("first_clean_restart")
            cycle["repaired_tables"] = {str(int(p.split("/")[2])): self.table_names[int(p.split("/")[2])]
                                         for p in cycle["missing_index_paths"]}
            assert len(cycle["missing_index_paths"]) == 6, cycle
            assert all(name.endswith(("/empty_inline", "/explicit_index"))
                       or name.startswith("__wb_recyclebin__/")
                       for name in cycle["repaired_tables"].values()), cycle
            await self.verify("first_clean_restart")
            await self.stop()
            self.report["after_repair_shutdown_files"] = self.snapshot_files()
            cycle = await self.start("second_clean_restart")
            assert not cycle["missing_index_paths"], cycle
            await self.verify("second_clean_restart")

            await self.sql("INSERT INTO empty_inline VALUES (1,'created-after-repair',7),(2,'delete-after-repair',8)")
            await self.sql("UPDATE empty_inline SET bucket=9 WHERE id=1")
            await self.sql("DELETE FROM empty_inline WHERE id=2")
            self.empty_expected = [(1, "created-after-repair", 9)]
            await self.sql("UPDATE populated SET bucket=99,payload='updated-中文' WHERE id=0")
            self.expected[0] = (0, "code-000000", 99, "updated-中文")
            await self.sql("DELETE FROM populated WHERE id=1")
            self.expected.pop(1)
            row = (len(self.expected) + 2, "new-code", 7, "new-value")
            await self.sql("INSERT INTO populated VALUES (%s,%s,%s,%s)", row)
            self.expected[row[0]] = row
            tx = await self.connect(SCHEMA, autocommit=False)
            try:
                async with tx.cursor() as cursor:
                    await cursor.execute("UPDATE populated SET payload='uncommitted' WHERE id=3")
                await self.stop(crash=True)
            finally:
                tx.close()
            await self.start("crash_restart")
            await self.verify("crash_restart_committed_and_uncommitted")
            await self.stop()

            sid = next(i for i, name in self.table_names.items() if name == f"{SCHEMA}/populated")
            primary = self.data / "objects/indexes" / str(sid) / "1/1.idx"
            assert primary.is_file() and primary.resolve().is_relative_to(self.data.resolve()), primary
            self.report["deliberately_removed_test_index"] = str(primary.relative_to(self.data))
            primary.unlink()
            cycle = await self.start("missing_populated_primary_restart")
            assert str(primary.relative_to(self.data)) in cycle["missing_index_paths"]
            await self.verify("missing_populated_primary_rebuilt")
            row = (8000000, "after-repair", 7, "after-repair-value")
            await self.sql("INSERT INTO populated VALUES (%s,%s,%s,%s)", row)
            self.expected[row[0]] = row
            await self.stop()
            cycle = await self.start("final_clean_restart")
            assert not cycle["missing_index_paths"], cycle
            await self.verify("post_repair_writes_survive_restart")
            self.report["passed"] = True
        finally:
            await self.stop()
            (self.root / "report.json").write_text(json.dumps(self.report, ensure_ascii=False, indent=2))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--work-dir", type=Path, help="Must not already exist")
    parser.add_argument("--port", type=int, default=18758)
    parser.add_argument("--rows", type=int, default=2000)
    args = parser.parse_args()
    assert args.binary.is_file() and args.rows >= 64
    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=False)
        root = args.work_dir.resolve()
    else:
        root = Path(tempfile.mkdtemp(prefix="dbclaw-index-probe-"))
    print(f"Evidence directory: {root}", flush=True)
    await Probe(args.binary.resolve(), root, args.port, args.rows).run()


if __name__ == "__main__":
    asyncio.run(main())
