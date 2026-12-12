"""Append an ORM insert comparison to an owned, completed metric benchmark.

Only accepts benchmark directories made by benchmark_metric_stores.py under
the OS temporary directory; never connects to a configured business database.
"""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.datasource_metric import DatasourceMetric
from scripts.benchmark_metric_stores import Benchmark, Digest, Server, summary


async def run(root, args, kind, rows, concurrency):
    server = Server(kind, args, root / kind)
    original = json.loads((server.root / "report.json").read_text())
    assert original["completed"] and original["correctness_passed"]
    engine = None
    result = {"engine": kind, "rows": rows, "concurrency": concurrency}
    try:
        result["startup"] = await server.start("orm_insert_supplement")
        engine = server.engine()
        table = DatasourceMetric.__table__
        async with engine.begin() as conn:
            maximum = await conn.scalar(select(func.max(table.c.id)))
            if kind == "postgresql":
                # Explicit benchmark IDs did not advance PostgreSQL's sequence.
                await conn.execute(text("SELECT setval(pg_get_serial_sequence('datasource_metric','id'), :n, true)"), {"n": maximum})
        connections = await asyncio.gather(*(engine.connect() for _ in range(concurrency)))
        for conn in connections:
            await conn.execute(text("SELECT 1"))
            await conn.close()
        statements = Counter()
        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def count_statements(conn, cursor, sql, parameters, context, executemany):
            statements[sql.lstrip().split()[0].upper()] += 1

        generator = Benchmark(args, server)
        expected = Digest()
        samples = []
        allocated = 0
        fields = [column.name for column in table.columns]
        started = time.perf_counter()
        async def worker():
            nonlocal allocated
            async with AsyncSession(engine, expire_on_commit=False) as db:
                while allocated < rows:
                    number = allocated
                    allocated += 1
                    values = generator.row("datasource", maximum + number + 1)
                    values.pop("id")
                    timer = time.perf_counter()
                    snapshot = DatasourceMetric(**values)
                    db.add(snapshot)
                    await db.commit()
                    # Includes the production eager_defaults behavior. This
                    # attribute access must not cause implicit async SQL.
                    assert snapshot.id and snapshot.created_at and snapshot.updated_at
                    samples.append(time.perf_counter() - timer)
                    expected.add({field: getattr(snapshot, field) for field in fields})
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        elapsed = time.perf_counter() - started
        event.remove(engine.sync_engine, "before_cursor_execute", count_statements)
        actual = Digest()
        async with engine.connect() as conn:
            records = await conn.execute(select(table).where(table.c.id > maximum))
            for row in records.mappings():
                actual.add(dict(row))
        assert actual.value() == expected.value()
        result.update(summary(samples, elapsed, rows_per_second=round(rows / elapsed, 2)))
        result.update(statements=dict(statements), expected=expected.value(), actual=actual.value(),
                      correctness_passed=True, latency_ms=[round(x * 1000, 6) for x in samples])
        print(f"{kind}: ORM {result['rows_per_second']} rows/s, p95={result['p95_ms']} ms, SQL={dict(statements)}, all fields verified", flush=True)
    finally:
        if engine:
            await engine.dispose()
        await server.stop()
        (server.root / "orm_insert_report.json").write_text(json.dumps(result, indent=2, default=str))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-dir", required=True, type=Path)
    parser.add_argument("--rows", type=int, default=4000)
    parser.add_argument("--concurrency", type=int, default=8)
    opts = parser.parse_args()
    root = opts.benchmark_dir.resolve()
    assert any(root.is_relative_to(path.resolve()) for path in (Path('/tmp'), Path(tempfile.gettempdir())))
    assert root.name.startswith("dbclaw-metric-benchmark")
    args = argparse.Namespace(**json.loads((root / "environment.json").read_text())["parameters"])
    for key in ("wodenbase_binary", "postgres_bin", "work_dir"):
        setattr(args, key, Path(getattr(args, key)))
    assert 0 < opts.concurrency <= 8 and opts.rows > 0
    for kind in ("wodenbase", "postgresql"):
        await run(root, args, kind, opts.rows, opts.concurrency)


if __name__ == "__main__":
    asyncio.run(main())
