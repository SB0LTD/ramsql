"""PostgreSQL-scale schemas on the default build: thousands of tables and
1600-column tables, with memory that follows the schema and data.

With table banks (-Dtable-banks, the default) every database binds a table
storage region (--table-memory) and a schema region (--schema-memory) at
startup; a table takes its storage and definition from them when created,
grows by moving to larger blocks, and returns them when dropped. This test
runs the default server and checks:

- --capabilities: 4096 table slots and 1600 columns, the regions and the
  storage a new table takes;
- 2,100 tables with rows and some indexes, created in transactions of 50
  (one WAL record defines 50 tables), on a durable server, using a bounded
  part of both regions (--storage-stats);
- a 1,600-column table: CREATE, INSERT, SELECT *, UPDATE, ALTER TABLE DROP
  and ADD COLUMN, and the 1,601st column refused;
- DROP / CREATE cycles that grow a table past its first block return table
  and schema memory to the same use each round;
- a stopped and a killed restart keep the same contents, and so does a
  checkpoint generation built from a WAL of 600 tables and a 1,600-column
  table, reopened from its base image;
- a database cluster gives every database its own regions;
- running out of table memory fails the statement with 53200 and a table
  past --rows with 54000, and the server keeps working;
- the shared cursor pool is a cell budget (--cursor-rows rows of 48
  cells): a narrow cursor and a PL/pgSQL FOR loop over 20,000 rows run at
  the default options, and a 1,600-column cursor holds what fits.

    python tools/test_wide_schema.py --binary sig-out/bin/ramsql.exe
"""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.sig-cache/client-deps'))

IDENTITY = '00112233445566778899aabbccddeeff'
SMALL_TABLES = 2100
BATCH = 50
WIDE_INT = 1500
WIDE_TEXT = 99  # 1 + 1500 + 99 = 1600 columns


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def capabilities(binary, *options):
    return json.loads(subprocess.run([str(binary), '--capabilities', *options], check=True, capture_output=True, text=True, timeout=60).stdout)


class Server:
    """A server whose --storage-stats lines this test reads."""

    def __init__(self, binary, options):
        self.command = [str(binary), '--serve', '--port', '0', '--insecure-local', '--storage-stats', *options]
        self.process = None
        self.lines = []
        self.changed = threading.Condition()

    def __enter__(self):
        self.process = subprocess.Popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)

        def collect():
            for line in self.process.stderr:
                with self.changed:
                    self.lines.append(line.rstrip('\n'))
                    self.changed.notify_all()

        threading.Thread(target=collect, daemon=True).start()
        ready = queue.Queue()
        threading.Thread(target=lambda: ready.put(self.process.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=120)
        except queue.Empty:
            line = ''
        match = re.fullmatch(r'RAMSQL postgres 127\.0\.0\.1:(\d+)\s*', line)
        if match is None:
            self.kill()
            raise RuntimeError(f'startup failed: {line!r} ' + ' | '.join(self.lines[-20:]))
        self.port = int(match[1])
        threading.Thread(target=lambda: [None for _ in self.process.stdout], daemon=True).start()
        return self

    def __exit__(self, *_):
        self.stop()

    def connect(self, dbname='ramsql', **extra):
        import psycopg
        return psycopg.connect(host='127.0.0.1', port=self.port, user='postgres', dbname=dbname, sslmode='disable',
                               connect_timeout=10, autocommit=True, **extra)

    def stats(self, since):
        """The first storage line after line `since` (printed once every client left)."""
        deadline = time.monotonic() + 30
        with self.changed:
            while True:
                for index in range(since, len(self.lines)):
                    if self.lines[index].startswith('{"storage_stats"'):
                        return index + 1, json.loads(self.lines[index])['storage_stats']
                remaining = deadline - time.monotonic()
                check(remaining > 0, 'no --storage-stats line: ' + ' | '.join(self.lines[-10:]))
                self.changed.wait(remaining)

    def mark(self):
        with self.changed:
            return len(self.lines)

    def rss(self):
        try:
            for line in Path(f'/proc/{self.process.pid}/status').read_text().splitlines():
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) * 1024
        except OSError:
            pass
        return None

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(30)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(30)

    def kill(self):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait(30)


