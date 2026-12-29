"""A write does not wait for a long read of other tables, and one that has to wait holds back no other read.

A commit needs only the readers of the tables it changes out of the store: a long read says which tables it reads, so
a write to another table finishes while it runs. A commit to a table it reads and a schema change (which needs every
reader out) wait for it. While they do, the writer opens the gate again for new reads, and its reactor and the reactors
of other waiting writers keep serving their clients.
"""
import argparse
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import socket
import tempfile
import threading
import time
from test_server import PG, errors, query_packet, rows

ROOT=Path(__file__).resolve().parents[1]
WORKERS=4
# CPU work that is slow by construction: a nested-loop join with a predicate over every row. Canceled by the test.
SLOW='SELECT a.id FROM big a, big b, big c WHERE '+' + '.join(['a.value + b.value + c.value']*12)+' < 0'


class Running:
    """A server with four reactors; client n is served by reactor n % 4 (nothing migrates without locality)."""
    def __init__(self,binary,data=None):
        store=['--memory'] if data is None else ['--data',str(data),'--create-data']
        self.process=subprocess.Popen([str(binary),'--serve',*store,'--insecure-local','--protocol','postgres','--port','0',
                                       '--max-clients','16','--workers',str(WORKERS)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        line=self.process.stdout.readline()
        self.port=int(re.fullmatch(r'RAMSQL postgres 127\.0\.0\.1:(\d+)\n',line)[1])

    def raw(self):
        sock=socket.create_connection(('127.0.0.1',self.port),timeout=60)
        sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
        return sock

    def __enter__(self): return self

    def __exit__(self,*_):
        self.process.terminate()
        try: self.process.wait(timeout=20)
        except subprocess.TimeoutExpired: self.process.kill();self.process.wait()
        self.process.stdout.close()


def scenario(server,writes,seconds,waits_for_read=None):
    """The longest wait of a short read while `writes` (one per client) meet a long read of table big.

    `waits_for_read`: whether every one of them has to wait until that read ends, or none may (None: either)."""
    clients=[PG(server.raw()) for _ in range(9)]  # the last one only keeps the cancel request off reactor 0
    try:
        startup=[client.startup() for client in clients]
        key=next(struct.unpack('!II',body) for tag,body in startup[0] if tag==b'K')
        long=clients[0]
        # The timer ends the long read even when the cancel request below cannot get through.
        long.ok(f"SET statement_timeout='{int(seconds*1000)+2000}ms'")
        long.sock.sendall(query_packet(SLOW))
        time.sleep(0.3)
        if select_ready(long.sock): raise AssertionError(('the long read ended at once',long.ready()))
        writers=[clients[1],clients[2],clients[3]][:len(writes)]
        for client,sql in zip(writers,writes): client.sock.sendall(query_packet(sql))
        time.sleep(0.02)
        # Clients 5, 6 and 7 share the reactors of the waiting writers.
        stop=time.monotonic()+seconds
        waits=[[] for _ in range(3)]
        failures=[]
        def reads(index):
            try:
                client=clients[5+index]
                while time.monotonic()<stop:
                    began=time.monotonic()
                    client.ok(f'SELECT value FROM work WHERE id={index}',[[str(index)]])
                    waits[index].append(time.monotonic()-began)
                    time.sleep(0.001)
            except BaseException as error: failures.append(error)
        threads=[threading.Thread(target=reads,args=(index,)) for index in range(3)]
        for thread in threads: thread.start()
        time.sleep(seconds)
        waited=[not select_ready(client.sock) for client in writers]
        if select_ready(long.sock): raise AssertionError(('the long read ended by itself',long.ready()))
        if waits_for_read is not None: assert waited==[waits_for_read]*len(writes),(writes,'waited for the long read:',waited)
        with server.raw() as cancel: cancel.sendall(struct.pack('!IIII',16,80877102,*key))
        canceled=time.monotonic()
        ended=errors(long.ready())
        assert ended, 'the long read was not ended'
        cancel_ms=(time.monotonic()-canceled)*1000
        for client,sql in zip(writers,writes):
            messages=client.ready()
            assert not errors(messages),(sql,errors(messages))
        resumed=time.monotonic()-canceled
        for thread in threads: thread.join()
        if failures: raise failures[0]
        return dict(cancel_ms=round(cancel_ms,1),longest_read_ms=[round(max(w)*1000,1) for w in waits],reads=[len(w) for w in waits],writers_waited=waited,
                    writers_resumed_ms=round(resumed*1000,1))
    finally:
        for client in clients: client.close()
        time.sleep(0.05)


def progress_under_overlapping_reads(server):
    """Long reads that always overlap must not keep a writer out for good."""
    clients=[PG(server.raw()) for _ in range(4)]
    try:
        for client in clients: client.startup()
        stop=threading.Event()
        failures=[]
        # About 0.2-1 s each, from two reactors, so one is nearly always running.
        middle='SELECT count(*) FROM work a, work b, work c WHERE a.value + b.value + c.value < 0'
        def reads(client,delay):
            try:
                time.sleep(delay)
                while not stop.is_set(): client.ok(middle)
            except BaseException as error: failures.append(error)
        began=time.monotonic();clients[2].ok(middle);one=time.monotonic()-began
        threads=[threading.Thread(target=reads,args=(clients[n],n*one/2)) for n in range(2)]
        for thread in threads: thread.start()
        time.sleep(one)
        began=time.monotonic()
        clients[3].ok('INSERT INTO log VALUES(900)')
        clients[3].ok('CREATE TABLE late(id INT PRIMARY KEY)')
        waited=time.monotonic()-began
        clients[3].ok('DROP TABLE late')
        stop.set()
        for thread in threads: thread.join()
        if failures: raise failures[0]
        return dict(read_ms=round(one*1000),two_writes_ms=round(waited*1000))
    finally:
        for client in clients: client.close()
        time.sleep(0.05)


def sessions_survive_moves(server,seconds):
    """Clients that change reactor under long reads keep their transactions, locks, settings and unread requests."""
    movers,longs=[PG(server.raw()) for _ in range(9)],[PG(server.raw()) for _ in range(3)]
    try:
        for client in movers+longs: client.startup()
        movers[0].ok('CREATE TABLE account(id INT PRIMARY KEY,balance INT)')
        movers[0].ok('INSERT INTO account VALUES '+','.join(f'({n},1000)' for n in range(8)))
        stop=time.monotonic()+seconds
        failures=[];transfers=[0]*8;totals=[0]
        def guarded(work,*args):
            try: work(*args)
            except BaseException as error: failures.append(error)
        def long_reads(client,number):
            while time.monotonic()<stop:
                client.ok('SELECT count(*) FROM work a, work b, work c WHERE a.value + b.value + c.value < 0 AND a.id < '+str(40+number*60))
                time.sleep(0.02*number)
        def transfer(client,number):
            client.ok(f"SET application_name='mover{number}'")
            while time.monotonic()<stop:
                step=transfers[number]
                # Always the lower row first, so the row locks wait and never deadlock.
                low,high=sorted(((number+step)%8,(number+step*3+1)%8))
                if low==high: high=(low+1)%8;low,high=sorted((low,high))
                client.ok('BEGIN',status=b'T')
                client.ok(f'UPDATE account SET balance=balance-1 WHERE id={low}',status=b'T')
                client.ok(f'UPDATE account SET balance=balance+1 WHERE id={high}',status=b'T')
                # Two requests at once: the second waits unread in the server while the client may move.
                client.sock.sendall(query_packet('SHOW application_name')+query_packet('ROLLBACK' if step%5==4 else 'COMMIT'))
                shown=client.ready()
                assert not errors(shown) and rows(shown)==[[f'mover{number}']],(number,shown)
                ended=client.ready()
                assert not errors(ended) and ended[-1]==(b'Z',b'I'),(number,ended)
                transfers[number]=step+1
        def totals_hold(client):
            while time.monotonic()<stop:
                client.ok('SELECT sum(balance) FROM account',[['8000']])
                totals[0]+=1
        threads=[threading.Thread(target=guarded,args=(transfer,movers[n],n)) for n in range(8)]
        threads.append(threading.Thread(target=guarded,args=(totals_hold,movers[8])))
        threads+=[threading.Thread(target=guarded,args=(long_reads,client,n)) for n,client in enumerate(longs)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        if failures: raise failures[0]
        assert min(transfers)>0,transfers
        movers[0].ok('SELECT sum(balance) FROM account',[['8000']])
        movers[0].ok('DROP TABLE account')
        return dict(transfers=sum(transfers),fewest=min(transfers),totals_checked=totals[0])
    finally:
        for client in movers+longs: client.close()
        time.sleep(0.05)


def select_ready(sock):
    import select
    return bool(select.select([sock],[],[],0)[0])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary',type=Path,default=ROOT/'sig-out/bin'/('ramsql.exe' if sys.platform=='win32' else 'ramsql'))
    parser.add_argument('--seconds',type=float,default=2)
    parser.add_argument('--limit-ms',type=float,default=600,help='longest wait allowed for a short read')
    args=parser.parse_args()
    results={}
    with tempfile.TemporaryDirectory() as folder:
        for mode,data in (('memory',None),('durable',Path(folder)/'data')):
            with Running(args.binary,data) as server:
                pg=PG(server.raw());pg.startup()
                pg.ok('CREATE TABLE work(id INT PRIMARY KEY,value INT)')
                pg.ok('CREATE TABLE big(id INT PRIMARY KEY,value INT)')
                pg.ok('CREATE TABLE log(id INT PRIMARY KEY)')
                pg.ok('CREATE TABLE side(id INT PRIMARY KEY,value INT)')
                pg.ok('CREATE INDEX side_value ON side(value)')
                for table,count in (('work',256),('big',384),('side',64)):
                    for start in range(0,count,64): pg.ok(f'INSERT INTO {table} VALUES '+','.join(f'({i},{i})' for i in range(start,start+64)))
                pg.close();time.sleep(0.05)
                results[mode]=dict(
                    insert=scenario(server,['INSERT INTO log VALUES(1)'],args.seconds,False),
                    update=scenario(server,['UPDATE side SET value=value+1 WHERE id=1'],args.seconds,False),
                    three_unread=scenario(server,['INSERT INTO log VALUES(10)','UPDATE side SET value=value+1 WHERE id<32','DELETE FROM side WHERE id=63'],args.seconds,False),
                    same_table=scenario(server,['UPDATE big SET value=value WHERE id=1'],args.seconds,True),
                    ddl=scenario(server,['CREATE TABLE extra(id INT PRIMARY KEY)'],args.seconds,True),
                    three_writers=scenario(server,['INSERT INTO log VALUES(2)','DROP TABLE extra','UPDATE log SET id=3 WHERE id=1'],args.seconds),
                    overlapping=progress_under_overlapping_reads(server),
                    moved_sessions=sessions_survive_moves(server,args.seconds*3))
    slow=[(mode,name,result['longest_read_ms']) for mode,cases in results.items() for name,result in cases.items()
          if 'longest_read_ms' in result and max(*result['longest_read_ms'],result['cancel_ms'])>args.limit_ms]
    print(json.dumps(dict(suite='reader-stall',passed=not slow,workers=WORKERS,seconds=args.seconds,limit_ms=args.limit_ms,**results),indent=1))
    if slow: raise SystemExit(f'reads waited behind a writer: {slow}')


if __name__=='__main__': main()
