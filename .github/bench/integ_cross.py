"""Cross-lane result check for the integrated candidate (diagnostic; bench
branches only, never merged).

The three lanes meet in one statement here: the planner lane's canonical
forms and decorrelated blocks, the scan lane's typed scans, IN lists,
integer parameters and scan lanes, and the server lane's retained plans,
Describe reuse and lazy transaction blocks. Every statement runs on RAMSQL
and on native PostgreSQL over the same data and must return the same rows:

- simple Query twice and the extended protocol three times on one
  connection (the repeats run on the read context's retained plan, the third
  on a named prepared statement);
- parameterized, with several argument sets on one prepared statement;
- inside READ COMMITTED and REPEATABLE READ blocks (lazy blocks);
- again after another connection commits updates, deletes and inserts
  (retained plans must not outlive the commit);
- a REPEATABLE READ block that must keep its snapshot across that commit;
- from four connections at once (scans stay on their reactors) and from
  one connection alone (scans may take lane helpers).

Long chains (the planner lane's chain flattening) are statements of the
list: a 1,000-predicate AND, a 500-term OR that becomes an IN list, a
200-term sum.

Failures are compared between RAMSQL's two lanes, not with PostgreSQL's
wording: every statement of ERRORS fails once on a read worker (autocommit)
and once on the exclusive lane (inside a block that has written), in the
simple and the extended protocol, and SQLSTATE, message, DETAIL, HINT and
position must be the same on both. A refusal for --work-rows or
--result-rows must name its option on both. PostgreSQL's SQLSTATE is
printed beside each for information.

A statement ended by statement_timeout or by a cancel request is compared
with PostgreSQL as well: SQLSTATE and message, on a read worker, on the
exclusive lane and inside a lazy block, simple and extended.

usage: python3 integ_cross.py --ramsql 127.0.0.1:55630/ramsql --postgres 127.0.0.1:55620/postgres [--rows 200000] [--only errors]
"""
import argparse
import sys
import threading

import psycopg

FACT = 'CREATE TABLE f(id INT PRIMARY KEY, k INT NOT NULL, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)'
DIM = 'CREATE TABLE d(id INT PRIMARY KEY, x INT NOT NULL, label TEXT NOT NULL)'
DIM_ROWS = 5000

