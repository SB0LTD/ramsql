"""Independent DB-API clients against all three live RAMSQL listeners."""
import argparse
from contextlib import contextmanager
from datetime import date
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.sig-cache' / 'client-deps'))

@contextmanager
def running_server(binary,workers=1):
    process = subprocess.Popen([str(binary), '--serve', '--memory', '--insecure-local', '--port', '0', '--mysql-port', '0', '--mssql-port', '0','--workers',str(workers)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = queue.Queue()
    def read_ready():
        for _ in range(3): lines.put(process.stdout.readline())
    threading.Thread(target=read_ready, daemon=True).start()
    try:
        ports = {}
        for _ in range(3):
            line = lines.get(timeout=15)
            assert line.startswith('RAMSQL '), (line, process.poll())
            _, protocol, endpoint = line.split()
            ports[protocol] = int(endpoint.rsplit(':', 1)[1])
        yield ports
        assert process.poll() is None, 'server crashed during client testing'
    finally:
        process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
        errors = process.stderr.read()
        # Structured events below ERROR (monitor.sig) are expected.
        unexpected = [line for line in errors.splitlines() if not re.match(r"^\S+ (?:INFO|DEBUG|WARNING) [a-z_]+(?: |$)", line)
                      and not re.match(r"^ramsql: (?:ready to accept connections|shutdown requested |shutdown complete)", line)]
        assert not unexpected, errors

@contextmanager
def durable_server(binary, wal, create):
    process = subprocess.Popen([str(binary), '--serve', '--insecure-local', '--data', str(wal), *(['--create-data'] if create else []),
                                '--port', '0', '--workers', '1'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
    try:
        line = lines.get(timeout=30)
        assert line.startswith('RAMSQL postgres '), (line, process.poll())
        yield int(line.rsplit(':', 1)[1])
        assert process.poll() is None, 'server crashed during client testing'
    finally:
        process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
        process.stdout.close(); process.stderr.close()

def out_of_line_values(binary, psycopg):
    """Values longer than -Dtext-bytes (ZPM value heap) through psycopg, in
    text and binary results, before and after a restart (WAL replay)."""
    document = {'k': 'x' * 1000000}
    text = 'y' * 100000
    with tempfile.TemporaryDirectory() as directory:
        wal = Path(directory) / 'values.wal'
        for create in (True, False):
            with durable_server(binary, wal, create) as port:
                with psycopg.connect(host='127.0.0.1', port=port, user='ramsql', dbname='ramsql', password='',
                                     sslmode='disable', autocommit=True, connect_timeout=5) as pg:
                    if create:
                        pg.execute('CREATE TABLE client_values (id INT PRIMARY KEY, j JSONB, t TEXT)')
                        pg.execute("""INSERT INTO client_values VALUES (1, ('{"k": "' || repeat('x', 1000000) || '"}')::jsonb, repeat('y', 100000))""")
                    query = 'SELECT j, t, length(t) FROM client_values WHERE id = %s'
                    assert pg.execute(query, (1,)).fetchone() == (document, text, 100000)
                    with pg.cursor(binary=True) as cur:
                        cur.execute(query, (1,))
                        assert cur.fetchone() == (document, text, 100000)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT/'sig-out'/'bin'/('ramsql.exe' if os.name=='nt' else 'ramsql'))
    parser.add_argument('--workers',type=int,default=1)
    args = parser.parse_args()
    import psycopg
    import pymysql
    import pytds
    with running_server(args.binary.resolve(),args.workers) as ports:
        pg = psycopg.connect(host='127.0.0.1',port=ports['postgres'],user='ramsql',dbname='ramsql',password='',sslmode='disable',autocommit=True,connect_timeout=5)
        # libpq separates Parse/Describe metadata from execution planning.
        for i,(source,oid,state) in enumerate([
            (b'SELECT sqrt(-1::numeric) WHERE FALSE',1700,b'2201F'),
            (b'SELECT sqrt(-1::numeric) FROM (SELECT 1) q WHERE FALSE',1700,b'2201F'),
            (b'SELECT 1/0 LIMIT 0',23,b'22012'),
        ]):
            name=f'planner_metadata_{i}'.encode()
            prepared=pg.pgconn.prepare(name,source)
            assert prepared.status==psycopg.pq.ExecStatus.COMMAND_OK,prepared.error_message
            described=pg.pgconn.describe_prepared(name)
            assert described.status==psycopg.pq.ExecStatus.COMMAND_OK and described.nfields==1,described.error_message
            assert described.ftype(0)==oid
            executed=pg.pgconn.exec_prepared(name,None)
            assert executed.status==psycopg.pq.ExecStatus.FATAL_ERROR and executed.error_field(67)==state,executed.error_message
            pg.execute('DEALLOCATE '+name.decode())
        with pg.cursor() as cur:
            cur.execute('CREATE TABLE clients (id BIGINT PRIMARY KEY, active BOOLEAN, label TEXT)')
            cur.execute('INSERT INTO clients VALUES (%s, %s, %s)',(1,True,'0123'),prepare=True)
            cur.execute('SELECT id, active, label FROM clients WHERE id = %s',(1,),prepare=True)
            assert cur.fetchone()==(1,True,'0123')
            for _ in range(4):
                cur.execute('SELECT label FROM clients WHERE id = %s',(1,),prepare=True)
                assert cur.fetchone()==('0123',)
        with pg.cursor(binary=True) as cur:
            cur.execute('SELECT id, active, label FROM clients WHERE id = %s',(1,))
            assert cur.fetchone()==(1,True,'0123')
        pg.autocommit=False
        with pg.cursor() as cur:
            cur.execute("UPDATE clients SET label = 'rolled back' WHERE id = 1")
        pg.rollback()
        with pg.cursor() as cur:
            cur.execute('SELECT label FROM clients WHERE id = 1')
            assert cur.fetchone()==('0123',)
        pg.commit(); pg.autocommit=True
        mysql = pymysql.connect(host='127.0.0.1',port=ports['mysql'],user='ramsql',password='',database='ramsql',autocommit=True,charset='utf8mb4',connect_timeout=5,read_timeout=5,write_timeout=5)
        with mysql.cursor() as cur:
            cur.execute('SELECT id, label FROM clients WHERE id = 1')
            assert cur.fetchone()==(1,'0123')
            cur.execute('INSERT INTO clients VALUES (%s, %s, %s)',(2,False,'MySQL'))
            assert cur.rowcount==1
            cur.execute('SELECT id FROM clients WHERE id = 999')
            assert cur.fetchall()==()
            try: cur.execute('SELECT unknown FROM clients')
            except pymysql.MySQLError: pass
            else: raise AssertionError('MySQL SQL error accepted')
            cur.execute('SELECT id FROM clients WHERE id = 2')
            assert cur.fetchone()==(2,)
            cur.execute('CREATE TABLE mysql_ids (id INT AUTO_INCREMENT PRIMARY KEY, v BIGINT UNSIGNED)')
            cur.execute('INSERT INTO mysql_ids(v) VALUES (18446744073709551615)')
            cur.execute('INSERT INTO mysql_ids(v) VALUES (9)')
            cur.execute('REPLACE INTO mysql_ids(id,v) VALUES (2,7)')
            assert cur.rowcount == 2
            cur.execute('SELECT id AS `key`, v FROM mysql_ids ORDER BY id LIMIT 0,2')
            assert cur.description[0][0] == 'key'
            assert cur.fetchall() == ((1, 18446744073709551615), (2, 7))
            cur.execute("SELECT IFNULL(NULL,2), DATE_ADD('2025-01-01', INTERVAL 1 DAY)")
            assert cur.fetchone() == (2, '2025-01-02')
        mysql.begin()
        with mysql.cursor() as cur: cur.execute("UPDATE clients SET label = 'rollback' WHERE id = 2")
        mysql.rollback()
        tds = pytds.connect(server='127.0.0.1',port=ports['mssql'],user='ramsql',password='',database='ramsql',autocommit=True,timeout=5,login_timeout=5,use_mars=False)
        with tds.cursor() as cur:
            cur.execute('SELECT id, active, label FROM clients ORDER BY id')
            assert cur.fetchall()==[(1,True,'0123'),(2,False,'MySQL')]
            cur.execute("INSERT INTO clients VALUES (3, TRUE, 'SQL Server')")
            cur.execute('SELECT id, label FROM clients WHERE id = 3')
            assert cur.fetchone()==(3,'SQL Server')
            cur.execute('SELECT label FROM clients WHERE id = %s',(3,))
            assert cur.fetchone()==('SQL Server',)
            cur.execute('INSERT INTO clients VALUES (%s, %s, %s)',(4,True,"RPC 'quoted' שלום"))
            cur.execute('SELECT id, active, label FROM clients WHERE id = %s',(4,))
            assert cur.fetchone()==(4,True,"RPC 'quoted' שלום")
            cur.execute('DELETE FROM clients WHERE id = 4')
        tds.autocommit=False
        with tds.cursor() as cur: cur.execute("UPDATE clients SET label = 'rollback' WHERE id = 3")
        tds.rollback()
        tds.autocommit=True
        with tds.cursor() as cur:
            cur.execute('SELECT label FROM clients WHERE id = 3')
            assert cur.fetchone()==('SQL Server',)
            cur.execute('SELECT TOP (2) id AS [key] FROM clients ORDER BY id')
            assert cur.description[0][0] == 'key'
            assert cur.fetchall() == [(1,), (2,)]
            cur.execute("UPDATE clients SET label='SQL Server' OUTPUT inserted.id WHERE id=3")
            assert cur.fetchall() == [(3,)]
            cur.execute('SELECT a.id, x.v FROM clients a CROSS APPLY (SELECT a.id+1 AS v) x ORDER BY a.id')
            assert cur.fetchall() == [(1, 2), (2, 3), (3, 4)]
            cur.execute("SELECT ISNULL(NULL,2), DATEADD(day,1,CAST('2025-01-01' AS date))")
            assert cur.fetchone() == (2, date(2025, 1, 2))
            cur.execute('DECLARE @x INT=1; SELECT @x')
            while cur.description is None and cur.nextset():
                pass
            assert cur.fetchall() == [(1,)]
        with pg.cursor() as cur:
            cur.execute('SELECT id FROM clients ORDER BY id')
            assert cur.fetchall()==[(1,),(2,),(3,)]
            cur.execute("INSERT INTO clients VALUES (-9223372036854775808, TRUE, 'שלום')")
            cur.execute('SELECT id, active, label FROM clients WHERE id = -9223372036854775808')
            assert cur.fetchone()==(-9223372036854775808,True,'שלום')
            cur.execute('CREATE TABLE widths (small INTEGER PRIMARY KEY, wide BIGINT)')
            cur.execute('INSERT INTO widths VALUES (%s, %s)', (-2147483648, -9223372036854775808), prepare=True)
            cur.execute('INSERT INTO widths VALUES (%s, %s)', (2147483647, 9223372036854775807), prepare=True)
            for value in (-2147483649, 2147483648):
                try:
                    cur.execute('INSERT INTO widths VALUES (%s, 0)', (value,))
                except psycopg.errors.NumericValueOutOfRange as error:
                    assert error.sqlstate == '22003'
                else:
                    raise AssertionError('INTEGER overflow accepted')
        expected = [(-2147483648, -9223372036854775808), (2147483647, 9223372036854775807)]
        with pg.cursor(binary=True) as cur:
            cur.execute('SELECT small, wide FROM widths ORDER BY small')
            assert [column.type_code for column in cur.description] == [23, 20]
            assert cur.fetchall() == expected
        with mysql.cursor() as cur:
            cur.execute('SELECT small, wide FROM widths ORDER BY small')
            assert [column[1] for column in cur.description] == [3, 8]
            assert list(cur.fetchall()) == expected
        with tds.cursor() as cur:
            cur.execute('SELECT small, wide FROM widths ORDER BY small')
            assert cur.fetchall() == expected
        for connection in (tds,mysql,pg): connection.close()
    out_of_line_values(args.binary.resolve(), psycopg)
    print('PASS independent clients: psycopg, PyMySQL, python-tds; shared store, prepared/binary PG, transactions, types and large values')

if __name__=='__main__': main()