def run_stats(server, work):
    """Runs work(db) on a connection, closes it and returns the storage stats after."""
    since = server.mark()
    with server.connect() as db:
        work(db)
    return server.stats(since)[1]


def sqlstate(db, statement):
    import psycopg
    try:
        db.execute(statement)
    except psycopg.Error as error:
        return error.sqlstate
    return None


def create_small_tables(db, count, prefix='s'):
    for start in range(0, count, BATCH):
        with db.transaction():
            for index in range(start, min(count, start + BATCH)):
                db.execute(f'CREATE TABLE {prefix}{index} (id INT PRIMARY KEY, v INT NOT NULL, name TEXT)')
                db.execute(f"INSERT INTO {prefix}{index} VALUES ({index}, {index * 2}, 'n{index}'), ({index + 100000}, 1, NULL)")
                if index % 7 == 0:
                    db.execute(f'CREATE INDEX {prefix}{index}_v ON {prefix}{index} (v)')


def fingerprint(db):
    """Contents that every restart must keep."""
    tables = db.execute("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace").fetchone()[0]
    sample = [db.execute(f'SELECT count(*), sum(v), sum(id) FROM s{index}').fetchone() for index in range(0, SMALL_TABLES, 97)]
    indexed = db.execute('SELECT v FROM s700 WHERE v = 1400').fetchall()
    wide = db.execute('SELECT * FROM wide ORDER BY id').fetchall()
    columns = len(db.execute('SELECT * FROM wide LIMIT 1').description)
    return dict(tables=tables, sample=sample, indexed=indexed, wide=[tuple(row) for row in wide], wide_columns=columns)


def wide_table(db):
    names = ['id INT PRIMARY KEY'] + [f'c{i} INT' for i in range(1, WIDE_INT + 1)] + [f't{i} TEXT' for i in range(1, WIDE_TEXT + 1)]
    check(len(names) == 1600, 'wide table definition')
    db.execute('CREATE TABLE wide (' + ', '.join(names) + ')')

    def row(key):
        text = ', '.join(f"'{key}-{i}-" + 'x' * 40 + "'" for i in range(1, WIDE_TEXT + 1))
        return f'({key}, ' + ', '.join(str(key * 10000 + i) for i in range(1, WIDE_INT + 1)) + ', ' + text + ')'

    # One row a statement: statement text is at most 64 KiB (-Dexpansion-bytes).
    with db.transaction():
        for key in range(1, 21):
            db.execute('INSERT INTO wide VALUES ' + row(key))
    rows = db.execute('SELECT * FROM wide ORDER BY id').fetchall()
    check(len(rows) == 20 and all(len(r) == 1600 for r in rows), 'SELECT * of the 1600-column table')
    check(rows[4][0] == 5 and rows[4][1500] == 5 * 10000 + 1500 and rows[4][1599] == '5-99-' + 'x' * 40, 'wide row values')
    db.execute("UPDATE wide SET c7 = c7 + 1, t3 = 'changed', c1500 = -id WHERE id <= 10")
    check(db.execute('SELECT sum(c7), min(c1500), count(*) FROM wide WHERE t3 = \'changed\'').fetchone() ==
          (sum(k * 10000 + 7 + 1 for k in range(1, 11)), -10, 10), 'UPDATE of the wide table')
    db.execute('ALTER TABLE wide DROP COLUMN c1499')
    check(len(db.execute('SELECT * FROM wide LIMIT 1').description) == 1599, 'DROP COLUMN')
    # A dropped column keeps its number, as in PostgreSQL: the 1,600-column
    # table takes no more, and one of 1,599 takes its last.
    full = sqlstate(db, 'ALTER TABLE wide ADD COLUMN extra BIGINT DEFAULT 7')
    check(full == '54011', f'ADD COLUMN past 1600 numbers: {full}')
    db.execute('CREATE TABLE wide_less (' + ', '.join(f'c{i} INT' for i in range(1599)) + ')')
    db.execute('INSERT INTO wide_less (c0) SELECT generate_series(1, 20)')
    db.execute('ALTER TABLE wide_less ADD COLUMN extra BIGINT DEFAULT 7')
    check(len(db.execute('SELECT * FROM wide_less LIMIT 1').description) == 1600, 'ADD COLUMN')
    check(db.execute('SELECT sum(extra) FROM wide_less').fetchone()[0] == 140, 'ADD COLUMN default')
    db.execute('DROP TABLE wide_less')
    db.execute('UPDATE wide SET c1498 = id WHERE id > 15')
    over = sqlstate(db, 'CREATE TABLE too_wide (' + ', '.join(f'c{i} INT' for i in range(1601)) + ')')
    check(over is not None and over.startswith('54'), f'1601 columns: {over}')