STATEMENTS = [
    'SELECT count(*) FROM f WHERE grp = 1 OR grp = 3 OR grp = 5',
    'SELECT count(*) FROM f WHERE grp IN (1, 3, 5)',
    'SELECT count(*), sum(val) FROM f WHERE NOT (grp IN (1, 2))',
    'SELECT count(*), sum(val) FROM f WHERE grp NOT IN (1, 2)',
    'SELECT count(*) FROM f WHERE val BETWEEN 100000 AND 200000',
    'SELECT count(*) FROM f WHERE val NOT BETWEEN 100000 AND 200000',
    'SELECT count(*), sum(val) FROM f WHERE grp = 3 AND val BETWEEN 100000 AND 200000',
    'SELECT count(*) FROM f WHERE NOT (grp = 3)',
    'SELECT count(*) FROM f WHERE NOT (val < 500000)',
    'SELECT id, val FROM f WHERE id = 17 OR id = 1234 OR 5 = id ORDER BY id',
    'SELECT id, val FROM f WHERE id IN (17, 1234) OR id = 5 ORDER BY id',
    'SELECT id, val FROM f WHERE id BETWEEN 500 AND 509 ORDER BY id',
    'SELECT id, val FROM f WHERE NOT (id >= 12) ORDER BY id',
    'SELECT id, grp, val, name FROM f WHERE id = 4242',
    'SELECT id, val FROM f ORDER BY val DESC, id LIMIT 10',
    'SELECT id, val FROM f ORDER BY val DESC, id LIMIT 10 OFFSET 0',
    'SELECT id, val FROM f ORDER BY val DESC, id LIMIT 10 OFFSET 5',
    'SELECT id, val + grp AS s FROM f WHERE id <= 2000 ORDER BY val + grp DESC, id LIMIT 7',
    'SELECT DISTINCT grp FROM f ORDER BY grp',
    'SELECT DISTINCT grp, k % 3 FROM f WHERE val > 900000 ORDER BY 1, 2',
    'SELECT grp, count(*), sum(val), min(val), max(val) FROM f GROUP BY grp ORDER BY grp',
    'SELECT grp, count(*) FROM f WHERE grp = 1 OR grp = 3 OR grp = 5 GROUP BY grp ORDER BY grp',
    'SELECT grp, count(*), sum(val) FROM f WHERE val BETWEEN 1000 AND 900000 AND grp IN (0, 2, 4, 6, 8) GROUP BY grp ORDER BY grp',
    'SELECT count(DISTINCT k) FROM f WHERE grp IN (2, 4)',
    'SELECT id, val, name FROM f WHERE val < 2000 ORDER BY id',
    'SELECT id, val FROM f WHERE grp = 3 AND val BETWEEN 100000 AND 101000 ORDER BY val, id',
    'SELECT id, val FROM f WHERE (grp = 3 OR grp = 4) AND val < 1500 ORDER BY id',
    'SELECT count(*) FROM f WHERE val > (SELECT avg(val) FROM f)',
    'SELECT count(*) FROM f WHERE val > (SELECT max(val) FROM f WHERE grp = 3) - 5000',
    'SELECT (SELECT count(*) FROM f WHERE grp = 3 AND val > 990000), (SELECT count(*) FROM f WHERE grp = 3 AND val > 990000), (SELECT min(val) FROM f WHERE grp IN (1, 2))',
    'SELECT count(*) FROM d WHERE EXISTS (SELECT 1 FROM f WHERE f.k = d.id AND f.val > 900000)',
    'SELECT count(*) FROM d WHERE d.id IN (SELECT f.k FROM f WHERE f.val > 900000)',
    'SELECT count(*) FROM d WHERE NOT EXISTS (SELECT 1 FROM f WHERE f.k = d.id AND f.grp = 3)',
    'SELECT count(*) FROM d WHERE d.id <= 30 AND d.x NOT IN (SELECT f.grp FROM f WHERE f.k = d.id)',
    'SELECT d.id, (SELECT count(*) FROM f WHERE f.k = d.id) FROM d WHERE d.id <= 20 ORDER BY d.id',
    'SELECT d.id, (SELECT count(*) FROM f JOIN d d2 ON d2.id = f.grp + 1 WHERE f.k = d.id AND d2.x < 5) FROM d WHERE d.id <= 20 ORDER BY d.id',
    'SELECT count(*) FROM f WHERE id <= 40 AND val > (SELECT avg(f2.val) FROM f f2 WHERE f2.grp = f.grp)',
    'SELECT count(*) FROM d WHERE EXISTS (SELECT 1 FROM f WHERE f.k = d.id AND (f.grp = 1 OR f.grp = 3) AND f.val BETWEEN 100000 AND 600000)',
    'SELECT count(*), sum(f.val) FROM f JOIN d ON f.id = d.id WHERE d.x = 7',
    'SELECT count(*), sum(f.val) FROM d JOIN f ON f.id = d.id WHERE d.id = 7',
    'SELECT d.x, count(*), sum(f.val) FROM f JOIN d ON d.id = f.k GROUP BY d.x ORDER BY d.x',
    'SELECT d.x, count(*), sum(f.val) FROM f JOIN d ON d.id = f.k WHERE f.grp IN (1, 3, 5) GROUP BY d.x ORDER BY d.x',
    'SELECT d.x, count(*) FROM f JOIN d ON d.id = f.k WHERE f.grp = 1 OR f.grp = 3 GROUP BY d.x ORDER BY d.x',
    'SELECT d.label, count(DISTINCT f.grp) FROM f JOIN d ON d.id = f.k WHERE d.id <= 50 GROUP BY d.label ORDER BY d.label',
    'SELECT d.x, sum(f.val) AS s FROM f JOIN d ON d.id = f.k GROUP BY d.x ORDER BY s DESC, d.x LIMIT 5',
    'SELECT id FROM f WHERE id <= 10 ORDER BY id',
    'SELECT count(*) FROM f',
    'SELECT 1',
    # No ORDER BY: compared as bags.
    'SELECT id, val FROM f WHERE grp = 3 AND val > 990000',
    'SELECT id, grp, val, name FROM f WHERE val > 999000',
    'SELECT id, val FROM f WHERE grp IN (1, 3) AND val > 995000',
    # Grouped joins: folded while reading, hash-grouped, through a primary key.
    'SELECT f.grp, count(*), sum(d.x) FROM f JOIN d ON d.id = f.k GROUP BY f.grp ORDER BY f.grp',
    'SELECT d.x, f.grp, count(*), min(f.val), max(f.val) FROM f JOIN d ON d.id = f.k WHERE d.x < 4 GROUP BY d.x, f.grp ORDER BY d.x, f.grp',
    'SELECT d.label, count(*) FROM f JOIN d ON d.id = f.k WHERE f.val > 995000 GROUP BY d.label ORDER BY d.label',
    'SELECT a.grp, b.grp, count(*) FROM f a JOIN f b ON b.id = a.k GROUP BY a.grp, b.grp ORDER BY a.grp, b.grp',
    # LEFT JOIN: streamed through a primary key, NULL-extended misses, grouped.
    'SELECT d.x, count(f.id), coalesce(sum(f.val), 0) FROM d LEFT JOIN f ON f.id = d.id + 199000 GROUP BY d.x ORDER BY d.x',
    'SELECT d.id, f.val FROM d LEFT JOIN f ON f.id = d.id * 100 WHERE d.id BETWEEN 1990 AND 2010 ORDER BY d.id',
    'SELECT d.x, count(*) AS n, count(f.k) FROM d LEFT JOIN f ON f.k = d.id AND f.val > 990000 GROUP BY d.x ORDER BY d.x',
    'SELECT count(*) FROM d LEFT JOIN f ON f.k = d.id AND f.grp = 11 WHERE f.id IS NULL',
    # Equality joins whose build side (200,000 rows) exceeds the 65,536-row workspace.
    'SELECT count(*), sum(a.val) FROM f a JOIN f b ON b.val = a.val',
    'SELECT a.grp, count(*) FROM f a JOIN f b ON b.val = a.val AND b.id <> a.id GROUP BY a.grp ORDER BY a.grp',
    'SELECT count(*) FROM f a JOIN f b ON b.k = a.k WHERE a.id <= 2000 AND b.val < 50000',
    # IN lists over and under the workspace.
    'SELECT count(*) FROM f WHERE val IN (SELECT val FROM f WHERE grp < 5)',
    'SELECT count(*) FROM f WHERE val NOT IN (SELECT val FROM f WHERE grp < 5)',
    'SELECT count(*), sum(val) FROM f WHERE k IN (SELECT id FROM d WHERE x < 50)',
    'SELECT count(*) FROM d WHERE id IN (SELECT k FROM f WHERE val > 500000)',
    # Correlated blocks whose keyed rows exceed the workspace (val has about
    # 180,000 distinct values against 65,536 workspace rows): class mode.
    'SELECT count(*) FROM f a WHERE a.id <= 3000 AND EXISTS (SELECT 1 FROM f b WHERE b.val = a.val AND b.id <> a.id)',
    'SELECT a.id, (SELECT count(*) FROM f b WHERE b.val = a.val) FROM f a WHERE a.id <= 60 ORDER BY a.id',
    'SELECT count(*) FROM f a WHERE a.grp = 3 AND a.id <= 40000 AND NOT EXISTS (SELECT 1 FROM f b WHERE b.val = a.val AND b.grp <> 3)',
    'SELECT count(*) FROM f a WHERE a.id <= 60 AND a.val > (SELECT avg(b.val) FROM f b WHERE b.k = a.k)',
    'SELECT count(*) FROM f a WHERE a.id > 199950 AND a.val IN (SELECT b.val FROM f b WHERE b.grp = a.grp AND b.id <= 150000)',
    # Range correlations: answered from the inner rows sorted once.
    'SELECT a.id, (SELECT count(*) FROM d WHERE d.id < a.k) FROM f a WHERE a.id <= 200 ORDER BY a.id',
    'SELECT count(*) FROM d a WHERE a.id <= 1000 AND (SELECT count(*) FROM d b WHERE b.x <= a.x) > 2500',
    'SELECT d.id, (SELECT max(f.val) FROM f WHERE f.k <= d.id AND f.grp = 2) FROM d WHERE d.id <= 12 ORDER BY d.id',
    'SELECT count(*) FROM d a WHERE a.id <= 1500 AND EXISTS (SELECT 1 FROM d b WHERE b.x > a.x AND b.id < a.id)',
    'SELECT a.id, (SELECT sum(b.x) FROM d b WHERE b.id BETWEEN a.id - 3 AND a.id + 3) FROM d a WHERE a.id <= 40 ORDER BY a.id',
    # Aggregates over many-to-many joins whose rows exceed the workspace.
    'SELECT count(*), sum(a.val), min(b.val) FROM f a JOIN f b ON b.k = a.k WHERE a.id <= 20000',
    'SELECT a.grp, count(*), sum(b.val) FROM f a JOIN f b ON b.grp = a.grp AND b.id <= 300 WHERE a.id <= 3000 GROUP BY a.grp ORDER BY a.grp',
    'SELECT d.x, count(*), sum(f.val + g.val) FROM d JOIN f ON f.k = d.id JOIN f g ON g.k = d.id WHERE d.id <= 50 GROUP BY d.x ORDER BY d.x',
    'SELECT count(DISTINCT b.id) FROM f a JOIN f b ON b.k = a.k WHERE a.id <= 2000',
    'SELECT a.grp, b.grp, count(*) FROM f a JOIN f b ON b.k = a.k WHERE a.id <= 10000 GROUP BY a.grp, b.grp ORDER BY a.grp, b.grp',
]


