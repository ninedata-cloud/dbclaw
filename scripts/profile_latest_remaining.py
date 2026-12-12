"""Read-only profiling of lateral latest-value queries in an owned benchmark."""
import argparse
import asyncio
import hashlib
import json
from collections import Counter
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.benchmark_metric_stores import Benchmark, SCHEMA, Server, summary
from scripts.diagnose_wodenbase_latest import normalized


def summarize_sample(path):
    """Partition query thread stack observations without double counting frames.

    macOS sample counts include blocked/scheduled-out observations: these are
    stack sample shares, not measured CPU-time shares. Idle threads are excluded.
    """
    lines = path.read_text().split('Call graph:\n')[1].split('Total number in stack')[0].splitlines()
    nodes, stack = [], []
    for line in lines:
        match = re.match(r'^([ +!:|]*)(\d+) (.+)$', line)
        if not match:
            continue
        depth = len(match[1])
        while stack and stack[-1]['depth'] >= depth:
            stack.pop()
        node = {'depth':depth, 'n':int(match[2]), 'name':match[3].split('  (in ')[0],
                'children':0, 'path':[n['name'] for n in stack]}
        if stack:
            stack[-1]['children'] += node['n']
        stack.append(node)
        nodes.append(node)
    inclusive, leaves, buckets = Counter(), Counter(), Counter()
    total = waits = 0
    for node in nodes:
        path = node['path'] + [node['name']]
        own = node['n'] - node['children']
        assert own >= 0
        if not any('StorageQueryEngine::execute_single_statement_tail' in n for n in path):
            continue
        total += own
        for frame in set(path):
            inclusive[frame] += own
        leaves[node['name']] += own
        if any('plan_prepared_physical_select::build' in n for n in path):
            bucket = 'planning_zone_estimation' if any('zone_map_cost_estimate_inner' in n for n in path) else 'planning_other'
        elif any('execute_compiled_select' in n for n in path):
            bucket = 'compiled_execution'
        else:
            bucket = 'query_other'
        buckets[bucket] += own
        if any('psynch_mutexwait' in n or 'ulock_wait' in n or '__psynch_rw' in n for n in path):
            waits += own
    return {'query_stack_samples':total, 'os_lock_wait_samples':waits,
            'exclusive_buckets':dict(buckets),
            'inclusive_frames':dict(inclusive), 'self_frames':dict(leaves)}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark-dir", type=Path, required=True)
    parser.add_argument("--zone-control", action="store_true")
    parser.add_argument("--inspect-only", action="store_true")
    parser.add_argument("--rounds", type=int, default=1)
    opts = parser.parse_args()
    assert opts.rounds >= 1
    root = opts.benchmark_dir.resolve()
    assert root.is_relative_to(Path('/tmp/mydb').resolve())
    args = argparse.Namespace(**json.loads((root / 'environment.json').read_text())['parameters'])
    for key in ('wodenbase_binary', 'postgres_bin', 'work_dir'):
        setattr(args, key, Path(getattr(args, key)))
    out = root / ('latest_inspection' if opts.inspect_only else 'latest_zone_control' if opts.zone_control else 'latest_remaining')
    out.mkdir(exist_ok=True)
    report = {'identity': json.loads((root / 'binaries.json').read_text()),
              'binary_sha256': hashlib.sha256(args.wodenbase_binary.read_bytes()).hexdigest(),
              'queries': [], 'loads': [], 'profiles': []}
    assert report['binary_sha256'] == report['identity']['wodenbase']['sha256']
    assert json.loads((root / 'wodenbase/report.json').read_text())['completed']
    def save():
        (out / 'report.json').write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))

    server = Server('wodenbase', args, root / 'wodenbase')
    conn = engine = None
    async def fetch(sql, connection=None):
        async with (connection or conn).cursor() as cur:
            await cur.execute(sql)
            return await cur.fetchall()
    async def counters():
        rows = await fetch("SELECT METRIC_NAME,METRIC_VALUE FROM information_schema.WB_ENGINE_STATUS WHERE METRIC_NAME IN ('select_operator_compiles','select_compiled_plan_hits')")
        result = {k: int(v) for k, v in rows}
        for key in ('Handler_read_rnd_next', 'Innodb_rows_read'):
            result[key] = int((await fetch(f"SHOW SESSION STATUS LIKE '{key}'"))[0][1])
        return result

    try:
        report['startup'] = await server.start(out.name)
        conn = await server.raw_connect(SCHEMA)
        engine = server.engine()
        statement = Benchmark(args, server).queries()['latest_batch'][0]
        canonical = str(statement.compile(dialect=engine.dialect, compile_kwargs={'literal_binds': True}))
        nozone = canonical.replace('LATERAL (SELECT ', 'LATERAL (SELECT /*+ NO_ZONE_MAP(datasource_metric) */ ', 1)
        assert nozone != canonical
        oracle = []
        ids = []
        fields = "JSON_EXTRACT(m.data,'$.cpu_usage') AS cpu_usage,JSON_EXTRACT(m.data,'$.qps') AS qps,JSON_EXTRACT(m.data,'$.connections_active') AS connections_active"
        tail = "AND m.metric_type='db_status' ORDER BY m.collected_at DESC,m.id DESC LIMIT 1"
        for sid in range(1, 101):
            row = (await fetch(f"SELECT m.id,{fields} FROM datasource_metric m WHERE m.datasource_id={sid} {tail}"))[0]
            ids.append((sid, row[0]))
            oracle.append((sid, *row[1:]))
        oracle, ids = normalized(oracle), normalized(ids)
        if opts.inspect_only:
            report['row_counts'] = {table: int((await fetch(f'SELECT COUNT(*) FROM {table}'))[0][0])
                                    for table in ('datasource','datasource_metric','host_metric')}
            memory_sql = "SELECT EVENT_NAME,COUNT_ALLOC,COUNT_FREE,SUM_NUMBER_OF_BYTES_ALLOC,SUM_NUMBER_OF_BYTES_FREE FROM performance_schema.memory_summary_global_by_event_name WHERE EVENT_NAME='memory/wodenbase/storage_scratch'"
            report['memory_probes'] = []
            for label, sql in [('control', 'SELECT 1'), ('baseline', canonical), ('nozone', nozone)]:
                for _ in range(3):
                    await fetch(sql)
                before = await fetch(memory_sql)
                for _ in range(10):
                    rows = await fetch(sql)
                    if label != 'control':
                        assert normalized(rows) == oracle
                after = await fetch(memory_sql)
                record = {'label':label, 'repeats':10, 'before':before, 'after':after,
                          'delta':[int(after[0][i])-int(before[0][i]) for i in range(1,5)]}
                report['memory_probes'].append(record)
                print('MEMORY',record,flush=True)
            report['plans'] = []
            point = f"SELECT {fields} FROM datasource_metric m WHERE m.datasource_id=1 {tail}"
            for label, sql in [('baseline',point),('nozone',point.replace('SELECT ', 'SELECT /*+ NO_ZONE_MAP(m) */ ',1))]:
                await fetch("SET optimizer_trace='enabled=on'")
                for prefix in ('EXPLAIN ', 'EXPLAIN FORMAT=TREE '):
                    report['plans'].append({'label':label, 'prefix':prefix, 'rows':await fetch(prefix+sql)})
                report.setdefault('optimizer_traces', []).append({'label':label, 'rows':await fetch('SELECT TRACE FROM information_schema.optimizer_trace')})
                await fetch("SET optimizer_trace='enabled=off'")
            report['compiled_counters'] = await counters()
            report['completed'] = True
            return
        async def run(label, sql, expected, repeats=15):
            for _ in range(3):
                assert normalized(await fetch(sql)) == expected
            before = await counters()
            times = []
            for _ in range(repeats):
                start = time.perf_counter()
                rows = await fetch(sql)
                times.append(time.perf_counter() - start)
                assert normalized(rows) == expected
            after = await counters()
            record = {'label': label, 'sql': sql, 'correct': True,
                      **summary(times, sum(times)),
                      'counter_delta': {k: after[k] - before[k] for k in before},
                      'repeats': repeats, 'timings_ms': [round(t*1000, 4) for t in times]}
            report['queries'].append(record)
            save()
            print(label, record['p50_ms'], record['p95_ms'], record['counter_delta'], flush=True)

        report['counter_control_before'] = await counters()
        report['counter_control_after'] = await counters()
        if opts.zone_control:
            for _ in range(3):
                await run('canonical_100', canonical, oracle, 40)
                await run('no_zone_map_100', nozone, oracle, 40)
            await run('point_no_zone_map', f"SELECT /*+ NO_ZONE_MAP(m) */ 1,{fields} FROM datasource_metric m WHERE m.datasource_id=1 {tail}", oracle[:1], 30)
            await run('no_zone_id_only_100', f"SELECT d.id,x.mid FROM datasource d JOIN LATERAL (SELECT /*+ NO_ZONE_MAP(m) */ m.id AS mid FROM datasource_metric m WHERE m.datasource_id=d.id {tail}) x ON true WHERE d.is_deleted=false", ids, 30)
            await fetch('EXPLAIN ' + nozone)
            report['hint_warnings'] = await fetch('SHOW WARNINGS')
        else:
            await run('canonical_100', canonical, oracle, 30)
        aliased = f"SELECT d.id,x.cpu_usage,x.qps,x.connections_active FROM datasource d JOIN LATERAL (SELECT {fields} FROM datasource_metric m WHERE m.datasource_id=d.id {tail}) x ON true WHERE d.is_deleted=false"
        if not opts.zone_control:
            await run('aliased_100', aliased, oracle)
        def lateral(n, projection=fields, outer='x.cpu_usage,x.qps,x.connections_active', correlation='d.id'):
            return f"SELECT d.id,{outer} FROM (SELECT id FROM datasource WHERE is_deleted=false AND id<={n}) d JOIN LATERAL (SELECT {projection} FROM datasource_metric m WHERE m.datasource_id={correlation} {tail}) x ON true"
        for n in (() if opts.zone_control else (1, 5, 20, 50, 100)):
            await run(f'id_outer_json_{n}', lateral(n), oracle[:n])
        if not opts.zone_control:
            await run('id_outer_id_100', lateral(100, 'm.id AS mid', 'x.mid'), ids)
        outside = "JSON_EXTRACT(x.data,'$.cpu_usage'),JSON_EXTRACT(x.data,'$.qps'),JSON_EXTRACT(x.data,'$.connections_active')"
        if not opts.zone_control:
            await run('id_outer_json_outside_100', lateral(100, 'm.data AS data', outside), oracle)
            await run('id_outer_fixed_inner_100', lateral(100, correlation='1'), [(sid, *oracle[0][1:]) for sid in range(1,101)])
        scalar = "SELECT d.id,x.mid FROM datasource d JOIN LATERAL (SELECT d.id AS mid) x ON true WHERE d.is_deleted=false"
        if not opts.zone_control:
            await run('scalar_lateral_100', scalar, [(sid,sid) for sid in range(1,101)])
            await run('literal_point', f"SELECT 1,{fields} FROM datasource_metric m WHERE m.datasource_id=1 {tail}", oracle[:1], 30)

        # Use exactly the original bound statement through SQLAlchemy, then the
        # same SQL as a raw COM_QUERY, keeping latency runs separate from sample.
        async def load(label, concurrency, seconds, sqlalchemy=False, profile=False, sql=canonical):
            timings, counts = [], []
            ready = 0
            gate = asyncio.Event()
            async def worker():
                nonlocal ready
                connection = await engine.connect() if sqlalchemy else await server.raw_connect(SCHEMA)
                local = []
                try:
                    for _ in range(2):
                        rows = (await connection.execute(statement)).all() if sqlalchemy else await fetch(sql, connection)
                        assert normalized(rows) == oracle
                    ready += 1
                    await gate.wait()
                    stop = time.perf_counter() + seconds
                    while time.perf_counter() < stop:
                        started = time.perf_counter()
                        rows = (await connection.execute(statement)).all() if sqlalchemy else await fetch(sql, connection)
                        local.append(time.perf_counter() - started)
                        assert normalized(rows) == oracle
                    timings.extend(local)
                    counts.append(len(local))
                finally:
                    if sqlalchemy:
                        await connection.close()
                    else:
                        connection.close()
            tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
            while ready < concurrency:
                for task in tasks:
                    if task.done():
                        task.result()
                await asyncio.sleep(.01)
            before = await counters()
            started = time.perf_counter()
            gate.set()
            if profile:
                process = await asyncio.create_subprocess_exec('/usr/bin/sample', str(server.proc.pid), '3', '1', '-file', str(out / f'{label}.sample.txt'), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                output, _ = await process.communicate()
                report['profiles'].append({'label':label, 'returncode':process.returncode, 'output':output.decode()[-1000:],
                    'stacks': summarize_sample(out / f'{label}.sample.txt') if process.returncode == 0 else None})
            await asyncio.gather(*tasks)
            elapsed = time.perf_counter() - started
            after = await counters()
            record = {'label':label, 'concurrency':concurrency, 'sqlalchemy':sqlalchemy, 'profiled':profile, 'correct':True, **summary(timings,elapsed), 'worker_counts':counts, 'counter_delta':{k:after[k]-before[k] for k in before}}
            report['loads'].append(record)
            save()
            print('LOAD', record, flush=True)
        for sa in (() if opts.zone_control else (False, True)):
            for cycle in range(opts.rounds if sa else 1):
                for c in (1, 8):
                    await load(f'{"core" if sa else "raw"}_c{c}_r{cycle+1}', c, 3, sa)
        if opts.zone_control:
            for cycle in range(3):
                for c in (1, 8):
                    await load(f'baseline_{cycle}_c{c}', c, 3)
                    await load(f'nozone_{cycle}_c{c}', c, 3, sql=nozone)
            for c in (1,8):
                await load(f'profile_nozone_c{c}', c, 5, profile=True, sql=nozone)
        else:
            for c in (1, 8):
                await load(f'profile_raw_c{c}', c, 5, profile=True)
    finally:
        if engine:
            await engine.dispose()
        if conn:
            conn.close()
        await server.stop()
        save()

    # PG's executor times and loop counts are server-side, distinct from the
    # preceding end-to-end driver timings.
    pg = Server('postgresql', args, root / 'postgresql')
    pc = None
    try:
        await pg.start(out.name)
        pc = await pg.raw_connect(SCHEMA)
        pe = pg.engine()
        ps = Benchmark(args, pg).queries()['latest_batch'][0]
        sql = str(ps.compile(dialect=pe.dialect, compile_kwargs={'literal_binds': True}))
        for _ in range(3):
            assert normalized(await pc.fetch(sql)) == oracle
        report['postgresql_oracle_matches'] = True
        report['postgresql_plan'] = json.loads(await pc.fetchval('EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) ' + sql))
        report['postgresql_loads'] = []
        for cycle in range(opts.rounds):
            for concurrency in (1,8):
                times, ready = [], 0
                gate = asyncio.Event()
                async def pg_worker():
                    nonlocal ready
                    async with pe.connect() as connection:
                        for _ in range(2):
                            assert normalized((await connection.execute(ps)).all()) == oracle
                        ready += 1
                        await gate.wait()
                        stop = time.perf_counter()+3
                        while time.perf_counter() < stop:
                            started = time.perf_counter()
                            rows = (await connection.execute(ps)).all()
                            times.append(time.perf_counter()-started)
                            assert normalized(rows) == oracle
                tasks = [asyncio.create_task(pg_worker()) for _ in range(concurrency)]
                while ready < concurrency:
                    for task in tasks:
                        if task.done():
                            task.result()
                    await asyncio.sleep(.01)
                started = time.perf_counter()
                gate.set()
                await asyncio.gather(*tasks)
                record = {'round':cycle+1,'concurrency':concurrency,'correct':True,
                          **summary(times,time.perf_counter()-started)}
                report['postgresql_loads'].append(record)
                save()
                print('PG LOAD',record,flush=True)
        await pe.dispose()
        report['completed'] = True
    finally:
        if pc:
            await pc.close()
        await pg.stop()
        save()


if __name__ == '__main__':
    asyncio.run(main())
