"""Statement writers beside detached readers: correctness, not speed.

A statement writer holds only the writer mutex; detached readers keep
reading while it creates versions, marks deletions and inserts index keys.
Everything else (publication, undo, reclamation, index deletes, table
growth and compaction, DDL) drains the readers first. This test runs
writers that do all of those while readers check snapshots that would break
if a reader ever saw a half-done change:

- `stable`: writers move amounts between rows (some transactions roll back,
  some fail on a duplicate key); every read sees SUM = 200 * 1000 and every
  prepared key lookup finds its row;
- `churn`: writers insert a pair of rows in one transaction and delete a
  pair in another, with a small version budget so reclamation, row-slot
  reuse and compaction run constantly; every read sees each pair whole
  (an even count, no pair with one row);
- `side`: a DDL writer replaces its rows (TRUNCATE + INSERT in one
  transaction) and creates and drops an index on `churn`; readers always
  see 50 rows in `side`.

Readers run autocommit and inside transaction blocks (lazy blocks), simple
and prepared. Any wrong result, unexpected error or server exit fails.

    python tools/test_statement_writers.py --binary sig-out/bin/ramsql --seconds 20
"""
import argparse
import json
import multiprocessing
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.sig-cache/client-deps'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mixed_concurrency import serve  # noqa: E402

STABLE = 200
OPENING = 1000
SIDE = 50
RETRY = {'40001', '40P01', '55P03'}


def key(pair, half):
    """Sparse keys: lookups probe the primary-key hash (no dense shortcut)."""
    return (pair * 1000003 + half * 7919) % (1 << 40)