def chains():
    """Chains far longer than the expression depth (64): bounded by expr_nodes only."""
    conjunction = ' AND '.join(f'val <> {7 * n}' for n in range(1, 1001))
    disjunction = ' OR '.join(f'id = {397 * n}' for n in range(1, 501))
    pairs = ' OR '.join(f'(grp = {n % 10} AND val = {n * 1999})' for n in range(1, 301))
    total = ' + '.join(['val'] + [str(n) for n in range(1, 200)])
    labels = ' OR '.join(f'd.x = {n}' for n in range(0, 100, 2))
    return [
        f'SELECT count(*), sum(val) FROM f WHERE id <= 20000 AND {conjunction}',
        f'SELECT count(*), sum(val) FROM f WHERE {disjunction}',
        f'SELECT id, val FROM f WHERE {disjunction} ORDER BY id LIMIT 25',
        f'SELECT count(*) FROM f WHERE id <= 20000 AND ({pairs})',
        f'SELECT id, {total} AS s FROM f WHERE id <= 5 ORDER BY id',
        f'SELECT sum({total}) FROM f WHERE grp = 3',
        f'SELECT count(*) FROM f a JOIN d ON d.id = a.k AND ({labels}) WHERE a.id <= 5000',
    ]


STATEMENTS += chains()