def prove_durable(binary, root, report):
    wal = root / 'wide.wal'
    options = ['--data', str(wal)]
    with Server(binary, options + ['--create-data']) as server:
        empty = run_stats(server, lambda db: db.execute('CREATE TABLE seed (id INT)'))
        check(empty['table_used_bytes'] < 64 * 1024 and empty['tables'] == 1, f'empty database {empty}')
        started = time.monotonic()
        many = run_stats(server, lambda db: create_small_tables(db, SMALL_TABLES))
        report['create_2100_seconds'] = round(time.monotonic() - started, 1)
        check(many['tables'] == SMALL_TABLES + 1 and many['table_refusals'] == 0, f'2100 tables {many}')
        check(many['table_used_bytes'] <= many['table_arena_bytes'] and many['schema_used_bytes'] <= many['schema_arena_bytes'], 'within regions')
        report['tables_2100'] = dict(table_used_bytes=many['table_used_bytes'], schema_used_bytes=many['schema_used_bytes'],
                                     schema_catalog_bytes=many['schema_catalog_bytes'], typed_row_bytes=many['typed_row_bytes'],
                                     table_arena_bytes=many['table_arena_bytes'], schema_arena_bytes=many['schema_arena_bytes'],
                                     bytes_per_table=(many['table_used_bytes'] + many['schema_used_bytes'] + many['typed_row_bytes']) // SMALL_TABLES,
                                     rss_bytes=server.rss())
        wide = run_stats(server, wide_table)
        report['wide_1600'] = dict(table_bytes=wide['table_used_bytes'] - many['table_used_bytes'],
                                   schema_bytes=wide['schema_used_bytes'] - many['schema_used_bytes'],
                                   typed_row_bytes=wide['typed_row_bytes'] - many['typed_row_bytes'], rss_bytes=server.rss())

        def cycle(db, rows):
            db.execute('CREATE TABLE cyc (id INT PRIMARY KEY, v INT, w TEXT)')
            for start in range(0, rows, 250):
                db.execute('INSERT INTO cyc VALUES ' + ', '.join(f"({i}, {i * 3}, 'w{i}')" for i in range(start, min(rows, start + 250))))
            db.execute('CREATE INDEX cyc_v ON cyc (v)')
            db.execute('ALTER TABLE cyc ADD COLUMN z INT')
            check(db.execute('SELECT count(*) FROM cyc WHERE v = 300').fetchone()[0] == 1, 'cycle index')
            db.execute('DROP TABLE cyc')
            db.execute('SELECT 1')

        settled = run_stats(server, lambda db: cycle(db, 1000))
        moved = settled['tables_moved']
        for round_ in range(12):
            now = run_stats(server, lambda db: cycle(db, 1000 + round_ * 100))
            check(now['table_used_bytes'] == settled['table_used_bytes'] and now['schema_used_bytes'] == settled['schema_used_bytes']
                  and now['tables'] == settled['tables'], f'round {round_}: {now} vs {settled}')
            check(now['table_blocks'] == settled['table_blocks'] and now['typed_row_blocks'] == settled['typed_row_blocks'], f'blocks round {round_}')
        check(now['tables_moved'] > moved, 'cycles grew a table past its first block')
        report['cycles'] = dict(table_used_bytes=now['table_used_bytes'], schema_used_bytes=now['schema_used_bytes'],
                                free_pieces=now['table_free_pieces'], tables_moved=now['tables_moved'])
        with server.connect() as db:
            expected = fingerprint(db)
    check(expected['tables'] == SMALL_TABLES + 1 + 1, f'tables {expected["tables"]}')
    check(expected['wide_columns'] == 1599 and len(expected['wide']) == 20, 'wide fingerprint')
    with Server(binary, options) as server:
        with server.connect() as db:
            check(fingerprint(db) == expected, 'stopped restart changed the contents')
            db.execute('INSERT INTO s5 VALUES (55, 55, NULL)')
            db.execute('UPDATE wide SET c1 = c1 + 1 WHERE id = 20')
        server.kill()
    with Server(binary, options) as server:
        with server.connect() as db:
            after = fingerprint(db)
            check(db.execute('SELECT v FROM s5 WHERE id = 55').fetchone() == (55,), 'killed restart lost a commit')
            check(after['wide'][19][1] == expected['wide'][19][1] + 1, 'killed restart lost the wide update')
            expected = after

