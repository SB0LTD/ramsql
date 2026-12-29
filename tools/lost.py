import sys,tempfile,time,collections
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0,'tools')
import psycopg
from test_workers import running_ramsql
binary=Path(sys.argv[1]).resolve(); end=time.time()+float(sys.argv[2]); tally=collections.Counter(); bad=0
while time.time()<end:
  with tempfile.TemporaryDirectory(prefix='ramsql-worker-restart-') as d:
    wal=Path(d)/'database.wal'; opt=('--workers','4','--max-clients','32'); finals={}
    with running_ramsql(binary,extra_arguments=opt,data_path=wal,create_data=True) as conn:
        for n in range(4):
            t='counter' if n==0 else 'counter%d'%n
            with psycopg.connect(**conn,prepare_threshold=None) as db:
                db.execute('CREATE TABLE %s(id INT PRIMARY KEY,value INT)'%t); db.execute('INSERT INTO %s VALUES(1,0)'%t)
            def inc(k):
                log=[]
                with psycopg.connect(**conn,prepare_threshold=None) as db:
                    for i in range(100):
                        a=time.monotonic(); c=db.execute('UPDATE %s SET value=value+1 WHERE id=1'%t,prepare=False); log.append((a,time.monotonic(),c.statusmessage))
                return k,log
            with ThreadPoolExecutor(8) as p: logs=list(p.map(inc,range(8)))
            def look():
                with psycopg.connect(**conn) as db: return db.execute('SELECT value,xmin::text,ctid::text FROM %s WHERE id=1'%t).fetchone(), db.execute('SELECT value FROM %s'%t).fetchall()
            with psycopg.connect(**conn) as db: first=db.execute('SELECT value FROM %s WHERE id=1'%t).fetchone()
            finals[t]=first; tally[(n==0,first==(800,))]+=1
            if first!=(800,):
                bad+=1; seen=[first,look()]
                for w in (.05,.5,2): time.sleep(w); seen.append(look())
                print('BAD',t,seen,flush=True)
                for k,log in logs: print('  client',k,dict(collections.Counter(s for *_,s in log)),'longest',round(max(b-a for a,b,_ in log),3),flush=True)
    with running_ramsql(binary,extra_arguments=opt,data_path=wal) as conn:
        with psycopg.connect(**conn) as db:
            after={t:db.execute('SELECT value FROM %s WHERE id=1'%t).fetchone() for t in finals}
        if any(v!=(800,) for v in after.values()): bad+=1; print('BAD after restart',finals,after,flush=True)
        tally['restart',after==finals]+=1
print(dict(tally)); sys.exit(1 if bad else 0)