# Statements that fail, with the server option a refusal must name. Data
# errors and refusals are raised while the statement runs, so the read
# worker words them itself; the others fail while binding.
ERRORS = [
    ('SELECT (val + 40000)::int2 FROM f WHERE id <= 10', None),
    ('SELECT sqrt(val - 2000000) FROM f WHERE id <= 10', None),
    ('SELECT ln(val - 2000000) FROM f WHERE id <= 10', None),
    ('SELECT power(val - val, -1) FROM f WHERE id <= 10', None),
    ('SELECT 1 / (grp - grp) FROM f WHERE id <= 10', None),
    ('SELECT name::int FROM f WHERE id <= 10', None),
    ('SELECT name::date FROM f WHERE id <= 10', None),
    ('SELECT (SELECT id FROM d) FROM f WHERE id <= 3', None),
    ('SELECT val * 2147483647 * 2147483647 * 2147483647 FROM f WHERE id <= 3', None),
    ('SELECT nope FROM f', None),
    ('SELECT * FROM nowhere', None),
    ('SELECT nofunc(val) FROM f', None),
    ('SELECT val + name FROM f', None),
    ("SELECT id FROM f WHERE val = 'x'", None),
    ("SELECT '2024-13-45'::date FROM f", None),
    ('SELECT count(*) FROM f WHERE', None),
    ('SELECT id FROM f, d', None),
    # 200,000 groups and a join of 400,000 five-column rows held whole in a
    # workspace of 65,536 rows; 3,000 and 5,000 rows returned at once with
    # 2,048 allowed (measured on candidate 3: each is refused on both lanes).
    ('SELECT max(n) FROM (SELECT val, id, count(*) AS n FROM f GROUP BY val, id) q', '--work-rows'),
    ('SELECT count(*) FROM (SELECT a.id, b.id, a.val, b.val, a.name FROM f a JOIN f b ON b.grp = a.grp WHERE a.id <= 2000 AND b.id <= 2000 OFFSET 0) q', '--work-rows'),
    ('SELECT id FROM f WHERE id <= 3000', '--result-rows'),
    ('SELECT id, val FROM f WHERE id <= 5000 ORDER BY val, id', '--result-rows'),
    ('SELECT grp, k, count(*) FROM f WHERE id <= 30000 GROUP BY grp, k ORDER BY grp, k', '--result-rows'),
]

