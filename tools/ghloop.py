import sys,subprocess,threading,os,time,collections
from pathlib import Path
sys.path.insert(0,'tools')
import test_mysql_clients as T
P=subprocess.Popen; B=str(Path(sys.argv[1]).resolve())
logs=[]
class S: pass
s=S()
for k in dir(subprocess):
    if not k.startswith('__'): setattr(s,k,getattr(subprocess,k))
s.Popen=lambda a,**k:P(list(a)+["--log-level","debug","--stats-interval","1"],**{**k,"stderr":open("server.log","w")}) if a[0]==B else P(a,**k)
class Err: 
    def __iter__(self): return iter(())
def popen(a,**k):
    if a[0]!=B: return P(a,**k)
    k["stderr"]=open("server.log","w"); p=P(list(a)+["--log-level","debug","--stats-interval","1"],**k); p.stderr=Err(); return p
s.Popen=popen; T.subprocess=s
url=os.environ.get("RAMSQL_MYSQL_REFERENCE"); tally=collections.Counter()
def once(i,real):
    with T.server(Path(B)) as m:
        T.prepare(m); names=["protocol","pymysql"]
        for n in names:
            e=T.run_client(n,[m]+([real] if real else [])); bad=[x for x in e.get("problems",[]) if x.startswith("on ramsql")]
            tally[(n,bool(real),bool(bad))]+=1
            if bad:
                print("FAIL",i,n,bad[:2],flush=True); print(open("server.log").read()[-6000:],flush=True)
                try:
                    with T.pymysql_connect(m) as c, c.cursor() as k:
                        k.execute("SELECT 1"); print("after: works",k.fetchall())
                        for q in ("SELECT a.id, b.words FROM client_rows a JOIN client_rows b ON b.id <= 40",):
                            try: k.execute(q); print("again",len(k.fetchall()))
                            except Exception as x: print("again",x); k.execute("SHOW WARNINGS"); print(k.fetchall())
                except Exception as x: print("after:",x)
for i in range(int(sys.argv[2])): once(i,None)
if url:
    with T.reference(url) as real:
        T.prepare(real)
        for i in range(int(sys.argv[3])):
            once(100+i,real)
            import pymysql
            with T.pymysql_connect(real) as c,c.cursor() as k:
                k.execute("SHOW TABLES")
                for (t,) in k.fetchall():
                    if t!="client_rows": k.execute("SET foreign_key_checks=0"); k.execute(f"DROP TABLE `{t}`")
print(dict(tally))
