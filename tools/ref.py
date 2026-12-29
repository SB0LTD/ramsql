import sys,os,subprocess,json,time,tempfile
from pathlib import Path
sys.path.insert(0,'tools'); import test_tds_clients as T
r=T.reference_target(); import pyodbc
os.makedirs('client-evidence',exist_ok=True)
c=pyodbc.connect(f"Driver={{ODBC Driver 18 for SQL Server}};Server={r.host},{r.port};UID={r.user};PWD={{{r.password}}};TrustServerCertificate=yes",autocommit=True); k=c.cursor()
out={}
for name in ('sp_datatype_info_100','sp_datatype_info','sp_datatype_info_90'):
    for v in (2,3):
        k.execute(f"EXEC sys.{name} @data_type=0,@ODBCVer={v}"); out[f'{name} {v}']=[[str(x) if x is not None else None for x in row] for row in k.fetchall()]; out[name+' desc']=[(d[0],str(d[1]),d[3],d[4],d[5],d[6]) for d in k.description] if k.description else None
k.execute("EXEC sp_describe_first_result_set N'EXEC sys.sp_datatype_info_100 @data_type=0,@ODBCVer=3'"); out['describe']=[(x[2],x[3],x[5]) for x in k.fetchall()]
def q(s): k.execute(s); return [list(map(str,x)) for x in k.fetchall()]
k.execute("CREATE TABLE sa_t (Id INT NOT NULL IDENTITY(10,5) PRIMARY KEY, BlogId INT NOT NULL, Title NVARCHAR(MAX))"); k.execute("INSERT INTO sa_t(BlogId,Title) VALUES (1,N'first'),(1,N'second'),(2,N'x')")
A="SELECT STRING_AGG(Title, ',') WITHIN GROUP (ORDER BY Id DESC) FROM sa_t"
out['sa']={}
for w in ('',' WHERE BlogId=1',' WHERE BlogId=1 GROUP BY BlogId',' WHERE BlogId=1 OPTION (RECOMPILE)'): out['sa'][w]=q(A+w)
k.execute("CREATE INDEX sa_i ON sa_t(BlogId)")
for w in ('',' WHERE BlogId=1',' WHERE BlogId=1 GROUP BY BlogId'): out['sa']['ix'+w]=q(A+w)
out['sa rows']=q('SELECT * FROM sa_t'); out['ver']=q('SELECT @@VERSION')
json.dump(out,open('client-evidence/ref.json','w'),indent=0)
print(json.dumps(out['sa']))
for i,n in enumerate(['pyodbc','mssql-jdbc','tedious','Microsoft.Data.SqlClient','go-mssqldb','pymssql']):
    p=26100+i; px=subprocess.Popen([sys.executable,'-u',os.environ['PRX'],str(r.port),str(p),'150'],stdout=open('client-evidence/px.'+n,'w')); time.sleep(1)
    with tempfile.TemporaryDirectory() as d:
        t=T.Target('127.0.0.1',p,r.user,r.password,r.database,False)
        try: o=T.run_driver(n,t,Path(d),True); print(n,o['status'],o.get('reason','')[:300],[x for x,y in o.get('steps',{}).items() if y!='passed'],flush=True)
        except BaseException as e: print(n,repr(e)[:300],flush=True)
    px.kill()