def prove_checkpoint(binary, root):
    """A checkpoint generation built from a WAL restores its tables from the
    base image. Base images hold tables without secondary indexes (a ZPM
    rule independent of table banks), so this database has none."""
    wal = root / 'image.wal'
    with Server(binary, ['--data', str(wal), '--create-data']) as server:
        with server.connect() as db:
            for start in range(0, 600, BATCH):
                with db.transaction():
                    for index in range(start, start + BATCH):
                        db.execute(f'CREATE TABLE s{index} (id INT PRIMARY KEY, v INT NOT NULL, name TEXT)')
                        db.execute(f"INSERT INTO s{index} VALUES ({index}, {index * 2}, 'n{index}'), ({index + 100000}, 1, NULL)")
            names = ['id INT PRIMARY KEY'] + [f'c{i} INT' for i in range(1, 1600)]
            db.execute('CREATE TABLE wide (' + ', '.join(names) + ')')
            for key in range(1, 6):
                db.execute(f'INSERT INTO wide VALUES ({key}, ' + ', '.join(str(key * 10000 + i) for i in range(1, 1600)) + ')')

            def contents():
                return (db.execute("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace").fetchone()[0],
                        [db.execute(f'SELECT count(*), sum(v), sum(id) FROM s{index}').fetchone() for index in range(0, 600, 37)],
                        [tuple(row) for row in db.execute('SELECT * FROM wide ORDER BY id').fetchall()])
            expected = contents()
    check(expected[0] == 601 and len(expected[2][0]) == 1600, 'checkpoint database')
    stem = root / 'checkpoint'
    bootstrap = subprocess.run([str(binary), '--data', str(wal), '--bootstrap-checkpoint', '--checkpoint-stem', str(stem),
                                '--checkpoint-id', IDENTITY], capture_output=True, text=True, timeout=300)
    check(bootstrap.returncode == 0, f'bootstrap checkpoint: {bootstrap.stderr[-2000:]}')
    checkpoint = ['--checkpoint-stem', str(stem), '--checkpoint-id', IDENTITY]
    for round_ in range(2):
        with Server(binary, checkpoint) as server:
            with server.connect() as db:
                got = (db.execute("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace").fetchone()[0],
                       [db.execute(f'SELECT count(*), sum(v), sum(id) FROM s{index}').fetchone() for index in range(0, 600, 37)],
                       [tuple(row) for row in db.execute('SELECT * FROM wide ORDER BY id').fetchall()])
                if round_ == 0:
                    check(got == expected, 'checkpoint base image changed the contents')
                    db.execute('INSERT INTO s6 VALUES (66, 66, NULL)')
                else:
                    check(got[0] == expected[0] and got[2] == expected[2], 'checkpoint reopen')
                    check(db.execute('SELECT v FROM s6 WHERE id = 66').fetchone() == (66,), 'checkpoint WAL lost a commit')