PARAMETERIZED = [
    ('SELECT count(*) FROM f WHERE grp = %s OR grp = %s', [(1, 3), (2, 2), (9, 0), (1, 3)]),
    ('SELECT count(*), sum(val) FROM f WHERE grp IN (%s, %s, %s)', [(1, 3, 5), (0, 0, 7), (1, 3, 5)]),
    ('SELECT count(*) FROM f WHERE NOT (grp IN (%s, %s))', [(1, 2), (5, 6), (1, 2)]),
    ('SELECT count(*) FROM f WHERE val BETWEEN %s AND %s', [(100000, 200000), (5, 70000), (200000, 100000), (100000, 200000)]),
    ('SELECT count(*), sum(val) FROM f WHERE grp = %s AND val > %s', [(3, 990000), (4, 500000), (3, 990000)]),
    ('SELECT id, val FROM f WHERE id = %s', [(1,), (4242,), (199999,), (0,), (70000,), (1,)]),
    ('SELECT id, grp, name FROM f WHERE id = %s', [(4242,), (5,), (4242,)]),
    ('SELECT id, val FROM f WHERE val < %s ORDER BY id', [(1500,), (40,), (1500,)]),
    ('SELECT id, val FROM f WHERE grp = %s ORDER BY val DESC, id LIMIT 10', [(3,), (7,), (3,)]),
    ('SELECT id, val FROM f WHERE grp = %s AND val < %s ORDER BY id', [(3, 3000), (8, 900), (3, 3000)]),
    ('SELECT count(*) FROM d WHERE EXISTS (SELECT 1 FROM f WHERE f.k = d.id AND f.val > %s)', [(900000,), (999000,), (900000,)]),
    ('SELECT d.x, count(*) FROM f JOIN d ON d.id = f.k WHERE f.grp = %s GROUP BY d.x ORDER BY d.x', [(1,), (6,), (1,)]),
    ('SELECT count(*) FROM f WHERE val > (SELECT max(val) FROM f WHERE grp = %s) - 5000', [(3,), (4,), (3,), (9,)]),
    ('SELECT count(*) FROM f WHERE grp = %s AND val > (SELECT avg(val) FROM f WHERE grp = %s)', [(1, 1), (1, 2), (2, 1), (1, 1)]),
    ('SELECT id, val FROM f WHERE id = (SELECT min(id) FROM f WHERE grp = %s AND val > %s)', [(3, 990000), (5, 10), (3, 990000)]),
    ('SELECT DISTINCT grp FROM f WHERE val > %s ORDER BY grp', [(999000,), (999990,), (999000,)]),
    ('SELECT id, val FROM f WHERE grp = %s ORDER BY val DESC, id LIMIT 5 OFFSET %s', [(3, 0), (3, 2), (7, 1), (3, 0)]),
    # dbMeter's filter and PK shapes (no ORDER BY: compared as bags).
    ('SELECT id, val FROM f WHERE grp = %s AND val > 990000', [(g,) for g in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 3)]),
    ('SELECT id, grp, val, name FROM f WHERE id = %s', [(1,), (4242,), (199999,), (0,), (70000,), (900002,), (1,)]),
]

WRITES = [
    'UPDATE f SET val = val + 1, grp = (grp + 1) % 10 WHERE id % 1000 = 7',
    'DELETE FROM f WHERE id % 5000 = 11',
    "INSERT INTO f VALUES (900001, 17, 3, 999999, 'new-1'), (900002, 17, 1, 150000, 'new-2'), (900003, 4999, 5, 0, 'new-3')",
    'UPDATE d SET x = 7 WHERE id IN (3, 4, 5)',
    'UPDATE f SET val = 1000002 WHERE id = 4242',
]


