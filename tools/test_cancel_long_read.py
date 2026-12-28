"""A CancelRequest ends a long statement that has no statement_timeout, on every execution path.

The cancel arrives on a connection of its own, so the server must go on accepting connections while the statement runs.
The periodic statistics tick used to wait, on the thread that accepts connections, for every running read to end: from
the first tick after the read began (every 10 s, or every --stats-interval) no cancel was read any more. A cancel that
arrived while its statement still waited for its turn was dropped as well. Several reactors only: with one, the running
statement itself accepts connections.
"""
import argparse
import json
from pathlib import Path
import struct
import sys
import time
from test_server import PG, Server, errors, packet, query_packet

ROOT=Path(__file__).resolve().parents[1]
# A three-way nested-loop join (384^3 combinations) with a predicate over every table; each step doubles the terms of
# the predicate. How long one runs depends on the machine, so slow_enough() measures which step to use.
STEPS=(12,24,48,96,192,384,768)
# The statement must run at least this many times longer than the moment its cancel is due.
MARGIN=3
START=0.3
CANCELED='canceling statement due to user request'


def simple(client,source):
    client.sock.sendall(query_packet(source))


def extended(client,source):
    client.sock.sendall(packet(b'P',b'\0'+source.encode()+b'\0'+struct.pack('!H',0))+packet(b'B',b'\0\0'+struct.pack('!HHH',0,0,0))
                        +packet(b'H'))
    # Read these replies now: later, a readable socket means that the statement ended.
    for wanted in (b'1',b'2'):
        tag,body=client.message()
        assert tag==wanted,(tag,body)
    client.sock.sendall(packet(b'E',b'\0'+struct.pack('!I',0))+packet(b'S'))


def login(server):
    client=PG(server.raw())
    client.sock.settimeout(60)
    key=next(struct.unpack('!II',body) for tag,body in client.startup() if tag==b'K')
    return client,key


def cancel(server,key):
    with server.raw() as sock: sock.sendall(struct.pack('!IIII',16,80877102,*key))


def canceled(client,label):
    found=errors(client.ready())
    assert len(found)==1 and found[0]['C']=='57014' and found[0]['M']==CANCELED,(label,found)


def running(client):
    import select
    return not select.select([client.sock],[],[],0)[0]


def join(step):
    return 'SELECT a.id FROM big a, big b, big c WHERE '+' + '.join(['a.value + b.value + c.value']*STEPS[step])+' < 0'


def slow_enough(server,seconds,step=0):
    """The first step from `step` on that runs longer than `seconds` here: its timer, not its own end, stopped it."""
    client,_=login(server)
    client.sock.settimeout(seconds+60)
    measured=[]
    try:
        client.ok(f"SET statement_timeout='{round(seconds*1000)}ms'")
        while step<len(STEPS):
            began=time.monotonic()
            found=errors(client.query(join(step)))
            measured.append((STEPS[step],round(time.monotonic()-began,2)))
            if found:
                assert found[0]['C']=='57014' and found[0]['M']=='canceling statement due to statement timeout',(STEPS[step],found)
                return step
            step+=1
        raise AssertionError((f'no statement of this test runs for {seconds} s on this machine',measured))
    finally: client.close()


def cancel_running(server,slow,label,wait,limit,before=(),send=simple,writer=False,accepts=False):
    client,key=login(server)
    other,_=login(server)
    try:
        for statement in before: client.ok(statement,status=b'T')
        send(client,slow)
        time.sleep(START)
        if writer: other.sock.sendall(query_packet("INSERT INTO marks VALUES (100)"))
        time.sleep(wait)
        if not running(client): raise AssertionError((label,'the statement ended by itself',errors(client.ready())))
        result={}
        if accepts:
            # Connections are still accepted and served beside the read.
            began=time.monotonic()
            fresh,_=login(server)
            fresh.ok('SELECT COUNT(*) FROM marks')
            result['login_ms']=round((time.monotonic()-began)*1000,1)
            fresh.close()
            assert result['login_ms']<limit*1000,(label,result)
        began=time.monotonic()
        cancel(server,key)
        canceled(client,label)
        result['cancel_ms']=round((time.monotonic()-began)*1000,1)
        assert result['cancel_ms']<limit*1000,(label,result)
        if before: client.ok('ROLLBACK')
        if writer:
            assert not errors(other.ready()),label
            other.ok('DELETE FROM marks WHERE id = 100')
        # The canceled session goes on, and the cancel was for that statement only.
        client.ok('SELECT COUNT(*) FROM work',[['256']])
        return result
    finally:
        client.close();other.close()


