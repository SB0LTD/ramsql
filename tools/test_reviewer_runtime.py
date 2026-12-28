"""Independent client regressions for the beta reviewer’s concrete failures."""
import argparse
from contextlib import ExitStack
from decimal import Decimal
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
from test_postgres_compat import running_ramsql
from test_server import PG, startup_packet, expect_error

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'.sig-cache/client-deps'))


def seed(db):
    db.execute('CREATE TABLE sales(id INT PRIMARY KEY,product INT,shop INT,amount INT)',prepare=False)
    db.execute('CREATE TABLE products(id INT PRIMARY KEY,price INT)',prepare=False)
    db.execute('CREATE TABLE shops(id INT PRIMARY KEY)',prepare=False)
    for start in range(0,5000,500):
        db.execute('INSERT INTO sales VALUES '+','.join(f'({i},{i%16},{i%40},{i*7%1000})' for i in range(start,start+500)),prepare=False)
    db.execute('INSERT INTO products VALUES '+','.join(f'({i},{10+i})' for i in range(16)),prepare=False)
    db.execute('INSERT INTO shops VALUES '+','.join(f'({i})' for i in range(40)),prepare=False)


# What the executable maps from its file: measured 15.1 MB for the default
# ReleaseSafe x86_64 Linux build and 15.6 MB for the hosted ReleaseFast one
# once large types are initialised in place (ZPM mem_init). The limit leaves
# about 1.5x for other targets (aarch64 and Mach-O code is larger) and
# growth, and still fails if the database's default image (20 MB) is
# embedded again.
# Code and constants alone are about 30 MiB (0.5.1); a capacity table that
# slipped into the image would add far more than the rest of this.
LOADABLE_LIMIT = 40 * 1024 * 1024


def loadable_bytes(binary):
    """Bytes of the executable the loader maps from the file: the file sizes of
    ELF PT_LOAD segments, Mach-O segments other than __PAGEZERO, __LINKEDIT
    (symbol tables) and __DWARF, or non-discardable PE sections. Debug
    information and symbol tables are not counted: they neither ship in
    stripped release archives nor cost memory at run time."""
    data = binary.read_bytes()
    if data[:4] == b'\x7fELF':
        endian = '<' if data[5] == 1 else '>'
        if data[4] == 2:
            phoff, = struct.unpack_from(endian + 'Q', data, 0x20)
            size, count = struct.unpack_from(endian + 'HH', data, 0x36)
            entries = (struct.unpack_from(endian + 'I', data, phoff + i * size)[0:1] +
                       struct.unpack_from(endian + 'Q', data, phoff + i * size + 0x20) for i in range(count))
        else:
            phoff, = struct.unpack_from(endian + 'I', data, 0x1c)
            size, count = struct.unpack_from(endian + 'HH', data, 0x2a)
            entries = (struct.unpack_from(endian + 'I', data, phoff + i * size)[0:1] +
                       struct.unpack_from(endian + 'I', data, phoff + i * size + 0x10) for i in range(count))
        return sum(filesz for kind, filesz in entries if kind == 1)
    if data[:4] == b'\xcf\xfa\xed\xfe':
        commands, = struct.unpack_from('<I', data, 16)
        at, total = 32, 0
        for _ in range(commands):
            command, command_size = struct.unpack_from('<II', data, at)
            if command == 0x19:  # LC_SEGMENT_64
                name = data[at + 8:at + 24].rstrip(b'\0')
                if name not in (b'__PAGEZERO', b'__LINKEDIT', b'__DWARF'):
                    total += struct.unpack_from('<Q', data, at + 48)[0]
            at += command_size
        return total
    if data[:2] == b'MZ':
        pe, = struct.unpack_from('<I', data, 0x3c)
        assert data[pe:pe + 4] == b'PE\0\0', 'not a PE image'
        sections, = struct.unpack_from('<H', data, pe + 6)
        optional, = struct.unpack_from('<H', data, pe + 20)
        table = pe + 24 + optional
        total = 0
        for index in range(sections):
            raw_size, = struct.unpack_from('<I', data, table + index * 40 + 16)
            flags, = struct.unpack_from('<I', data, table + index * 40 + 36)
            if not flags & 0x02000000:  # IMAGE_SCN_MEM_DISCARDABLE
                total += raw_size
        return total
    raise AssertionError(f'unknown executable format: {binary}')