def fact_row(i):
    return (i, ((i * 7919 + 13) % 1000003) % DIM_ROWS + 1, i % 10, ((i * 1103515245 + 12345) % 2147483647) % 1000003, f'row-{i}')


def connect(target, autocommit=True):
    host, rest = target.split(':', 1)
    port, database = rest.split('/', 1)
    return psycopg.connect(host=host, port=int(port), dbname=database, user='postgres', autocommit=autocommit, prepare_threshold=2)


def load(target, rows):
    with connect(target) as c:
        # Fresh servers: f takes the first table slot, d the second.
        c.execute(FACT)
        c.execute(DIM)
        for low in range(1, rows + 1, 50):
            values = ','.join("(%d,%d,%d,%d,'%s')" % fact_row(i) for i in range(low, min(rows, low + 49) + 1))
            c.execute('INSERT INTO f VALUES ' + values)
        for low in range(1, DIM_ROWS + 1, 50):
            values = ','.join("(%d,%d,'label-%d')" % (i, i % 100, i) for i in range(low, min(DIM_ROWS, low + 49) + 1))
            c.execute('INSERT INTO d VALUES ' + values)


def simple(c, sql):
    result = c.pgconn.exec_(sql.encode())
    if result.status not in (psycopg.pq.ExecStatus.TUPLES_OK, psycopg.pq.ExecStatus.COMMAND_OK):
        raise RuntimeError(result.error_message.decode(errors='replace').strip())
    return [tuple(None if result.get_value(r, col) is None else result.get_value(r, col).decode() for col in range(result.nfields))
            for r in range(result.ntuples)]


def text(rows):
    return [tuple(None if v is None else str(v) for v in row) for row in rows]


class Check:
    def __init__(self):
        self.count = 0
        self.failures = []
        self.lock = threading.Lock()

    def same(self, what, got, expected, detail=''):
        with self.lock:
            self.count += 1
            if got != expected:
                self.failures.append(what)
                print(f'FAIL {what[:400]}\n  ramsql   {str(got)[:400]} {detail}\n  postgres {str(expected)[:400]}', flush=True)

    def true(self, what, ok, detail=''):
        with self.lock:
            self.count += 1
            if not ok:
                self.failures.append(what)
                print(f'FAIL {what[:400]}\n  {detail}', flush=True)


def answers(target, check=None, expected=None, tag=''):
    """Every statement in every mode on one engine; returns {key: rows}."""
    out = {}

    def record(key, action, block=None):
        detail = ''
        try:
            value = action()
            if 'ORDER BY' not in key:
                value = sorted(value, key=repr)
        except Exception as error:
            # An error is a result too; the engines word theirs differently.
            value, detail = 'ERROR', type(error).__name__ + ': ' + (str(error).splitlines() or [''])[0][:200]
            if block is not None:
                block.rollback()
        out[key] = value
        if check is not None:
            check.same(f'{tag}{key}', value, expected.get(key), detail)

    with connect(target) as c:
        for n, sql in enumerate(STATEMENTS):
            for repeat in range(2):
                record(f's{n}.simple{repeat}: {sql}', lambda: simple(c, sql))
            for repeat in range(3):
                record(f's{n}.extended{repeat}: {sql}', lambda: text(c.execute(sql).fetchall()))
        for n, (sql, sets) in enumerate(PARAMETERIZED):
            for i, arguments in enumerate(sets):
                record(f'p{n}.{i}{arguments}: {sql}', lambda: text(c.execute(sql, arguments, prepare=True).fetchall()))
    for level in ('READ COMMITTED', 'REPEATABLE READ'):
        with connect(target, autocommit=False) as c:
            c.isolation_level = psycopg.IsolationLevel.READ_COMMITTED if level == 'READ COMMITTED' else psycopg.IsolationLevel.REPEATABLE_READ
            for n, sql in enumerate(STATEMENTS):
                record(f's{n}.block {level}: {sql}', lambda: text(c.execute(sql).fetchall()), c)
            for n, (sql, sets) in enumerate(PARAMETERIZED):
                record(f'p{n}.block {level}: {sql}', lambda: text(c.execute(sql, sets[0], prepare=True).fetchall()), c)
            c.commit()
    return out