def probe_process(conn, seconds, pairs, identity, out):
    """A tight lookup loop in its own process: both halves of a pair by
    primary key, in one statement (one snapshot): 0 or 2 rows, never one."""
    import psycopg
    rng = random.Random(5000 + identity)
    stop = time.monotonic() + seconds
    done = bad = 0
    first = ''
    with psycopg.connect(**conn, autocommit=True) as db:
        while time.monotonic() < stop:
            high = pairs.value
            if high == 0: time.sleep(0.01); continue
            # Mostly the newest pairs: the ones being inserted, undone and deleted.
            sample = max(0, high - 1 - int(rng.expovariate(0.02)))
            rows = db.execute('SELECT pair FROM churn WHERE id IN (%s, %s)', (key(sample, 0), key(sample, 1)), prepare=True).fetchall()
            done += 1
            if len(rows) not in (0, 2) or any(p != sample for p, in rows):
                bad += 1
                first = first or f'probe {identity}: pair {sample} -> {rows}'
    out.put((done, bad, first))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    parser.add_argument('--seconds', type=float, default=20)
    parser.add_argument('--writers', type=int, default=4)
    parser.add_argument('--readers', type=int, default=8)
    parser.add_argument('--workers', default='4')
    parser.add_argument('--probe-processes', type=int, default=4, help='tight primary-key probe loops, one process each')
    args = parser.parse_args()
    import psycopg
    binary = args.binary.resolve(strict=True)
    failures = []
    counts = {'transfers': 0, 'rollbacks': 0, 'duplicate_errors': 0, 'pairs_in': 0, 'pairs_out': 0, 'ddl': 0, 'reads': 0}
    lock = threading.Lock()

    def fail(message):
        with lock:
            if len(failures) < 20: failures.append(message)

    def bump(name, n=1):
        with lock: counts[name] += n

    with tempfile.TemporaryDirectory() as work:
        # A small version budget keeps reclamation, slot reuse and
        # compaction running under the readers.
        options = ['--workers', args.workers, '--rows', '1024', '--versions', '2048', '--max-clients', '32']
        with serve(binary, Path(work) / 'writers.wal', options, create=True) as (conn, process):
            with psycopg.connect(**conn, autocommit=True) as db:
                db.execute('CREATE TABLE stable(id INT PRIMARY KEY, v BIGINT NOT NULL)')
                db.execute('INSERT INTO stable VALUES ' + ','.join(f'({i},{OPENING})' for i in range(STABLE)))
                db.execute('CREATE TABLE churn(id BIGINT PRIMARY KEY, pair BIGINT NOT NULL, v INT NOT NULL)')
                db.execute('CREATE INDEX churn_pair ON churn(pair)')
                db.execute('CREATE TABLE side(id INT PRIMARY KEY, v INT NOT NULL)')
                db.execute('INSERT INTO side VALUES ' + ','.join(f'({i},{i})' for i in range(SIDE)))
            stop = time.monotonic() + args.seconds
            next_pair = [0]
            shared_pairs = multiprocessing.Value('q', 0, lock=False)
            results = multiprocessing.Queue()
            probes = [multiprocessing.Process(target=probe_process, args=(conn, args.seconds, shared_pairs, i, results)) for i in range(args.probe_processes)]
            for probe in probes: probe.start()
            live_pairs = []

            def writer(identity):
                rng = random.Random(identity)
                with psycopg.connect(**conn) as db:
                    while time.monotonic() < stop and not failures:
                        choice = rng.random()
                        try:
                            if choice < 0.45:
                                a, b = rng.sample(range(STABLE), 2)
                                amount = rng.randint(1, 50)
                                db.execute('UPDATE stable SET v = v - %s WHERE id = %s', (amount, a), prepare=True)
                                db.execute('UPDATE stable SET v = v + %s WHERE id = %s', (amount, b), prepare=True)
                                if rng.random() < 0.15:
                                    db.rollback(); bump('rollbacks')
                                else:
                                    db.commit(); bump('transfers')
                            elif choice < 0.55:
                                # A failing statement inside a transaction
                                # that already wrote: the block aborts whole.
                                a = rng.randrange(STABLE)
                                db.execute('UPDATE stable SET v = v - 5 WHERE id = %s', (a,), prepare=True)
                                try:
                                    db.execute('INSERT INTO stable VALUES (%s, 1)', (rng.randrange(STABLE),))
                                    fail('duplicate key insert succeeded')
                                except psycopg.errors.UniqueViolation:
                                    bump('duplicate_errors')
                                db.rollback()
                            elif choice < 0.65:
                                # Inserted keys undone: index deletes in undo.
                                with lock:
                                    pair = next_pair[0]; next_pair[0] += 1; shared_pairs.value = next_pair[0]
                                db.execute('INSERT INTO churn VALUES (%s, %s, 1), (%s, %s, 2)', (key(pair, 0), pair, key(pair, 1), pair), prepare=True)
                                db.rollback(); bump('rollbacks')
                            elif choice < 0.82 or not live_pairs:
                                with lock:
                                    pair = next_pair[0]; next_pair[0] += 1; shared_pairs.value = next_pair[0]
                                db.execute('INSERT INTO churn VALUES (%s, %s, 1), (%s, %s, 2)', (key(pair, 0), pair, key(pair, 1), pair), prepare=True)
                                db.commit(); bump('pairs_in')
                                with lock: live_pairs.append(pair)
                            else:
                                with lock:
                                    pair = live_pairs.pop(rng.randrange(len(live_pairs))) if live_pairs else None
                                if pair is None: continue
                                gone = db.execute('DELETE FROM churn WHERE pair = %s', (pair,), prepare=True).rowcount
                                db.commit(); bump('pairs_out')
                                if gone != 2: fail(f'pair {pair}: deleted {gone} rows')
                        except psycopg.Error as error:
                            db.rollback()
                            if getattr(error, 'sqlstate', None) not in RETRY: fail(f'writer {identity}: {error!r}')

            def ddl():
                rng = random.Random(99)
                with psycopg.connect(**conn) as db:
                    indexed = False
                    while time.monotonic() < stop and not failures:
                        try:
                            db.execute('TRUNCATE side')
                            base = rng.randrange(1000)
                            db.execute('INSERT INTO side VALUES ' + ','.join(f'({i},{base + i})' for i in range(SIDE)))
                            db.commit()
                            db.execute('DROP INDEX churn_v' if indexed else 'CREATE INDEX churn_v ON churn(v)')
                            db.commit(); indexed = not indexed
                            bump('ddl')
                        except psycopg.Error as error:
                            db.rollback()
                            if getattr(error, 'sqlstate', None) not in RETRY: fail(f'ddl: {error!r}')
                        time.sleep(0.02)

            def reader(identity):
                rng = random.Random(1000 + identity)
                in_block = identity % 2 == 1
                with psycopg.connect(**conn, autocommit=not in_block) as db:
                    while time.monotonic() < stop and not failures:
                        try:
                            total, rows = db.execute('SELECT SUM(v), COUNT(*) FROM stable').fetchone()
                            if (total, rows) != (STABLE * OPENING, STABLE): fail(f'stable sum/count {total}/{rows}')
                            row = rng.randrange(STABLE)
                            found = db.execute('SELECT v FROM stable WHERE id = %s', (row,), prepare=True).fetchone()
                            if found is None: fail(f'stable key {row} missing')
                            churn, = db.execute('SELECT COUNT(*) FROM churn').fetchone()
                            if churn % 2: fail(f'churn count {churn} is odd')
                            broken = db.execute('SELECT pair, COUNT(*) FROM churn GROUP BY pair HAVING COUNT(*) <> 2').fetchall()
                            if broken: fail(f'split pairs {broken[:3]}')
                            with lock: sample = live_pairs[rng.randrange(len(live_pairs))] if live_pairs else None
                            if sample is not None:
                                n, = db.execute('SELECT COUNT(*) FROM churn WHERE pair = %s', (sample,), prepare=True).fetchone()
                                if n not in (0, 2): fail(f'pair {sample} has {n} rows')
                                # Both halves by primary key in one statement
                                # (one snapshot): both or neither, never another pair's.
                                for _ in range(4):
                                    pairs = db.execute('SELECT pair FROM churn WHERE id IN (%s, %s)', (key(sample, 0), key(sample, 1)), prepare=True).fetchall()
                                    if len(pairs) not in (0, 2) or any(p != sample for p, in pairs): fail(f'pair {sample}: halves {pairs}')
                                    one = db.execute('SELECT pair FROM churn WHERE id = %s', (key(sample, rng.randrange(2)),), prepare=True).fetchone()
                                    if one is not None and one[0] != sample: fail(f'pair {sample}: wrong row {one}')
                                    sample = rng.randrange(next_pair[0] or 1)
                            side, = db.execute('SELECT COUNT(*) FROM side').fetchone()
                            if side != SIDE: fail(f'side has {side} rows')
                            if in_block: db.commit()
                            bump('reads')
                        except psycopg.Error as error:
                            if in_block: db.rollback()
                            if getattr(error, 'sqlstate', None) not in RETRY: fail(f'reader {identity}: {error!r}')

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(args.writers)]
            threads.append(threading.Thread(target=ddl))
            threads += [threading.Thread(target=reader, args=(i,)) for i in range(args.readers)]
            def guarded(target, *a):
                def run():
                    try: target(*a)
                    except Exception as error: fail(f'{target.__name__}: {error!r}')
                return run
            threads = [threading.Thread(target=guarded(t._target, *t._args)) for t in threads]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            for probe in probes:
                done, bad, first = results.get(timeout=60)
                counts['probes'] = counts.get('probes', 0) + done
                if bad: fail(f'{bad} torn pair lookups; {first}')
            for probe in probes: probe.join(30)
            if process.poll() is not None: fail(f'server exited with {process.returncode}')
            with psycopg.connect(**conn, autocommit=True) as db:
                total, rows = db.execute('SELECT SUM(v), COUNT(*) FROM stable').fetchone()
                churn, = db.execute('SELECT COUNT(*) FROM churn').fetchone()
                if (total, rows) != (STABLE * OPENING, STABLE): fail(f'final stable {total}/{rows}')
                if churn != 2 * len(live_pairs): fail(f'final churn {churn} rows, {len(live_pairs)} live pairs')
    if failures:
        print(json.dumps(dict(suite='statement-writers', passed=False, failures=failures, **counts)))
        sys.exit(1)
    if counts['reads'] < 100 or counts['transfers'] < 100 or counts['pairs_out'] < 20 or counts['ddl'] < 5:
        print(json.dumps(dict(suite='statement-writers', passed=False, failures=['too little work to be a test'], **counts)))
        sys.exit(1)
    print(json.dumps(dict(suite='statement-writers', passed=True, **counts)))


if __name__ == '__main__':
    main()