def prove_cluster(binary, root, report):
    base = root / 'cluster'
    options = ['--database-cluster', '--data', str(base)]
    with Server(binary, options + ['--create-data']) as server:
        with server.connect('postgres') as db:
            db.execute('CREATE DATABASE second')
            db.execute('CREATE TABLE here (id INT PRIMARY KEY)')
            db.execute('INSERT INTO here VALUES (1)')
        with server.connect('second') as db:
            create_small_tables(db, 300, prefix='c')
            check(db.execute('SELECT sum(v) FROM c299').fetchone()[0] == 599, 'second database tables')
            check(sqlstate(db, 'SELECT * FROM here') == '42P01', 'databases share tables')
    with Server(binary, options) as server:
        with server.connect('second') as db:
            check(db.execute('SELECT sum(v) FROM c299').fetchone()[0] == 599, 'cluster restart lost tables')
            check(db.execute("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace").fetchone()[0] == 300, 'cluster table count')
        with server.connect('postgres') as db:
            check(db.execute('SELECT count(*) FROM here').fetchone()[0] == 1, 'primary database')
    report['cluster_tables'] = 300


def prove_limits(binary, report):
    # Out of table memory: 53200, nothing changed, the server keeps working.
    # --rows is far above what 2 MiB can hold (a row and its two versions
    # take over 100 bytes there), so memory is the limit that is reached: at
    # the default 4,096 rows a table fits, and stops at --rows with 54000.
    default_rows = capabilities(binary)['max_rows_per_table']
    with Server(binary, ['--memory', '--table-memory', '2MiB', '--rows', '100000']) as server:
        with server.connect() as db:
            db.execute('CREATE TABLE small (id INT PRIMARY KEY, v INT)')
            db.execute('INSERT INTO small VALUES (1, 2)')
            db.execute('CREATE TABLE grows (id INT PRIMARY KEY, v INT, w TEXT)')
            inserted = 0
            state = None
            while inserted < 1000000 and state is None:
                state = sqlstate(db, 'INSERT INTO grows VALUES ' + ', '.join(f"({i}, {i}, 'row {i}')" for i in range(inserted, inserted + 200)))
                if state is None:
                    inserted += 200
            check(state == '53200', f'table memory exhausted: {state} after {inserted} rows')
            check(default_rows <= inserted < 100000, f'table memory held {inserted} rows')
            check(db.execute('SELECT count(*) FROM grows').fetchone()[0] == inserted, 'refused insert changed rows')
            db.execute('INSERT INTO small VALUES (2, 3)')
            check(db.execute('SELECT sum(v) FROM small').fetchone()[0] == 5, 'server usable after 53200')
            db.execute('DROP TABLE grows')
            db.execute('SELECT 1')
            db.execute('CREATE TABLE again (id INT PRIMARY KEY)')
            db.execute('INSERT INTO again SELECT generate_series(1, 2000)')
            check(db.execute('SELECT count(*) FROM again').fetchone()[0] == 2000, 'memory returned by DROP')
        report['table_memory_2mib_rows'] = inserted
    # A table past --rows: 54000.
    with Server(binary, ['--memory', '--rows', '1000']) as server:
        with server.connect() as db:
            db.execute('CREATE TABLE capped (id INT PRIMARY KEY)')
            db.execute('INSERT INTO capped SELECT generate_series(1, 1000)')
            state = sqlstate(db, 'INSERT INTO capped VALUES (1001)')
            check(state == '54000', f'row limit: {state}')
            check(db.execute('SELECT count(*) FROM capped').fetchone()[0] == 1000, 'row limit kept rows')