def snapshot_block(target, writes):
    """A REPEATABLE READ block reads, another connection commits, the block reads again."""
    out = {}
    probes = [STATEMENTS[0], STATEMENTS[4], STATEMENTS[14], STATEMENTS[20], STATEMENTS[27], STATEMENTS[30], STATEMENTS[40], STATEMENTS[13]]
    with connect(target, autocommit=False) as reader, connect(target, autocommit=False) as committed, connect(target) as writer:
        reader.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        committed.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        for n, sql in enumerate(probes):
            out[f'rr.before{n}: {sql}'] = text(reader.execute(sql).fetchall())
            out[f'rc.before{n}: {sql}'] = text(committed.execute(sql).fetchall())
        for sql in writes:
            writer.execute(sql)
        for n, sql in enumerate(probes):
            out[f'rr.after{n}: {sql}'] = text(reader.execute(sql).fetchall())
            out[f'rc.after{n}: {sql}'] = text(committed.execute(sql).fetchall())
            if out[f'rr.after{n}: {sql}'] != out[f'rr.before{n}: {sql}']:
                out[f'rr.stable{n}: {sql}'] = 'CHANGED'
        reader.commit()
        committed.commit()
        for n, sql in enumerate(probes):
            out[f'rr.next{n}: {sql}'] = text(reader.execute(sql).fetchall())
        reader.commit()
    return out


FIELDS = (psycopg.pq.DiagnosticField.SQLSTATE, psycopg.pq.DiagnosticField.MESSAGE_PRIMARY, psycopg.pq.DiagnosticField.MESSAGE_DETAIL,
          psycopg.pq.DiagnosticField.MESSAGE_HINT, psycopg.pq.DiagnosticField.STATEMENT_POSITION)


def simple_failure(c, sql):
    """(SQLSTATE, message, DETAIL, HINT, position) of a simple Query, None when it ran."""
    result = c.pgconn.exec_(sql.encode())
    if result.status in (psycopg.pq.ExecStatus.TUPLES_OK, psycopg.pq.ExecStatus.COMMAND_OK):
        return None
    return tuple(None if result.error_field(f) is None else result.error_field(f).decode(errors='replace') for f in FIELDS)


def extended_failure(c, sql):
    try:
        c.execute(sql).fetchall()
        return None
    except psycopg.Error as error:
        d = error.diag
        return (d.sqlstate, d.message_primary, d.message_detail, d.message_hint, d.statement_position)


def in_written_block(c, failure, sql):
    """The statement on the exclusive lane: a block that has written keeps its transaction slot."""
    for step in ('BEGIN', 'UPDATE d SET x = x WHERE id = 1'):
        refused = simple_failure(c, step)
        if refused is not None:
            raise RuntimeError(f'{step} failed: {refused}')
    try:
        return failure(c, sql)
    finally:
        c.pgconn.exec_(b'ROLLBACK')


def lane_errors(ramsql, postgres, check):
    """Every failing statement says the same on a read worker and on the exclusive lane."""
    with connect(postgres) as reference, connect(ramsql) as worker, connect(ramsql) as exclusive:
        for sql, option in ERRORS:
            seen = {
                'worker simple': simple_failure(worker, sql),
                'worker extended 1': extended_failure(worker, sql),
                'worker extended 2': extended_failure(worker, sql),
                'worker extended 3': extended_failure(worker, sql),
                'exclusive simple': in_written_block(exclusive, simple_failure, sql),
                'exclusive extended': in_written_block(exclusive, extended_failure, sql),
            }
            first = seen['worker simple']
            listing = '\n  '.join(f'{path}: {value}' for path, value in seen.items())
            check.true(f'lanes fail: {sql}', all(value is not None for value in seen.values()), listing)
            check.true(f'lanes agree: {sql}', all(value == first for value in seen.values()), listing)
            if option is not None:
                check.true(f'refusal names {option}: {sql}',
                           all(value is not None and option in (value[1] or '') for value in seen.values()), listing)
            there = simple_failure(reference, sql)
            print(f'ERROR {sql[:110]}\n  ramsql   {first}\n  postgres {there[:2] if there else "runs"}', flush=True)


SLOW = 'SELECT count(*) FROM f a, f b WHERE a.val + b.val < 0'
ENDING_LANES = {
    'autocommit': (),
    'block that has written': ('BEGIN', 'UPDATE d SET x = x WHERE id = 1'),
    'block that has only read': ('BEGIN', 'SELECT count(*) FROM d'),
}


