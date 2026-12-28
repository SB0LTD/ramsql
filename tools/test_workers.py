"""Shared-store correctness under native socket reactors; no scaling assertion."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import select
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from test_postgres_compat import running_ramsql
from test_server import PG, Server, connection, errors, expect_closed, expect_error, query_packet, packet, rows
from benchmark import process_memory

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'.sig-cache/client-deps'))


def cancel_during_work(binary):
    with Server(binary,max_clients=16,extra_arguments=('--workers','4')) as server:
        pg=PG(server.raw())
        try:
            startup=pg.startup()
            pg.ok('CREATE TABLE work(id INT PRIMARY KEY,value INT)')
            for start in range(0,256,64):
                pg.ok('INSERT INTO work VALUES '+','.join(f'({i},{i})' for i in range(start,start+64)))
            keys=[struct.unpack('!II',body) for tag,body in startup if tag==b'K']
            assert len(keys)==1
            # CPU work that is slow by construction (tools/test_server.py
            # SLOW_CONTROL_QUERY): a nested-loop join, predicate over every row.
            slow=('SELECT a.id FROM work a, work b, work c '
                  'WHERE a.value + b.value + c.value < 0')
            pg.sock.sendall(query_packet(slow))
            time.sleep(0.02)
            with server.raw() as cancel:
                payload=struct.pack('!IIII',16,80877102,*keys[0])
                cancel.sendall(payload[:5]);time.sleep(0.005);cancel.sendall(payload[5:])
                expect_closed(PG(cancel))
            expect_error(pg.ready(),'57014')
            pg.ok('SELECT COUNT(*) FROM work',[['256']])
        finally:
            pg.close()


def lock_release_wakes_other_reactor(binary,rounds=80,extra=(),attempts=4):
    """A statement parked on a row lock resumes when another reactor's COMMIT releases it, not at its reactor's next
    timed pass (that wait used to be up to 10 ms: dbMeter transactions p99 21 ms at 8 clients).

    What is measured includes how soon the machine runs the threads it wakes, and a shared runner can be late by itself.
    So every round is followed by a control round: the same two reactors, the same idle time before it and the same
    statements, but nobody waits for a lock. Late control rounds show a machine that wakes threads late whatever the
    server does; only then is the measurement repeated. The limit itself is the same on every machine, and the test
    passes only with a measurement that keeps to it."""
    with Server(binary,max_clients=16,extra_arguments=('--workers','4',*extra)) as server:
        # Slots 0 and 1 belong to different reactors (slot % reactors) and nothing migrates them without locality.
        holder,waiter=PG(server.raw()),PG(server.raw())
        try:
            holder.startup();waiter.startup()
            holder.ok('CREATE TABLE hot(id INT PRIMARY KEY,v INT)')
            holder.ok('INSERT INTO hot VALUES(1,0)')
            noisy=[]
            for attempt in range(attempts):
              resumes,controls=[],[]
              for _ in range(rounds):
                holder.ok('BEGIN',status=b'T')
                holder.ok('UPDATE hot SET v=v+1 WHERE id=1',status=b'T')
                waiter.sock.sendall(query_packet('UPDATE hot SET v=v+1 WHERE id=1'))
                time.sleep(0.03)
                readable,_,_=select.select([waiter.sock],[],[],0)
                assert not readable,'the waiter must be parked on the row lock'
                started=time.perf_counter()
                holder.sock.sendall(query_packet('COMMIT'))
                messages=waiter.ready()
                resumes.append(time.perf_counter()-started)
                assert not errors(messages) and messages[-1]==(b'Z',b'I'),messages
                assert not errors(holder.ready())
                # The control round: COMMIT wakes one reactor, the UPDATE after it the other.
                holder.ok('BEGIN',status=b'T')
                holder.ok('UPDATE hot SET v=v+1 WHERE id=1',status=b'T')
                time.sleep(0.03)
                started=time.perf_counter()
                holder.ok('COMMIT')
                waiter.ok('UPDATE hot SET v=v+1 WHERE id=1')
                controls.append(time.perf_counter()-started)
              late,late_controls=(sum(r>0.005 for r in times) for times in (resumes,controls))
              if late<=1 or late_controls==0: break
              noisy.append((late,late_controls))
            holder.ok('SELECT v FROM hot WHERE id=1',[[str(4*rounds*(attempt+1))]])
        finally:
            holder.close();waiter.close()
    resumes.sort()
    # Released locks wake the waiting reactor at once (well under 1 ms here). A waiter left to its reactor's timed
    # recheck resumed after ~10 ms in several rounds of every run; one late round is allowed for scheduler noise.
    assert late<=1,f'{late} of {rounds} lock waiters resumed after more than 5 ms: {[round(r*1000,2) for r in resumes[-late:]]}; ' \
                   f'late control rounds: {late_controls}; earlier (late, late controls): {noisy}'
    return dict(rounds=rounds,median_ms=round(resumes[len(resumes)//2]*1000,3),max_ms=round(resumes[-1]*1000,3),late=late,late_controls=late_controls,repeated=len(noisy))


def extended_packets(source,values=()):
    """Actual Parse/Bind/Describe/Execute/Sync, including typed parameters."""
    parse=b'\0'+source.encode()+b'\0'+struct.pack('!H',len(values))+b''.join(struct.pack('!I',23) for _ in values)
    bind=b'\0\0'+struct.pack('!HH',0,len(values))
    for value in values:
        raw=str(value).encode();bind+=struct.pack('!I',len(raw))+raw
    bind+=struct.pack('!H',0)
    return packet(b'P',parse)+packet(b'B',bind)+packet(b'D',b'P\0')+packet(b'E',b'\0'+struct.pack('!I',0))+packet(b'S')


def parallel_read_and_writer_gate(binary,extended=False):
    """Prove wire-level read overlap and publication exclusion, without timing throughput."""
    with Server(binary,max_clients=16,extra_arguments=('--workers','4')) as server:
        clients=[PG(server.raw()) for _ in range(3)]
        try:
            startup=[pg.startup() for pg in clients]
            slow,fast,writer=clients
            slow.ok('CREATE TABLE overlap(id INT PRIMARY KEY,value INT)')
            for start in range(0,256,64):
                slow.ok('INSERT INTO overlap VALUES '+','.join(f'({i},{i})' for i in range(start,start+64)))
            # The long read has SLOW_CONTROL_QUERY's shape (a nested-loop join).
            query=('/* reviewer /* nested */ comment */\n-- JDBC source header\nSELECT a.id FROM overlap a, overlap b, overlap c '
                   'WHERE a.value + b.value + c.value < 0')
            def send_read(pg,source,prepare_first=False):
                encoded=extended_packets(source) if extended else query_packet(source)
                if extended and prepare_first:
                    # Drain Parse/Bind/Describe acknowledgments explicitly;
                    # pending metadata must not be mistaken for query completion.
                    pg.sock.sendall(encoded[:-15]+packet(b'H'))
                    for expected_tag in (b'1',b'2',b'T'):
                        tag,_=pg.message();assert tag==expected_tag,(tag,expected_tag)
                    encoded=encoded[-15:]
                pg.sock.sendall(encoded)
            def read(pg,source,expected):
                send_read(pg,source);messages=pg.ready();assert not errors(messages),errors(messages)
                assert rows(messages)==expected,(source,rows(messages),expected)
            send_read(slow,query,prepare_first=True)
            time.sleep(0.04)
            read(fast,'SELECT value FROM overlap WHERE id=1',[['1']])
            assert not select.select([slow.sock],[],[],0)[0], 'long query ended before overlap was demonstrated'
            writer.sock.sendall(query_packet('UPDATE overlap SET value=99 WHERE id=1'))
            assert not select.select([writer.sock],[],[],0.04)[0], 'writer published during an active reader'
            keys=[struct.unpack('!II',body) for tag,body in startup[0] if tag==b'K']
            assert len(keys)==1
            with server.raw() as cancel:
                cancel.sendall(struct.pack('!IIII',16,80877102,*keys[0]))
                expect_closed(PG(cancel))
            expect_error(slow.ready(),'57014')
            assert not errors(writer.ready()), 'queued writer failed after reader cancellation'
            read(fast,'SELECT value FROM overlap WHERE id=1',[['99']])
            slow.ok('SELECT COUNT(*) FROM overlap',[['256']])
            writer.ok('BEGIN',status=b'T')
            writer.ok('UPDATE overlap SET value=100 WHERE id=1',status=b'T')
            read(fast,'SELECT value FROM overlap WHERE id=1',[['99']])
            writer.ok('ROLLBACK')
            read(fast,'SELECT value FROM overlap WHERE id=1',[['99']])
            fast.ok('SET statement_timeout=20')
            send_read(fast,query);expect_error(fast.ready(),'57014')
            fast.ok('SET statement_timeout=0')
            read(fast,'SELECT value FROM overlap WHERE id=1',[['99']])
        finally:
            for pg in clients:pg.close()


def concurrent_prepared_reads(binary):
    """Named statements with changing typed parameters and binary results."""
    import psycopg
    with Server(binary,max_clients=16,extra_arguments=('--workers','4')) as server:
        with psycopg.connect(host='127.0.0.1',port=server.port,user='postgres',dbname='ramsql',autocommit=True) as seed:
            seed.execute('CREATE TABLE prepared_reads(id INT PRIMARY KEY,g INT NOT NULL,value INT NOT NULL,label TEXT)')
            for start in range(0,512,64):
                seed.execute('INSERT INTO prepared_reads VALUES '+','.join(f"({i},{i%16},{i*7-9},'row-{i}')" for i in range(start,start+64)))
        def reader(identity):
            with psycopg.connect(host='127.0.0.1',port=server.port,user='postgres',dbname='ramsql',autocommit=True,prepare_threshold=0) as db:
                with db.cursor(binary=True) as cursor:
                    for trial in range(40):
                        key=(identity*31+trial*17)%512
                        cursor.execute('SELECT id,value,label FROM prepared_reads WHERE id=%s',(key,),prepare=True)
                        assert cursor.fetchall()==[(key,key*7-9,f'row-{key}')]
                        group=(identity+trial)%16
                        cursor.execute('SELECT id,value FROM prepared_reads WHERE g=%s AND value>0',(group,),prepare=True)
                        assert cursor.fetchall()==[(i,i*7-9) for i in range(512) if i%16==group and i*7-9>0]
            return identity
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sorted(pool.map(reader,range(8)))==list(range(8))


def concurrent_join_and_aggregate_reads(binary):
    """Check full three-table results through simultaneous simple-query clients."""
    with Server(binary,max_clients=16,extra_arguments=('--workers','4','--work-rows','4096')) as server:
        seed=PG(server.raw());seed.startup()
        try:
            seed.ok('CREATE TABLE sales(id INT PRIMARY KEY,store INT,product INT,amount INT)')
            seed.ok('CREATE TABLE products(id INT PRIMARY KEY,multiplier INT)')
            seed.ok('CREATE TABLE stores(id INT PRIMARY KEY,region INT)')
            seed.ok('INSERT INTO products VALUES '+','.join(f'({i},{i+1})' for i in range(8)))
            seed.ok('INSERT INTO stores VALUES '+','.join(f'({i},{i%4})' for i in range(16)))
            for start in range(0,1024,64):
                seed.ok('INSERT INTO sales VALUES '+','.join(
                    f'({i},{i%16},{i%8},{i*17%101-50})' for i in range(start,start+64)))
        finally:seed.close()
        def read(identity):
            pg=PG(server.raw());pg.startup()
            try:
                for trial in range(12):
                    region=(identity+trial)%4
                    selected=[i for i in range(1024) if i%4==region]
                    expected=sum((i*17%101-50)*(i%8+1) for i in selected)
                    pg.ok('SELECT s.region,COUNT(*),SUM(f.amount*p.multiplier) FROM sales f '
                          'JOIN products p ON p.id=f.product JOIN stores s ON s.id=f.store '
                          f'WHERE s.region={region} GROUP BY s.region',[[str(region),str(len(selected)),str(expected)]])
                    store=(identity*3+trial)%16
                    selected=range(store,1024,16)
                    pg.ok('WITH chosen AS (SELECT amount FROM sales '
                          f'WHERE store={store}) SELECT COUNT(*),SUM(amount) FROM chosen',
                          [[str(len(selected)),str(sum(i*17%101-50 for i in selected))]])
                return identity
            finally:pg.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sorted(pool.map(read,range(8)))==list(range(8))


def worker_scratch_reuse(binary):
    caps=json.loads(subprocess.check_output([str(binary),'--capabilities','--workers','4']))
    with Server(binary,max_clients=8,extra_arguments=('--workers','4')) as server:
        clients=[PG(server.raw()) for _ in range(8)]
        try:
            for pg in clients:pg.startup()
            clients[0].ok('CREATE TABLE clock(t TIMESTAMPTZ)')
            clients[0].ok("INSERT INTO clock VALUES('2024-01-02 00:00:00+00')")
            # Every reactor warms one context; the next four clients reuse it.
            for pg in clients[:4]:pg.ok('SELECT 1',[['1']])
            before=process_memory(server.process)
            zones=[('UTC','2024-01-02 00:00:00+00'),('UTC+2','2024-01-01 22:00:00-02'),
                   ('UTC-3','2024-01-02 03:00:00+03')]
            for identity,pg in enumerate(clients):pg.ok(f"SET TIME ZONE '{zones[identity%3][0]}'")
            for _ in range(8):
                for identity,pg in enumerate(clients):
                    pg.ok('SELECT t FROM clock',[[zones[identity%3][1]]])
            after=process_memory(server.process)
            assert before and after,(before,after)
            metric='private_commit_bytes' if os.name=='nt' else 'virtual_bytes'
            growth=after[metric]-before[metric]
            # Page rounding and OS bookkeeping may vary, but another four full
            # contexts must not be reserved when the second set of clients reads.
            allowance=max(1024*1024,caps['read_context_payload_bytes_per_worker']//2)
            assert growth<allowance,(metric,growth,allowance,before,after)
            return dict(metric=metric,growth_bytes=growth,payload_bytes_per_worker=caps['read_context_payload_bytes_per_worker'],
                        before=before,after=after,clients=8,workers=4)
        finally:
            for pg in clients:pg.close()


def reactor_cpu_handoffs(binary):
    """Drive one prepared session from several receive CPUs without reconnecting."""
    if sys.platform != 'linux':
        return 0
    import psycopg
    original_mask = os.sched_getaffinity(0)
    cpus = sorted(original_mask)[:4]
    if len(cpus) < 2:
        return 0

    def pinned_ticks(process):
        ticks = {cpu: 0 for cpu in cpus}
        for task in Path(f'/proc/{process.pid}/task').iterdir():
            mask = os.sched_getaffinity(int(task.name))
            if len(mask) != 1 or not mask <= ticks.keys():
                continue
            fields = (task / 'stat').read_text().rsplit(')', 1)[1].split()
            ticks[next(iter(mask))] += int(fields[11]) + int(fields[12])
        return ticks

    arguments = ('--workers', str(len(cpus)), '--reactor-cpu-locality', '--reactor-stats')
    os.sched_setaffinity(0, cpus)
    try:
        with Server(binary, max_clients=12, extra_arguments=arguments) as server:
            with psycopg.connect(host='127.0.0.1', port=server.port, user='postgres', dbname='ramsql',
                                 autocommit=True, prepare_threshold=0, connect_timeout=5) as client:
                backend = client.execute('SELECT pg_backend_pid()').fetchone()
                client.execute('CREATE TABLE locality_keys(id INT PRIMARY KEY, value INT)')
                client.execute('INSERT INTO locality_keys VALUES (1,37), (2,48)')
                sql = 'SELECT value FROM locality_keys WHERE id=%s'
                for cpu in reversed(cpus):
                    os.sched_setaffinity(0, {cpu})
                    # Bracket more than two receive-CPU sampling intervals
                    # regardless of the driver's or the runner's throughput.
                    settle_until = time.monotonic() + .065
                    while time.monotonic() < settle_until:
                        assert client.execute(sql, (1,), prepare=True).fetchone() == (37,)
                    before = pinned_ticks(server.process)
                    check_until = time.monotonic() + .120
                    while time.monotonic() < check_until:
                        assert client.execute(sql, (2,), prepare=True).fetchone() == (48,)
                    after = pinned_ticks(server.process)
                    used = {core: after[core] - before[core] for core in cpus}
                    assert used[cpu] > max(used[core] for core in cpus if core != cpu), (cpu, used)
                    assert client.execute('SELECT pg_backend_pid()').fetchone() == backend
            deadline = time.monotonic() + 2
            while True:
                reports = [json.loads(line)['reactor_stats'] for line in server.errors if line.startswith('{"reactor_stats"')]
                handoffs = sum(report['locality_handoffs'] for report in reports)
                if handoffs >= len(cpus) - 1:
                    return handoffs
                assert time.monotonic() < deadline, reports
                time.sleep(.02)
    finally:
        os.sched_setaffinity(0, original_mask)


def prepared_statements(binary):
    """Named prepared statements on several workers: Parse and Sync alone, as
    PQprepare sends them, for writes and for reads only the writer may run."""
    import psycopg
    with running_ramsql(binary,extra_arguments=('--workers','4','--max-clients','8')) as conn:
        with psycopg.connect(**conn,prepare_threshold=0) as db:
            db.execute('CREATE TABLE prepared_writes(id INT PRIMARY KEY,value INT)')
            db.execute('CREATE SEQUENCE prepared_numbers')
            db.execute('INSERT INTO prepared_writes VALUES (1,10),(2,20)')
            db.execute('INSERT INTO prepared_writes SELECT 3,30')
            db.execute('INSERT INTO prepared_writes VALUES (%s,%s)',(4,40))
            db.execute('UPDATE prepared_writes SET value=11 WHERE id=1')
            db.execute('DELETE FROM prepared_writes WHERE id=2')
            assert db.execute('INSERT INTO prepared_writes VALUES (5,50) RETURNING value').fetchall()==[(50,)]
            assert db.execute('WITH gone AS (DELETE FROM prepared_writes WHERE id=3 RETURNING value) SELECT * FROM gone').fetchall()==[(30,)]
            assert db.execute("SELECT nextval('prepared_numbers')").fetchone()==(1,)
            assert db.execute('SELECT value FROM prepared_writes WHERE id=1 FOR UPDATE').fetchone()==(11,)
            for _ in range(3):
                assert db.execute('SELECT id,value FROM prepared_writes ORDER BY id').fetchall()==[(1,11),(4,40),(5,50)]
            try:db.execute('INSERT INTO prepared_missing VALUES (1)')
            except psycopg.errors.UndefinedTable:pass
            else:raise AssertionError('PREPARE accepted an unknown table')
    return 13


def counter_readings(conn):
    """The shared counter as a new connection reads it: one reading when it is
    right, else what later readings (by key and by scan) say too."""
    import psycopg
    def read(sql):
        with psycopg.connect(**conn) as db:return db.execute(sql).fetchone()
    readings=[read('SELECT value FROM counter WHERE id=1')]
    if readings[0]!=(800,):
        for pause in (0,.05,.5,2):
            time.sleep(pause)
            readings+=[read('SELECT value FROM counter WHERE id=1'),read('SELECT value,xmin::text,ctid::text FROM counter')]
    return readings


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary',type=Path,default=ROOT/'sig-out/bin'/('ramsql.exe' if os.name=='nt' else 'ramsql'))
    parser.add_argument('--smoke',action='store_true',help='shared counter, durable restart and concurrent joins only (for Debug builds)')
    args=parser.parse_args();binary=args.binary.resolve(strict=True)
    import psycopg
    capabilities=json.loads(subprocess.check_output([str(binary),'--capabilities']))
    if sys.platform!='darwin':assert capabilities['libc_linked'] is False,'Windows/Linux runtime must not link allocator-backed CRT/pthreads'
    # macOS links libc and starts its workers with pthreads (ZPM worker_thread).
    assert capabilities['native_workers_available'],'every release binary must provide native workers'
    parallel_caps=json.loads(subprocess.check_output([str(binary),'--capabilities','--workers','4']))
    assert parallel_caps['parallel_simple_reads'] and parallel_caps['sql_execution_workers']==4
    assert parallel_caps['parallel_extended_reads']
    assert parallel_caps['exclusive_sql_workers']==1
    if not args.smoke:
        # Reuse the complete framing/fairness/cleanup contracts with native reactors.
        subprocess.run([sys.executable,str(ROOT/'tools/test_server.py'),'--binary',str(binary),'--workers','4'],check=True)
        for suite in ('test_clients.py','test_auth.py'):
            subprocess.run([sys.executable,str(ROOT/'tools'/suite),'--binary',str(binary),'--workers','4'],check=True)
    with tempfile.TemporaryDirectory(prefix='ramsql-worker-restart-') as directory:
        wal=Path(directory)/'database.wal'
        options=('--workers','4','--max-clients','32')
        with running_ramsql(binary,extra_arguments=options,data_path=wal,create_data=True) as conn:
            with psycopg.connect(**conn,prepare_threshold=None) as db:
                db.execute('CREATE TABLE counter(id INT PRIMARY KEY,value INT)')
                db.execute('INSERT INTO counter VALUES(1,0)')
            def increments(identity):
                with psycopg.connect(**conn,prepare_threshold=None) as db:
                    for _ in range(100):
                        updated=db.execute('UPDATE counter SET value=value+1 WHERE id=1',prepare=False).rowcount
                        assert updated==1,updated
                    return identity
            with ThreadPoolExecutor(max_workers=8) as pool:
                assert sorted(pool.map(increments,range(8)))==list(range(8))
            counted=counter_readings(conn)
        with running_ramsql(binary,extra_arguments=options,data_path=wal) as conn:
            restarted=counter_readings(conn)
        # Both together: whether an update was lost, shown late or not logged.
        assert counted==[(800,)] and restarted==[(800,)],dict(counted=counted,after_restart=restarted)
    prepared=prepared_statements(binary)
    if args.smoke:
        # Debug reactor frames are far larger than optimized ones; this is the
        # regression check that workers can run real queries in a Debug build.
        concurrent_join_and_aggregate_reads(binary)
        print(json.dumps(dict(suite='workers-smoke',passed=True,reactors=4,shared_counter_updates=800,durable_restart=True,prepared_statements=prepared,
                             three_way_join_and_cte_queries=192)))
        return
    cancel_during_work(binary)
    lock_wakeup=lock_release_wakes_other_reactor(binary)
    if sys.platform.startswith('linux'):
        # --reactor-idle-priority: the same hand-offs with SCHED_IDLE reactors.
        lock_wakeup['idle_priority']=lock_release_wakes_other_reactor(binary,extra=('--reactor-idle-priority',))
    parallel_read_and_writer_gate(binary)
    parallel_read_and_writer_gate(binary,extended=True)
    concurrent_prepared_reads(binary)
    handoffs=reactor_cpu_handoffs(binary)
    concurrent_join_and_aggregate_reads(binary)
    scratch=worker_scratch_reuse(binary)
    print(json.dumps(dict(suite='workers',passed=True,reactors=4,shared_counter_updates=800,durable_restart=True,running_cancel=True,
                         concurrent_reads=True,writer_exclusion=True,uncommitted_visibility=True,three_way_join_and_cte_queries=192,
                         worker_scratch_reuse=True,reader_session_isolation=True,scratch_reuse=scratch,
                         extended_read_overlap=True,extended_writer_exclusion=True,extended_cancel_timeout=True,
                         named_prepared_binary_queries=640,reactor_cpu_handoffs=handoffs,lock_wakeup=lock_wakeup)))


if __name__=='__main__':main()