def prove_hosted_profile(binary, caps, psycopg):
    assert caps["tables"] >= 32 and caps["columns"] >= 9 and caps["text_bytes"] >= 200, caps
    payload = "x" * 198 + "é"
    columns = ", ".join(f"c{i} integer" for i in range(9))
    values = tuple(range(9))
    with tempfile.TemporaryDirectory(prefix="ramsql-reviewer-profile-") as directory:
        wal = Path(directory) / "profile.wal"
        options = ("--rows", "16", "--work-rows", "64", "--result-rows", "32")
        with running_ramsql(binary, extra_arguments=options, data_path=wal, create_data=True) as settings:
            with psycopg.connect(**settings) as db:
                for i in range(6):
                    db.execute(f"CREATE TABLE initial_{i}(id integer PRIMARY KEY)")
                db.execute("CREATE TABLE cap_text(id integer PRIMARY KEY, payload text)")
                db.execute(f"INSERT INTO cap_text VALUES (1, '{payload}')")
                db.execute(f"CREATE TABLE cap_wide({columns})")
                db.execute("INSERT INTO cap_wide VALUES (0, 1, 2, 3, 4, 5, 6, 7, 8)")
                for i in range(20):
                    db.execute(f"CREATE TABLE additional_{i}(id integer PRIMARY KEY)")
                    db.execute(f"INSERT INTO additional_{i} VALUES ({i})")
        with running_ramsql(binary, extra_arguments=options, data_path=wal) as settings:
            with psycopg.connect(**settings) as db:
                assert db.execute("SELECT payload FROM cap_text WHERE id = 1").fetchone() == (payload,)
                assert db.execute("SELECT * FROM cap_wide").fetchone() == values
                for i in range(20):
                    assert db.execute(f"SELECT id FROM additional_{i}").fetchall() == [(i,)]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary',type=Path,default=ROOT/'sig-out/bin'/('ramsql.exe' if os.name=='nt' else 'ramsql'))
    parser.add_argument('--require-hosted-profile', action='store_true')
    args=parser.parse_args()
    import psycopg
    binary=args.binary.resolve(strict=True)
    caps=json.loads(subprocess.check_output([str(binary),'--capabilities','--rows','6000',
        '--work-rows','1000000','--result-rows','4096','--max-clients','32']))
    assert caps['work_rows']==1000000 and caps['result_rows']==4096 and caps['clients']==32
    assert caps['query_workspace_bytes']>caps['result_bytes_per_client']
    loadable=loadable_bytes(binary)
    assert loadable<LOADABLE_LIMIT,f'runtime budgets must not produce giant executable data: {loadable} loadable bytes'
    slots = caps["tables"]
    large=['--capabilities','--rows','5000000','--versions','5065536','--work-rows','8192','--result-rows','4096']
    uniform=json.loads(subprocess.check_output([str(binary),*large]))
    bank_rows = [5000000, 100000, 64] + [1] * (slots - 3)
    bank_versions = [5065536, 200000, 128] + [2] * (slots - 3)
    asymmetric=json.loads(subprocess.check_output([str(binary),*large,'--table-rows',','.join(map(str, bank_rows)),
                                               '--table-versions',','.join(map(str, bank_versions))]))
    assert asymmetric['table_rows'] == bank_rows and asymmetric['table_versions'] == bank_versions
    if caps.get('table_banks'):
        # Listed tables are planned at their own sizes, not each at --rows:
        # one 5,000,000-row table instead of eight. The rest of the storage
        # (statement references, schema memory, write sets, a 1.6 GB replay
        # overlay for the largest table, cursors) follows the largest table
        # and is the same in both plans, so the ratio is taken on table
        # memory and the whole region must differ by exactly that.
        tables={name:plan['table_memory_bytes'] for name,plan in (('uniform',uniform),('asymmetric',asymmetric))}
        assert tables['asymmetric']<tables['uniform']/4,tables
        saved=uniform['backing_bytes']-asymmetric['backing_bytes']
        assert abs(saved-(tables['uniform']-tables['asymmetric']))<=128,(saved,tables)
        assert asymmetric['backing_bytes']<4*1024**3<uniform['backing_bytes'],(asymmetric['backing_bytes'],uniform['backing_bytes'])
    else:
        assert asymmetric['backing_bytes']<20*1024**3 and asymmetric['backing_bytes']<uniform['backing_bytes']/4
    with running_ramsql(binary,extra_arguments=('--rows','6000','--work-rows','128','--result-rows','4096')) as conn:
        with psycopg.connect(**conn,prepare_threshold=None) as db:
            seed(db)
            for duplicate in (0,1,2047,4095,4999):
                try:
                    db.execute(f'INSERT INTO sales VALUES({duplicate},0,0,0)',prepare=False)
                    raise AssertionError('runtime index admitted a duplicate key')
                except psycopg.Error as error:
                    assert error.sqlstate=='23505',error
            query='SELECT COUNT(*),SUM(s.amount) FROM sales s JOIN products p ON p.id=s.product JOIN shops t ON t.id=s.shop WHERE s.shop=3'
            selected=[i*7%1000 for i in range(5000) if i%40==3]
            assert db.execute(query,prepare=False).fetchone()==(125,sum(selected))
            assert db.execute(query.replace('s.shop=3','s.shop=%s'),(3,),prepare=True).fetchone()==(125,sum(selected))
    with running_ramsql(binary,extra_arguments=('--rows','6000','--work-rows','8192','--result-rows','4096','--max-clients','32')) as conn:
        with psycopg.connect(**conn,prepare_threshold=None) as db:
            seed(db)
            values=[i*7%1000 for i in range(5000)]
            expected=[(g,sum(i%40==g for i in range(5000)),sum(values[i] for i in range(5000) if i%40==g)) for g in range(40)]
            assert db.execute('SELECT shop,COUNT(*),SUM(amount) FROM sales GROUP BY shop ORDER BY shop',prepare=False).fetchall()==expected
            for sql,wanted in [
                ('SELECT COUNT(*) FROM sales',(5000,)),
                ('SELECT SUM(amount) FROM sales',(sum(values),)),
                ('SELECT AVG(amount) FROM sales',(Decimal(sum(values))/5000,)),
                ('SELECT MIN(amount),MAX(amount) FROM sales',(min(values),max(values))),
                ('SELECT COUNT(*) FROM sales WHERE amount>500',(sum(v>500 for v in values),)),
                ('SELECT COUNT(DISTINCT shop) FROM sales',(40,)),
            ]:
                assert db.execute(sql,prepare=False).fetchone()==wanted,sql
            assert db.execute('SELECT id FROM sales ORDER BY id LIMIT 2000',prepare=False).fetchall()==[(i,) for i in range(2000)]
            ordered=sorted(range(5000),key=lambda i:(values[i],i))[:500]
            assert db.execute('SELECT id,amount FROM sales ORDER BY amount,id LIMIT 500',prepare=False).fetchall()==[(i,values[i]) for i in ordered]
            assert db.execute('SELECT 1'+' '*20000,prepare=True).fetchone()==(1,)
            try:
                db.execute('SELECT 1'+' '*80000,prepare=False)
                raise AssertionError('oversize frame accepted')
            except psycopg.Error as error:
                assert error.sqlstate=='54000',error
            assert db.execute('SELECT 7',prepare=False).fetchone()==(7,)
    # Keep the 32-slot protocol assertion independent of the large result
    # window used above. The memory admission test covers resource pressure.
    with running_ramsql(binary, extra_arguments=("--max-clients", "32", "--result-rows", "128")) as conn, ExitStack() as stack:
        clients=[stack.enter_context(psycopg.connect(**conn)) for _ in range(32)]
        for db in clients:
            db.execute('BEGIN')
            assert db.execute('SELECT 1').fetchone()==(1,)
        for negotiate in (None,80877103,80877104):
            raw=PG(socket.create_connection((conn['host'],conn['port']),timeout=5))
            try:
                if negotiate:
                    raw.sock.sendall(struct.pack('!II',8,negotiate))
                    assert raw.exact(1)==b'N'
                raw.sock.sendall(startup_packet())
                tag,body=raw.message()
                assert tag==b'E'
                expect_error([(tag,body)],'53300')
            finally:
                raw.close(False)
    bank_args=('--table-rows',','.join(map(str, [6000, 16, 64] + [1] * (slots - 3))),
               '--work-rows','128','--result-rows','4096')
    with tempfile.TemporaryDirectory(prefix='ramsql-reviewer-bank-') as directory:
        wal=Path(directory)/'bank.wal'
        with running_ramsql(binary,extra_arguments=bank_args,data_path=wal,create_data=True) as conn:
            with psycopg.connect(**conn,prepare_threshold=None) as db:
                seed(db)
                if caps.get('table_banks'):
                    # Table banks: the list plans table memory; a table grows
                    # past its first block up to the largest entry.
                    db.execute('INSERT INTO products VALUES(16,99)',prepare=False)
                else:
                    try:
                        db.execute('INSERT INTO products VALUES(16,99)',prepare=False)
                        raise AssertionError('table bank capacity ignored')
                    except psycopg.Error as error:
                        assert error.sqlstate in ('54000','53200'),error
                products=17 if caps.get('table_banks') else 16
                assert db.execute('SELECT COUNT(*) FROM products').fetchone()==(products,)
        with running_ramsql(binary,extra_arguments=bank_args,data_path=wal) as conn:
            with psycopg.connect(**conn) as db:
                assert db.execute('SELECT COUNT(*) FROM sales').fetchone()==(5000,)
                assert db.execute('SELECT COUNT(*) FROM products').fetchone()==(products,)
    if args.require_hosted_profile:
        prove_hosted_profile(binary, caps, psycopg)
    print(json.dumps(dict(suite='reviewer-runtime',passed=True,seed_rows=5000,
        runtime_result_rows=2000,small_workspace_join=True,bulk_rows_per_insert=500,
        large_prepared_sql=True,oversize_sql_recoverable=True,connections=32,
        asymmetric_bank_restart=True,runtime_unique_keys=True,hosted_profile_verified=args.require_hosted_profile)))


if __name__=='__main__':main()
