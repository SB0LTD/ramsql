"""Interleaved: how late a parked lock waiter resumes, per binary, with test_workers' control rounds."""
import sys,time,select
sys.path.insert(0,'tools')
from test_workers import Server,PG,query_packet
def block(binary,rounds=80):
    a,b=[],[]
    with Server(binary,max_clients=16,extra_arguments=('--workers','4')) as s:
        h,w=PG(s.raw()),PG(s.raw())
        try:
            h.startup();w.startup();h.ok('CREATE TABLE hot(id INT PRIMARY KEY,v INT)');h.ok('INSERT INTO hot VALUES(1,0)')
            U='UPDATE hot SET v=v+1 WHERE id=1'
            for _ in range(rounds):
                h.ok('BEGIN',status=b'T');h.ok(U,status=b'T');w.sock.sendall(query_packet(U));time.sleep(.03)
                assert not select.select([w.sock],[],[],0)[0]
                t=time.perf_counter();h.sock.sendall(query_packet('COMMIT'));w.ready();a.append((time.perf_counter()-t)*1000);h.ready()
                h.ok('BEGIN',status=b'T');h.ok(U,status=b'T');time.sleep(.03)
                t=time.perf_counter();h.ok('COMMIT');w.ok(U);b.append((time.perf_counter()-t)*1000)
        finally: h.close();w.close()
    return a,b
R={}
for i in range(int(sys.argv[1])):
    names=sys.argv[2:]; names=names[i%len(names):]+names[:i%len(names)]
    for n in names:
        a,b=block(n); r=R.setdefault(n,[[],[],0]); r[0]+=a; r[1]+=b; late=sum(x>5 for x in a); lc=sum(x>5 for x in b)
        r[2]+= late>1 and lc==0
        if late or lc: print(i,n,'late',[round(x,1) for x in a if x>5],'control',[round(x,1) for x in b if x>5],flush=True)
for n,(a,b,f) in sorted(R.items()):
    q=lambda v,p:round(sorted(v)[int(len(v)*p)],3)
    print('RESULT',n,'rounds',len(a),'late',sum(x>5 for x in a),'control late',sum(x>5 for x in b),'test would fail',f,'| wait p50/p99/max',q(a,.5),q(a,.99),round(max(a),2),'| control',q(b,.5),q(b,.99),round(max(b),2))
