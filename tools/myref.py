import os,sys,json; from urllib.parse import urlparse
import pymysql
u=urlparse(os.environ['RAMSQL_MYSQL_REFERENCE']); out={}
for multi in (0,1):
    db=pymysql.connect(host=u.hostname,port=u.port,user=u.username,password=u.password,client_flag=65536 if multi else 0,autocommit=True)
    for q in ("","/* nothing */","-- here","# x","/* a */ -- b","  ","\n",";",";;","/* a */;","SELECT 1;","SELECT 1; /* x */","SELECT 1; -- x","SELECT 1;  ","SELECT 1;;","/*! */","/*!99999 x */","SELECT 1; ; SELECT 2"):
        c=db.cursor(); r=[]
        try:
            n=c.execute(q); r.append(['ok',n,c.fetchall() if c.description else None])
            while c.nextset(): r.append(['ok',c.rowcount,c.fetchall() if c.description else None])
        except pymysql.err.MySQLError as e: r.append(['err',*e.args])
        out[f'{multi} {q!r}']=r
c=db.cursor(); c.execute("SHOW VARIABLES LIKE 'licen%'"); out['lic']=c.fetchall()
import pymysql.constants
for k,v in out.items(): print(k,json.dumps(v))
