"""Typed rows sized by each table's schema, charged at CREATE TABLE.

Live PostgreSQL checks against the default (typed) row storage:
- every column kind round-trips, bound parameters longer than the inline
  text width included, through ALTER ADD COLUMN and ALTER COLUMN TYPE;
- DROP TABLE returns the table's memory: many more create/drop cycles than
  the server has row arenas succeed;
- a table whose rows the memory budget cannot hold fails CREATE with 53200
  and a smaller table still fits afterwards;
- a durable database restarts with typed tables, including after ALTER and
  with arrays longer than a cell.
"""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.sig-cache' / 'client-deps'))
import psycopg  # noqa: E402


@contextmanager
def server(binary, *extra):
    process = subprocess.Popen([str(binary), '--serve', '--insecure-local', '--port', '0', *extra],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
    try:
        line = lines.get(timeout=120)
        assert line.startswith('RAMSQL postgres '), (line, process.poll(), process.stderr.read() if process.poll() is not None else '')
        yield int(line.split()[2].rsplit(':', 1)[1])
        assert process.poll() is None, 'server exited during the test'
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def connect(port):
    return psycopg.connect(host='127.0.0.1', port=port, user='postgres', dbname='postgres', autocommit=True)


def kinds(cur):
    cur.execute("CREATE TABLE kinds (id INT PRIMARY KEY, n NUMERIC, u UUID, span INTERVAL, list INT[], doc JSONB, host INET, note TEXT, day DATE)")
    cur.execute("INSERT INTO kinds VALUES (1, -12345.678, 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', INTERVAL '1 day 02:03:04', ARRAY[1,2,3],"
                " '{\"k\": [1, 2]}', '10.1.2.3/24', repeat('x', 500), DATE '2026-12-08'), (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)")
    cur.execute("UPDATE kinds SET n = n * 2 WHERE id = 1")


def check_kinds(cur, altered):
    cur.execute("SELECT id, n::text, u::text, span::text, list::text, doc::text, host::text, length(note), day::text FROM kinds ORDER BY id")
    rows = cur.fetchall()
    first = (1, '-24691.356', 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '1 day 02:03:04', '{1,2,3}', '{"k": [1, 2]}', '10.1.2.3/24', 500,
             '2026-12-08 00:00:00' if altered else '2026-12-08')
    assert rows[0] == first, rows
    assert rows[1] == (2, None, None, None, None, None, None, None, None), rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    args = parser.parse_args()
    caps = subprocess.run([str(args.binary), '--capabilities'], capture_output=True, text=True, check=True)
    if '"row_storage":"typed"' not in caps.stdout:
        print('SKIP typed rows: this build has no typed row storage')
        return
    assertions = 0
    with server(args.binary, '--memory') as port, connect(port) as conn, conn.cursor() as cur:
        kinds(cur)
        check_kinds(cur, False)
        cur.execute("ALTER TABLE kinds ALTER COLUMN day TYPE TIMESTAMP")
        cur.execute("ALTER TABLE kinds DROP COLUMN IF EXISTS missing")
        check_kinds(cur, True)
        cur.execute("CREATE INDEX kinds_note ON kinds (note)")
        cur.execute("SELECT id FROM kinds WHERE note = repeat('x', 500)")
        assert cur.fetchall() == [(1,)]
        # Bound parameters longer than the inline text width (extended protocol).
        long_note = 'p' * 5000
        cur.execute("CREATE TABLE longs (id INT PRIMARY KEY, note TEXT, doc JSONB)")
        cur.execute("INSERT INTO longs VALUES (%s, %s, %s)", (4, long_note, '{"pad": "' + 'q' * 3000 + '"}'))
        cur.execute("UPDATE longs SET note = %s WHERE id = %s", (long_note + '!', 4))
        cur.execute("SELECT note, length(doc::text) FROM longs WHERE id = %s", (4,))
        assert cur.fetchone() == (long_note + '!', 3011)
        # COPY FROM and COPY TO carry values longer than a cell.
        with cur.copy("COPY longs (id, note, doc) FROM STDIN") as copy:
            for row in range(5, 25):
                copy.write_row((row, 'c' * (1000 * row), '{"n": "' + 'z' * (500 * row) + '"}'))
        cur.execute("SELECT count(*), sum(length(note)), sum(length(doc::text)) FROM longs WHERE id >= 5")
        assert cur.fetchone() == (20, sum(1000 * r for r in range(5, 25)), sum(500 * r + 9 for r in range(5, 25)))
        with cur.copy("COPY (SELECT id, note FROM longs WHERE id >= 5 ORDER BY id) TO STDOUT") as copy:
            copied = [row for row in copy.rows()]
        assert len(copied) == 20 and all(len(note) == 1000 * int(row_id) for row_id, note in copied), [len(n) for _, n in copied]
        cur.execute("DROP TABLE longs")
        assertions += 8
        # 600 cycles: more than the server's row arenas (tables x 2 x 4).
        for cycle in range(600):
            cur.execute("CREATE TABLE cycle (id BIGINT PRIMARY KEY, label TEXT, at TIMESTAMP)")
            cur.execute("INSERT INTO cycle VALUES (%s, 'row', TIMESTAMP '2026-01-01')", (cycle,))
            if cycle % 3 == 0:
                cur.execute("ALTER TABLE cycle ADD COLUMN extra INT DEFAULT 7")
            cur.execute("DROP TABLE cycle")
        assertions += 600
        cur.execute("SELECT count(*) FROM kinds")
        assert cur.fetchone() == (2,)

    # A table larger than the budget fails with 53200 and leaves no table.
    big = ','.join(['1000000'] + ['1024'] * 31)
    with server(args.binary, '--memory', '--table-rows', big, '--work-rows', '4096', '--memory-budget', str(2 * 1024 ** 3)) as port, \
            connect(port) as conn, conn.cursor() as cur:
        try:
            cur.execute("CREATE TABLE huge (a TEXT, b TEXT, c TEXT, d TEXT, e TEXT, f TEXT, g TEXT, h TEXT, i TEXT)")
            raise AssertionError('a table beyond the memory budget was created')
        except psycopg.Error as error:
            assert error.sqlstate == '53200', (error.sqlstate, error)
        cur.execute("SELECT count(*) FROM pg_class WHERE relname = 'huge'")
        assert cur.fetchone() == (0,)
        cur.execute("CREATE TABLE fits (id INT PRIMARY KEY)")
        cur.execute("INSERT INTO fits SELECT generate_series(1, 1000)")
        cur.execute("SELECT count(*) FROM fits")
        assert cur.fetchone() == (1000,)
        assertions += 3

    # Durable restart replays typed tables, including the ALTER rewrite.
    with tempfile.TemporaryDirectory(prefix='ramsql-typed-rows-') as directory:
        wal = str(Path(directory) / 'typed.wal')
        with server(args.binary, '--data', wal, '--create-data') as port, connect(port) as conn, conn.cursor() as cur:
            kinds(cur)
            cur.execute("ALTER TABLE kinds ALTER COLUMN day TYPE TIMESTAMP")
            cur.execute("CREATE TABLE lists (id INT PRIMARY KEY, tags TEXT[], nums INT[])")
            cur.execute("INSERT INTO lists VALUES (1, %s, %s)", (['t' * 400] * 6, list(range(500))))
            cur.execute("UPDATE lists SET tags = array_append(tags, %s) WHERE id = 1", ('u' * 300,))
            cur.execute("CREATE TABLE gone (id INT)")
            cur.execute("DROP TABLE gone")
        with server(args.binary, '--data', wal) as port, connect(port) as conn, conn.cursor() as cur:
            check_kinds(cur, True)
            # Long arrays replay from the log.
            cur.execute("SELECT tags, nums, length(array_to_string(tags, ',')), length(row_to_json(lists)::text) > 3000 FROM lists")
            tags, nums, joined, long_json = cur.fetchone()
            assert tags == ['t' * 400] * 6 + ['u' * 300] and nums == list(range(500)) and joined == 2700 + 6 and long_json, (len(tags), joined)
            cur.execute("SELECT length(array_agg(note)::text) FROM (SELECT repeat('a', 900) AS note FROM generate_series(1, 4)) s")
            assert cur.fetchone()[0] == 4 * 900 + 5
            assertions += 2
            cur.execute("INSERT INTO kinds (id, note) VALUES (3, 'after restart')")
            cur.execute("SELECT note FROM kinds WHERE id = 3")
            assert cur.fetchone() == ('after restart',)
            assertions += 2
    print(f'PASS typed rows: every kind, ALTER, {assertions} checks, memory returned on DROP, 53200 beyond the budget, durable replay')


if __name__ == '__main__':
    main()
