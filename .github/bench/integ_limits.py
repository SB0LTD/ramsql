"""Statements at the new -Dsubqueries / -Dctes / -Dexpr-nodes defaults on worker stacks (integration lane, diagnostic).

Runs statements with up to 256 query blocks, 64 WITH queries and long
expression lists on the parallel read lane (workers 4: 4 MiB worker stacks
in optimized builds) and on the exclusive lane (a transaction block that
has written), and checks their answers; one block past each limit must be
54001. usage: python big_statements.py <ramsql binary> [workers]
"""
import subprocess
import sys
import time

import psycopg

PORT = 55641


def blocks_statement(n):
    """A statement of n query blocks: the statement, a derived table, and
    UNION ALL branches that each read a few scalar subqueries (parser
    nesting, -Dexpr-depth, bounds one expression to about 64 operands, so
    the blocks are spread over branches). Returns (sql, expected)."""
    left = n - 2                      # the statement and the derived table
    branches, expected = [], 0
    i = 0
    while left > 0:
        subqueries = min(4, left - 1)  # one block for the branch itself
        terms = []
        for _ in range(subqueries):
            i += 1
            terms.append(f'(SELECT count(*) FROM t WHERE id > {i})')
            expected += 300 - i
        branches.append('SELECT ' + (' + '.join(terms) if terms else '0') + ' AS v')
        left -= 1 + subqueries
    return 'SELECT sum(v) FROM (' + ' UNION ALL '.join(branches) + ') u', expected


def chain_statement(n):
    """n - 1 scalar subqueries compared in one AND chain: n blocks, one expression."""
    conjuncts = ' AND '.join(f'id <> (SELECT max(id) + {i} FROM t WHERE id < {i + 2})' for i in range(1, n))
    return f'SELECT count(*) FROM t WHERE {conjuncts}'


def union_statement(branches):
    return 'SELECT sum(v) FROM (' + ' UNION ALL '.join(f'SELECT {i} AS v' for i in range(1, branches + 1)) + ') u'


def cte_statement(n):
    ctes = ', '.join(f'c{i} AS (SELECT {i} AS x)' for i in range(1, n + 1))
    total = ' + '.join(f'(SELECT x FROM c{i})' for i in range(1, n + 1))
    return f'WITH {ctes} SELECT {total}'


def nested_statement(depth):
    sql = 'SELECT count(*) FROM t'
    for _ in range(depth):
        sql = f'SELECT ({sql})'
    return sql


def in_list_statement(values):
    return 'SELECT count(*) FROM t WHERE val IN (' + ','.join(str(1000000 + i) for i in range(values)) + ') OR id = 7'


def main():
    binary = sys.argv[1]
    workers = sys.argv[2] if len(sys.argv) > 2 else '4'
    server = subprocess.Popen([binary, '--serve', '--memory', '--insecure-local', '--port', str(PORT), '--workers', workers,
                               '--max-clients', '8', '--result-rows', '512'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    failures = 0
    try:
        for _ in range(100):
            try:
                c = psycopg.connect(host='127.0.0.1', port=PORT, dbname='ramsql', user='postgres', autocommit=True)
                break
            except psycopg.OperationalError:
                time.sleep(.1)
        c.execute('CREATE TABLE t(id INT PRIMARY KEY, val INT NOT NULL)')
        c.execute('INSERT INTO t VALUES ' + ','.join(f'({i},{i * 3})' for i in range(1, 301)))
        cases = [
            ('128 query blocks', *blocks_statement(128)),
            ('60 scalar subqueries in one AND chain (61 blocks)', chain_statement(61), 300 - 60),
            ('120 UNION ALL branches', union_statement(120), 120 * 121 // 2),
            ('64 WITH queries read by 64 scalar subqueries', cte_statement(64), 64 * 65 // 2),
            ('scalar subqueries nested 30 deep', nested_statement(30), 300),
            ('IN list of 6,000 constants', in_list_statement(6000), 1),
        ]
        refused = [
            ('65 WITH queries', cte_statement(65)),
        ]
        # The largest statement of this shape the server takes: the engine
        # counts a set-operation branch as more than one block, so find the
        # edge instead of assuming it, then run that statement on both lanes
        # and require the next one to be refused with the block message.
        edge = 0
        for n in range(300, 2, -1):
            try:
                c.execute(blocks_statement(n)[0]).fetchone()
                edge = n
                break
            except psycopg.Error as error:
                if error.sqlstate != '54001' or 'query blocks' not in str(error):
                    print('FAIL unexpected refusal at', n, error.sqlstate, str(error).splitlines()[0][:120]); failures += 1
                    break
        print(f'largest accepted statement of the UNION shape: {edge} written blocks as this script counts them', flush=True)
        if edge:
            cases.insert(0, (f'the largest accepted statement ({edge} by this count; 256 blocks for the server)', *blocks_statement(edge)))
            refused.insert(0, ('one block more', blocks_statement(edge + 1)[0]))
        for lane in ('read lane', 'exclusive lane'):
            if lane == 'exclusive lane':
                c.execute('BEGIN')
                c.execute('INSERT INTO t VALUES (100000, 1)')
                c.execute('DELETE FROM t WHERE id = 100000')
            for name, sql, expected in cases:
                started = time.perf_counter()
                try:
                    got = c.execute(sql).fetchone()[0]
                except Exception as error:
                    got = 'ERROR ' + str(error).splitlines()[0][:160]
                    if lane == 'exclusive lane':
                        c.execute('ROLLBACK'); c.execute('BEGIN')
                ok = got == expected
                failures += not ok
                print(f"{'ok  ' if ok else 'FAIL'} {lane}: {name}: {got} (expected {expected}), {len(sql)} bytes, {(time.perf_counter() - started) * 1000:.1f} ms", flush=True)
            for name, sql in refused:
                try:
                    c.execute(sql).fetchone()
                    state = 'accepted'
                except psycopg.Error as error:
                    state = error.sqlstate
                    if lane == 'exclusive lane':
                        c.execute('ROLLBACK'); c.execute('BEGIN')
                ok = state == '54001'
                failures += not ok
                print(f"{'ok  ' if ok else 'FAIL'} {lane}: {name}: SQLSTATE {state} (expected 54001)", flush=True)
            if lane == 'exclusive lane':
                c.execute('COMMIT')
        print('server alive:', server.poll() is None)
        failures += server.poll() is not None
        c.close()
    finally:
        server.terminate()
        try:
            out = server.communicate(timeout=20)[0].decode(errors='replace')
        except subprocess.TimeoutExpired:
            server.kill(); out = ''
        if failures:
            print(out[-1500:])
    print('failures', failures)
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