def cancel_waiting(server,slow,limit):
    """The second statement waits for the first one's turn to end. A cancel sent to it meanwhile is not lost."""
    first,first_key=login(server)
    second,second_key=login(server)
    try:
        for number,client in enumerate((first,second)):
            client.ok('BEGIN',status=b'T')
            client.ok(f'INSERT INTO marks VALUES ({200+number})',status=b'T')
        first.sock.sendall(query_packet(slow));time.sleep(START)
        second.sock.sendall(query_packet(slow));time.sleep(START)
        cancel(server,second_key);time.sleep(0.2)
        assert running(first),'the first statement was ended by the cancel of the second'
        began=time.monotonic()
        cancel(server,first_key)
        canceled(first,'first')
        canceled(second,'canceled while it waited')
        took=round((time.monotonic()-began)*1000,1)
        assert took<limit*1000,('canceled while it waited',took)
        first.ok('ROLLBACK');second.ok('ROLLBACK')
        # A cancel that arrives between two statements is for neither.
        cancel(server,second_key);time.sleep(0.1)
        second.ok('SELECT COUNT(*) FROM work',[['256']])
        return dict(both_ended_ms=took)
    finally:
        first.close();second.close()


def seed(server):
    client,_=login(server)
    client.ok('CREATE TABLE work(id INT PRIMARY KEY,value INT)')
    client.ok('CREATE TABLE marks(id INT PRIMARY KEY)')
    client.ok('CREATE TABLE big(id INT PRIMARY KEY,value INT)')
    for table,rows in (('work',256),('big',384)):
        for start in range(0,rows,64):
            client.ok(f'INSERT INTO {table} VALUES '+','.join(f'({i},{i})' for i in range(start,start+64)))
    client.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary',type=Path,default=ROOT/'sig-out/bin'/('ramsql.exe' if sys.platform=='win32' else 'ramsql'))
    parser.add_argument('--limit',type=float,default=2,help='seconds a cancel or a new login may take')
    args=parser.parse_args()
    results={}
    # A statistics tick every second: at least two fall into each wait.
    with Server(args.binary.resolve(),workers=4,extra_arguments=('--stats-interval','1')) as server:
        seed(server)
        # Longest delay before a cancel is due: the start, the wait and a login that may take up to the limit.
        step=slow_enough(server,MARGIN*(START+2.5+args.limit))
        slow=join(step)
        results['terms']=STEPS[step]
        results['read']=cancel_running(server,slow,'read',2.5,args.limit,accepts=True)
        results['extended_read']=cancel_running(server,slow,'extended read',2.5,args.limit,send=extended,accepts=True)
        results['read_with_waiting_writer']=cancel_running(server,slow,'read with a waiting writer',2.5,args.limit,writer=True)
        results['block_that_has_read']=cancel_running(server,slow,'block that has read',2.5,args.limit,('BEGIN','SELECT COUNT(*) FROM work'))
        results['block_that_has_written']=cancel_running(server,slow,'block that has written',2.5,args.limit,('BEGIN','INSERT INTO marks VALUES (1)'))
        results['while_waiting']=cancel_waiting(server,slow,args.limit)
        # The ticks themselves were not lost, only put off.
        time.sleep(1.5)
        assert any(' stats ' in line for line in server.errors),list(server.errors)[-5:]
    # As installed: the memory-refusal check comes every 10 s.
    with Server(args.binary.resolve(),workers=4) as server:
        seed(server)
        step=slow_enough(server,MARGIN*(START+11+args.limit),step)
        results['terms_past_10_s']=STEPS[step]
        results['read_past_10_s']=cancel_running(server,join(step),'read past 10 s',11,args.limit,accepts=True)
    print(json.dumps(dict(suite='cancel-long-read',passed=True,**results)))


if __name__=='__main__': main()