def ending(target, lane, cause, failure):
    """(SQLSTATE, message) a statement that never finishes ends with, on one lane of one engine."""
    with connect(target) as c:
        # The timer under test, or a far one so that a lost cancel request fails the check instead of hanging it.
        simple_failure(c, 'SET statement_timeout = 200' if cause == 'timeout' else 'SET statement_timeout = 30000')
        for step in ENDING_LANES[lane]:
            refused = simple_failure(c, step)
            if refused is not None:
                raise RuntimeError(f'{step} failed: {refused}')
        timer = threading.Timer(0.4, c.cancel) if cause == 'cancel' else None
        if timer:
            timer.start()
        try:
            found = failure(c, SLOW)
        finally:
            if timer:
                timer.join()
            c.pgconn.exec_(b'ROLLBACK')
        return None if found is None else tuple(found[:2])


def endings(ramsql, postgres, check):
    """A statement ended by its timer or by a cancel request: the same on every RAMSQL lane, and what PostgreSQL says.

    In autocommit the statement runs on a read worker, inside a block that
    has written on the exclusive lane, inside a block that has only read on
    a read worker at the block's snapshot (a lazy block).
    """
    for cause in ('timeout', 'cancel'):
        for name, failure in (('simple', simple_failure), ('extended', extended_failure)):
            seen = {lane: ending(ramsql, lane, cause, failure) for lane in ENDING_LANES}
            there = {lane: ending(postgres, lane, cause, failure) for lane in ENDING_LANES}
            listing = '\n  '.join(f'{lane}: ramsql {seen[lane]} postgres {there[lane]}' for lane in ENDING_LANES)
            check.true(f'ending by {cause}, {name}: every lane as PostgreSQL',
                       all(seen[lane] is not None and seen[lane] == there[lane] for lane in ENDING_LANES), listing)
            check.true(f'ending by {cause}, {name}: lanes agree', len(set(seen.values())) == 1, listing)
            print(f'ENDING {cause} {name}\n  {listing}', flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--ramsql', required=True)
    p.add_argument('--postgres', required=True)
    p.add_argument('--rows', type=int, default=200000)
    p.add_argument('--only', choices=('errors', 'chains'), help='load, then run one section (exploration)')
    a = p.parse_args()
    for target in (a.postgres, a.ramsql):
        load(target, a.rows)
    check = Check()
    if a.only == 'errors':
        lane_errors(a.ramsql, a.postgres, check)
        endings(a.ramsql, a.postgres, check)
        print(f'{check.count} comparisons, {len(check.failures)} failures')
        return 1 if check.failures else 0
    if a.only == 'chains':
        with connect(a.postgres) as reference, connect(a.ramsql) as c:
            for sql in chains():
                expected = simple(reference, sql)
                try:
                    got = simple(c, sql)
                except RuntimeError as error:
                    got = f'ERROR {error}'
                check.same(f'chain ({len(sql)} bytes): {sql[:80]}', got, expected)
                print(f'chain {len(sql)} bytes: postgres {str(expected)[:120]}', flush=True)
        print(f'{check.count} comparisons, {len(check.failures)} failures')
        return 1 if check.failures else 0
    expected = answers(a.postgres)
    errors = sorted(k for k, v in expected.items() if v == 'ERROR')
    if errors:
        print('PostgreSQL rejected:', *errors, sep='\n  ')
        return 2
    answers(a.ramsql, check, expected, 'alone ')
    threads = [threading.Thread(target=answers, args=(a.ramsql, check, expected, f'concurrent{i} ')) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    reference = snapshot_block(a.postgres, WRITES)
    got = snapshot_block(a.ramsql, WRITES)
    for key in sorted(set(reference) | set(got)):
        check.same('snapshot ' + key, got.get(key), reference.get(key))
    expected = answers(a.postgres)
    answers(a.ramsql, check, expected, 'after writes ')
    lane_errors(a.ramsql, a.postgres, check)
    endings(a.ramsql, a.postgres, check)
    print(f'{check.count} comparisons, {len(check.failures)} failures')
    return 1 if check.failures else 0


if __name__ == '__main__':
    sys.exit(main())
