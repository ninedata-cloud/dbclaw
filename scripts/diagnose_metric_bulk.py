"""Compare compiled Core and precompiled native inserts on disposable million-row clones."""
import argparse
import asyncio
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sqlalchemy import MetaData,func,insert,select,text
from scripts.benchmark_metric_stores import Benchmark,Digest,Server,TABLES

NAMESPACE='dbclaw_poc_bulk_diagnosis'


async def run(root,args,kind):
    server=Server(kind,args,root/kind)
    engine=None
    created=False
    out={'engine':kind,'phases':[]}
    try:
        out['startup']=await server.start('bulk_diagnosis')
        engine=server.engine()
        md=MetaData()
        source=TABLES['datasource']
        target=source.to_metadata(md,schema=NAMESPACE)
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE DATABASE {NAMESPACE}' if kind=='wodenbase' else f'CREATE SCHEMA {NAMESPACE}'))
            created=True
            await conn.run_sync(md.create_all)
            await conn.execute(text('SET SESSION max_execution_time=0' if kind=='wodenbase' else 'SET LOCAL statement_timeout=0'))
            started=time.perf_counter()
            statement=insert(target).from_select(list(source.c.keys()),select(source).where(source.c.id<=1000000),include_defaults=False)
            if kind=='wodenbase' and getattr(args,'profile_clone',False):
                task=asyncio.create_task(conn.execute(statement))
                await asyncio.sleep(1)
                sample=await asyncio.create_subprocess_exec('/usr/bin/sample',str(server.proc.pid),'2','1','-file',str(root/'bulk_clone_cpu_sample.txt'),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
                output,_=await sample.communicate()
                out['profile']={'returncode':sample.returncode,'output':output.decode()[-1000:]}
                await task
            else:await conn.execute(statement)
        out['clone_seconds']=time.perf_counter()-started
        async with engine.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(target))==1000000
            await conn.commit()
            try:
                await conn.execute(text('CHECKPOINT'))
                await conn.commit()
                out['checkpoint_before_probe']=True
            except Exception as exc:
                out['checkpoint_error']=repr(exc)
                await conn.rollback()
        print(kind,'million-row clone ready',out['clone_seconds'],flush=True)
        gen=Benchmark(args,server)
        compiled=insert(target).values([gen.row('datasource',1000001+i) for i in range(500)]).compile(dialect=engine.dialect)
        processors=compiled._bind_processors
        ordinal=compiled.positiontup
        template_keys=list(compiled.params)
        names=[(key,*key.rsplit('_m',1)) for key in template_keys]
        native=[]
        native_prepared=[]
        for _ in range(4):
            conn=await server.raw_connect('dbclaw_poc_metricbench')
            if kind=='wodenbase':await conn.autocommit(False)
            native.append(conn)
            native_prepared.append(await conn.prepare(str(compiled)) if kind=='postgresql' else None)
        connections=await asyncio.gather(*(engine.connect() for _ in range(4)))
        for conn in connections:await conn.close()

        for phase,number in [('core_a',0),('native_precompiled',1),('wire_ready',2),('core_b',3)]:
            packs=[[gen.row('datasource',1000001+number*10000+i+j) for j in range(500)] for i in range(0,10000,500)]
            wire=[]
            preparation=time.perf_counter()
            if phase=='wire_ready':
                for rows in packs:
                    params={key:rows[int(index)][name] for key,name,index in names}
                    params={key:processors[key](value) if key in processors else value for key,value in params.items()}
                    values=tuple(params[key] for key in ordinal)
                    if kind=='wodenbase':
                        async with native[0].cursor() as cursor: wire.append(cursor.mogrify(str(compiled),values).encode('utf8'))
                    else:wire.append(values)
            preparation=time.perf_counter()-preparation
            queue=asyncio.Queue()
            for index,pack in enumerate(packs):queue.put_nowait((pack,wire[index] if wire else None))
            samples=[]
            started=time.perf_counter()
            async def worker(worker_id):
                async with engine.connect() as core:
                    raw=native[worker_id]
                    while not queue.empty():
                        rows,prepared_wire=queue.get_nowait()
                        tick=time.perf_counter()
                        if phase.startswith('core'):
                            await core.execute(insert(target).values(rows))
                            await core.commit()
                        else:
                            if phase=='wire_ready':values=prepared_wire
                            else:
                                params={key:rows[int(index)][name] for key,name,index in names}
                                params={key:processors[key](value) if key in processors else value for key,value in params.items()}
                                values=tuple(params[key] for key in ordinal)
                            if kind=='wodenbase':
                                async with raw.cursor() as cursor:
                                    await cursor.execute(values) if phase=='wire_ready' else await cursor.execute(str(compiled),values)
                                await raw.commit()
                            else:
                                tx=raw.transaction()
                                await tx.start()
                                await native_prepared[worker_id].fetch(*values)
                                await tx.commit()
                        samples.append((time.perf_counter()-tick)*1000)
            await asyncio.gather(*(worker(i) for i in range(4)))
            elapsed=time.perf_counter()-started
            record={'phase':phase,'rows':10000,'seconds':elapsed,'rows_per_second':10000/elapsed,'median_batch_ms':statistics.median(samples),'batch_ms':samples,'outside_timer_preparation_seconds':preparation}
            out['phases'].append(record)
            print(kind,phase,round(record['rows_per_second']),record['median_batch_ms'],flush=True)
        expected,actual=Digest(),Digest()
        fields=gen.fields('datasource')
        for number in range(1000001,1040001):
            row=gen.row('datasource',number)
            expected.add({field:row[field] for field in fields})
        async with engine.connect() as conn:
            result=await conn.stream(select(*(target.c[field] for field in fields)).where(target.c.id>1000000))
            async for rows in result.partitions(1000):
                for row in rows:actual.add(dict(zip(fields,row)))
        assert actual.value()==expected.value(),(actual.value(),expected.value())
        out['new_rows_verified']=actual.value()
        for conn in native:
            conn.close() if kind=='wodenbase' else await conn.close()
        out['completed']=True
    finally:
        if created and engine:
            async with engine.begin() as conn:
                if kind=='wodenbase':
                    await conn.execute(text('SET SESSION wb_recyclebin=OFF'))
                    await conn.execute(text(f'DROP DATABASE {NAMESPACE}'))
                else:await conn.execute(text(f'DROP SCHEMA {NAMESPACE} CASCADE'))
            out['clone_removed']=True
        if engine:await engine.dispose()
        await server.stop()
        prefix='bulk_diagnosis_profiled' if getattr(args,'profile_clone',False) else 'bulk_diagnosis'
        (root/f'{prefix}_{kind}.json').write_text(json.dumps(out,indent=2,default=str))


async def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--benchmark-dir',type=Path,required=True)
    parser.add_argument('--profile-clone',action='store_true')
    parser.add_argument('--engines',default='wodenbase,postgresql')
    opts=parser.parse_args()
    root=opts.benchmark_dir.resolve()
    assert any(root.is_relative_to(p.resolve()) for p in [Path('/tmp'),Path(tempfile.gettempdir())])
    assert root.name.startswith('dbclaw-metric-benchmark')
    args=argparse.Namespace(**json.loads((root/'environment.json').read_text())['parameters'])
    for key in ['wodenbase_binary','postgres_bin','work_dir']:setattr(args,key,Path(getattr(args,key)))
    args.profile_clone=opts.profile_clone
    for kind in opts.engines.split(','):
        assert kind in ['wodenbase','postgresql']
        await run(root,args,kind)


if __name__=='__main__':asyncio.run(main())