def prove_cursors(binary, report):
    caps = capabilities(binary)
    check(caps['cursor_cells'] == caps['cursor_rows'] * 48, f'cursor pool {caps["cursor_rows"]} rows, {caps["cursor_cells"]} cells')
    rows = 20000
    table_rows = 4000  # within the default --rows (4,096)
    with Server(binary, ['--memory']) as server:
        with server.connect() as db:
            db.execute('CREATE TABLE narrow (id INT PRIMARY KEY, v INT)')
            db.execute(f'INSERT INTO narrow SELECT g, g * 2 FROM generate_series(1, {table_rows}) AS s(g)')
            with db.transaction():
                # Generated and sorted rows stay in the pool (no scan stream).
                db.execute(f'DECLARE g SCROLL CURSOR FOR SELECT g, g * 2 FROM generate_series(1, {rows}) AS s(g)')
                db.execute(f'MOVE ABSOLUTE {rows - 2} IN g')
                check(db.execute('FETCH 2 FROM g').fetchall() == [(rows - 1, (rows - 1) * 2), (rows, rows * 2)], 'narrow cursor tail')
                check(db.execute('FETCH FIRST FROM g').fetchall() == [(1, 2)], 'narrow cursor head')
                db.execute('DECLARE c SCROLL CURSOR FOR SELECT id, v FROM narrow ORDER BY id DESC')
                check(db.execute('FETCH LAST FROM c').fetchall() == [(1, 2)], 'sorted table cursor')
            db.execute(f'''CREATE FUNCTION narrow_sum() RETURNS bigint LANGUAGE plpgsql AS $$
                DECLARE total bigint := 0; r record;
                BEGIN FOR r IN SELECT g, g * 2 AS v FROM generate_series(1, {rows}) AS s(g) LOOP total := total + r.g; END LOOP; RETURN total; END $$''')
            check(db.execute('SELECT narrow_sum()').fetchone()[0] == rows * (rows + 1) // 2, 'FOR loop over 20,000 rows')
            db.execute('''CREATE FUNCTION table_sum() RETURNS bigint LANGUAGE plpgsql AS $$
                DECLARE total bigint := 0; r record;
                BEGIN FOR r IN SELECT id, v FROM narrow ORDER BY v DESC LOOP total := total + r.v; END LOOP; RETURN total; END $$''')
            check(db.execute('SELECT table_sum()').fetchone()[0] == table_rows * (table_rows + 1), 'FOR loop over a sorted table')
            # A 1,600-column cursor: its rows take 1,600 cells each.
            fits = caps['cursor_cells'] // 1600 // 2
            db.execute('CREATE TABLE wide_rows (' + ', '.join(['id INT PRIMARY KEY'] + [f'c{i} INT' for i in range(1, 1600)]) + ')')
            db.execute('INSERT INTO wide_rows SELECT g, ' + ', '.join(f'g + {i}' for i in range(1, 1600)) + f' FROM generate_series(1, {fits}) AS s(g)')
            with db.transaction():
                db.execute('DECLARE w SCROLL CURSOR FOR SELECT * FROM wide_rows ORDER BY id')
                last = db.execute('FETCH LAST FROM w').fetchall()
                check(len(last) == 1 and len(last[0]) == 1600 and last[0][0] == fits and last[0][1599] == fits + 1599, 'wide cursor')
    report['cursor_pool'] = dict(cursor_rows=caps['cursor_rows'], cursor_cells=caps['cursor_cells'], narrow_rows=rows, wide_rows=fits)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    caps = capabilities(binary)
    check(caps.get('table_banks') is True, 'build without table banks')
    check(caps['tables'] >= 4096 and caps['columns'] == 1600, f'tables {caps["tables"]} columns {caps["columns"]}')
    check(caps['schema_tables'] == caps['tables'] and caps['new_table_bank_bytes'] > 0, 'schema and bank plan')
    report = dict(suite='wide-schema', tables=caps['tables'], columns=caps['columns'], database_bytes=caps['database_bytes'],
                  table_memory_bytes=caps['table_memory_bytes'], schema_memory_bytes=caps['schema_memory_bytes'],
                  backing_bytes=caps['backing_bytes'], new_table_bank_bytes=caps['new_table_bank_bytes'])
    explicit = capabilities(binary, '--table-memory', '64MiB', '--schema-memory', '128MiB', '--initial-rows', '16')
    check(explicit['table_memory_bytes'] == 64 << 20 and explicit['schema_memory_bytes'] == 128 << 20 and explicit['initial_rows'] == 16, 'explicit regions')
    refused = subprocess.run([str(binary), '--capabilities', '--schema-memory', '1MiB'], capture_output=True, text=True, timeout=60)
    check(refused.returncode != 0, 'a schema region without room for the catalog was accepted')
    with tempfile.TemporaryDirectory(prefix='ramsql-wide-') as directory:
        root = Path(directory)
        prove_durable(binary, root, report)
        prove_checkpoint(binary, root)
        prove_cluster(binary, root, report)
        prove_limits(binary, report)
    prove_cursors(binary, report)
    report['passed'] = True
    print(json.dumps(report))


if __name__ == '__main__':
    main()
