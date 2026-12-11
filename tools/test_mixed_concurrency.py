"""Mixed read/write concurrency on a durable server: correctness, not speed.

Writers move money between accounts in explicit transactions (two UPDATEs
and a ledger INSERT, committed together; retried on 40001/40P01) while
readers run simple and prepared reads, joins and aggregates. Every read must
see a consistent snapshot:

- the balances always sum to the opening total;
- every account balance equals its opening balance plus the ledger rows that
  name it (checked inside one statement, so it is one snapshot);
- a reader never sees the ledger shrink.

Then single-row writers (autocommit prepared UPDATE and INSERT, and short
UPDATE + INSERT transactions) run against counter tables while readers keep
running the same reads plus counter checks: the write rate must reach
--min-writes-per-second (readers must not hold writers back; one pipelined
statement waits for in-flight reads once), every counter must equal the
increments its writers saw commit, and readers never see a counter total or
the event table shrink.

After the run, a stopped restart (SIGTERM; on Windows a kill) and a killed
(crash) restart after one more commit must both
replay the same totals and ledger, and the ledger must hold exactly the
transfers the writers saw commit. Throughput figures are printed for
context only; they are not performance claims.

    python tools/test_mixed_concurrency.py --binary sig-out/bin/ramsql.exe --seconds 20
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time

from contextlib import contextmanager
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '.sig-cache/client-deps'))

@contextmanager
def serve(binary, wal, options, create=False):
    """A durable server this test can also kill (crash) instead of stopping."""
    command = [str(binary), '--serve', '--port', '0', '--insecure-local', '--data', str(wal),
               *(['--create-data'] if create else []), *options]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    errors = []
    threading.Thread(target=lambda: errors.extend(process.stderr), daemon=True).start()
    try:
        port = None
        for line in process.stdout:
            match = re.fullmatch(r'RAMSQL postgres 127\.0\.0\.1:(\d+)\s*', line)
            if match:
                port = int(match[1]); break
        if port is None:
            raise RuntimeError(f'RAMSQL exited before startup ({process.wait(10)}): ' + ''.join(errors[-20:]))
        threading.Thread(target=lambda: [None for _ in process.stdout], daemon=True).start()
        yield dict(host='127.0.0.1', port=port, user='postgres', dbname='ramsql', sslmode='disable', connect_timeout=5), process
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.wait(10)
            except subprocess.TimeoutExpired: process.kill(); process.wait(10)


ACCOUNTS = 256
OPENING = 1000
RETRY = {'40001', '40P01'}
COUNTERS = 64
# Inserted events stay within a default table's row slots; once they are
# spent, writers only update counters.
EVENTS = 2048


def seed(psycopg, conn):
    with psycopg.connect(**conn, autocommit=True) as db:
        db.execute('CREATE TABLE accounts(id INT PRIMARY KEY, branch INT NOT NULL, balance BIGINT NOT NULL)')
        db.execute('CREATE TABLE ledger(id BIGINT PRIMARY KEY, source INT NOT NULL, target INT NOT NULL, amount BIGINT NOT NULL, writer INT NOT NULL)')
        db.execute('CREATE INDEX ledger_source ON ledger(source)')
        for start in range(0, ACCOUNTS, 64):
            db.execute('INSERT INTO accounts VALUES ' + ','.join(f'({i},{i % 8},{OPENING})' for i in range(start, start + 64)))


def snapshot_checks(db):
    """Run the invariants, each in one statement; returns the ledger size."""
    total, = db.execute('SELECT SUM(balance) FROM accounts').fetchone()
    assert total == ACCOUNTS * OPENING, f'balances sum to {total}'
    drift, = db.execute(
        'SELECT COUNT(*) FROM accounts a WHERE a.balance <> %s'
        ' - COALESCE((SELECT SUM(amount) FROM ledger l WHERE l.source = a.id), 0)'
        ' + COALESCE((SELECT SUM(amount) FROM ledger l WHERE l.target = a.id), 0)', (OPENING,)).fetchone()
    assert drift == 0, f'{drift} accounts disagree with the ledger in one snapshot'
    rows, = db.execute('SELECT COUNT(*) FROM ledger').fetchone()
    return rows


def single_row_phase(psycopg, conn, seconds, writers, readers):
    """Autocommit single-row writes under concurrent readers. Returns the
    counters and events the writers saw commit, and the measured rates."""
    with psycopg.connect(**conn, autocommit=True) as db:
        db.execute('CREATE TABLE counters(id INT PRIMARY KEY, n BIGINT NOT NULL)')
        db.execute('CREATE TABLE events(id BIGINT PRIMARY KEY, writer INT NOT NULL, counter INT NOT NULL)')
        db.execute('INSERT INTO counters VALUES ' + ','.join(f'({i},0)' for i in range(COUNTERS)))
    counts = {}
    events = set()
    latencies = []
    stats = dict(writes=0, reads=0, events=EVENTS)
    lock = threading.Lock()
    stop = time.monotonic() + seconds

    def writer(identity):
        rng = random.Random(500 + identity)
        local_counts, local_events, local_latency = {}, set(), []
        sequence = 0
        with psycopg.connect(**conn, autocommit=True) as db:
            while time.monotonic() < stop:
                counter = rng.randrange(COUNTERS)
                key = identity * 10_000_000 + sequence
                kind = sequence % 3
                if kind != 0:
                    with lock:
                        if stats['events'] > 0: stats['events'] -= 1
                        else: kind = 0
                started = time.monotonic()
                if kind == 0:
                    db.execute('UPDATE counters SET n = n + 1 WHERE id = %s', (counter,), prepare=True)
                    local_counts[counter] = local_counts.get(counter, 0) + 1
                elif kind == 1:
                    db.execute('INSERT INTO events VALUES (%s, %s, %s)', (key, identity, counter), prepare=True)
                    local_events.add(key)
                else:
                    with db.transaction():
                        db.execute('UPDATE counters SET n = n + 1 WHERE id = %s', (counter,), prepare=True)
                        db.execute('INSERT INTO events VALUES (%s, %s, %s)', (key, identity, counter), prepare=True)
                    local_counts[counter] = local_counts.get(counter, 0) + 1
                    local_events.add(key)
                local_latency.append(time.monotonic() - started)
                sequence += 1
        with lock:
            for counter, n in local_counts.items():
                counts[counter] = counts.get(counter, 0) + n
            events.update(local_events)
            latencies.extend(local_latency)
            stats['writes'] += len(local_latency)

    def reader(identity):
        rng = random.Random(2000 + identity)
        total_seen = events_seen = 0
        with psycopg.connect(**conn, autocommit=True, prepare_threshold=0) as db:
            while time.monotonic() < stop:
                choice = rng.randrange(4)
                if choice == 0:
                    snapshot_checks(db)
                elif choice == 1:
                    branches = db.execute('SELECT branch, COUNT(*), SUM(balance) FROM accounts GROUP BY branch ORDER BY branch').fetchall()
                    assert sum(s for _, _, s in branches) == ACCOUNTS * OPENING
                else:
                    total, rows = db.execute('SELECT (SELECT SUM(n) FROM counters), (SELECT COUNT(*) FROM events)').fetchone()
                    assert total >= total_seen and rows >= events_seen, \
                        f'counters went back from {total_seen} to {total} or events from {events_seen} to {rows}'
                    total_seen, events_seen = total, rows
                with lock: stats['reads'] += 1

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=writers + readers) as pool:
        futures = [pool.submit(writer, i) for i in range(writers)] + [pool.submit(reader, i) for i in range(readers)]
        for future in futures: future.result()
    elapsed = time.monotonic() - started
    with psycopg.connect(**conn, autocommit=True) as db:
        stored = dict(db.execute('SELECT id, n FROM counters'))
        stored_events = {key for key, in db.execute('SELECT id FROM events')}
    expected = {i: counts.get(i, 0) for i in range(COUNTERS)}
    assert stored == expected, 'counters differ from the increments the writers saw commit'
    assert stored_events == events, 'events differ from the inserts the writers saw commit'
    latencies.sort()
    return expected, events, dict(single_row_writes=stats['writes'], single_row_reads=stats['reads'],
                                  writes_per_second=round(stats['writes'] / elapsed, 1),
                                  write_p99_ms=round(latencies[int(len(latencies) * .99)] * 1000, 1) if latencies else None)


def check_counters(db, counters, events):
    assert dict(db.execute('SELECT id, n FROM counters')) == counters, 'restart lost counter increments'
    assert {key for key, in db.execute('SELECT id FROM events')} == events, 'restart lost events'


def run(binary, seconds, writers, readers, extra, write_seconds=10, min_rate=0):
    import psycopg
    errors = psycopg.errors
    stats = dict(commits=0, retries=0, reads=0, checks=0)
    committed = {}
    lock = threading.Lock()
    with tempfile.TemporaryDirectory(prefix='ramsql-mixed-') as directory:
        wal = Path(directory) / 'database.wal'
        options = ('--workers', 'auto', '--max-clients', str(writers + readers + 8), *extra)
        with serve(binary, wal, options, create=True) as (conn, _):
            seed(psycopg, conn)
            stop = time.monotonic() + seconds

            def writer(identity):
                rng = random.Random(identity)
                sequence = 0
                with psycopg.connect(**conn, autocommit=True) as db:
                    while time.monotonic() < stop:
                        source, target = rng.sample(range(ACCOUNTS), 2)
                        amount = rng.randint(1, 50)
                        key = identity * 10_000_000 + sequence
                        try:
                            with db.transaction():
                                db.execute('UPDATE accounts SET balance = balance - %s WHERE id = %s', (amount, source))
                                db.execute('UPDATE accounts SET balance = balance + %s WHERE id = %s', (amount, target))
                                db.execute('INSERT INTO ledger VALUES (%s,%s,%s,%s,%s)', (key, source, target, amount, identity))
                        except (errors.SerializationFailure, errors.DeadlockDetected):
                            with lock: stats['retries'] += 1
                            continue
                        sequence += 1
                        with lock:
                            stats['commits'] += 1
                            committed[key] = (source, target, amount)
                return identity

            def reader(identity):
                rng = random.Random(1000 + identity)
                seen = 0
                with psycopg.connect(**conn, autocommit=True, prepare_threshold=0) as db:
                    while time.monotonic() < stop:
                        choice = rng.randrange(4)
                        if choice == 0:
                            rows = snapshot_checks(db)
                            assert rows >= seen, f'ledger shrank from {seen} to {rows}'
                            seen = rows
                            with lock: stats['checks'] += 1
                        elif choice == 1:
                            account = rng.randrange(ACCOUNTS)
                            row = db.execute('SELECT id, branch FROM accounts WHERE id = %s', (account,), prepare=True).fetchone()
                            assert row == (account, account % 8)
                        elif choice == 2:
                            branches = db.execute('SELECT branch, COUNT(*), SUM(balance) FROM accounts GROUP BY branch ORDER BY branch').fetchall()
                            assert [b for b, _, _ in branches] == list(range(8)) and all(n == ACCOUNTS // 8 for _, n, _ in branches)
                            assert sum(s for _, _, s in branches) == ACCOUNTS * OPENING
                        else:
                            moved = db.execute('SELECT a.branch, COUNT(*), SUM(l.amount) FROM ledger l'
                                               ' JOIN accounts a ON a.id = l.source GROUP BY a.branch').fetchall()
                            count, = db.execute('SELECT COUNT(*) FROM ledger').fetchone()
                            assert sum(n for _, n, _ in moved) <= count
                        with lock: stats['reads'] += 1
                return identity

            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=writers + readers) as pool:
                futures = [pool.submit(writer, i) for i in range(writers)] + [pool.submit(reader, i) for i in range(readers)]
                for future in futures: future.result()
            elapsed = time.monotonic() - started
            with psycopg.connect(**conn, autocommit=True) as db:
                final_rows = snapshot_checks(db)
                ledger = {key: (s, t, a) for key, s, t, a in db.execute('SELECT id, source, target, amount FROM ledger')}
            assert final_rows == len(committed) and ledger == committed, 'ledger differs from the commits the writers saw'
            balances = expected_balances(committed)
            counters, events, single = single_row_phase(psycopg, conn, write_seconds, writers, readers)
            assert single['writes_per_second'] >= min_rate, \
                f"{single['writes_per_second']} single-row writes/s under {readers} readers, below the floor of {min_rate}"

        for restart in ('clean', 'crash'):
            with serve(binary, wal, options) as (conn, process):
                with psycopg.connect(**conn, autocommit=True) as db:
                    assert snapshot_checks(db) == len(committed)
                    assert dict(db.execute('SELECT id, balance FROM accounts')) == balances, f'{restart} restart lost balances'
                    check_counters(db, counters, events)
                if restart == 'clean':
                    # One more committed transfer, then kill the server without a shutdown.
                    with psycopg.connect(**conn, autocommit=True) as db:
                        with db.transaction():
                            db.execute('UPDATE accounts SET balance = balance - 7 WHERE id = 0')
                            db.execute('UPDATE accounts SET balance = balance + 7 WHERE id = 1')
                            db.execute('INSERT INTO ledger VALUES (-1, 0, 1, 7, -1)')
                    committed[-1] = (0, 1, 7)
                    balances = expected_balances(committed)
                    process.kill(); process.wait(10)
    return dict(seconds=round(elapsed, 1), writers=writers, readers=readers, commits=stats['commits'], retries=stats['retries'],
                reads=stats['reads'], snapshot_checks=stats['checks'], clean_restart=True, crash_restart=True,
                commits_per_second=round(stats['commits'] / elapsed), reads_per_second=round(stats['reads'] / elapsed),
                min_writes_per_second=min_rate, **single)


def expected_balances(committed):
    balances = {i: OPENING for i in range(ACCOUNTS)}
    for source, target, amount in committed.values():
        balances[source] -= amount
        balances[target] += amount
    return balances


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    parser.add_argument('--seconds', type=float, default=20)
    parser.add_argument('--writers', type=int, default=4)
    parser.add_argument('--readers', type=int, default=12)
    parser.add_argument('--read-cache-bytes', default='8MiB', help="'' to run without the read cache")
    parser.add_argument('--write-seconds', type=float, default=10, help='length of the single-row write phase')
    parser.add_argument('--min-writes-per-second', type=float, default=15,
                        help='stall guard: floor for single-row writes per second under the readers (durable, all writers together; 40-60 measured locally on 4 CPUs)')
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    extra = ('--read-cache-bytes', args.read_cache_bytes) if args.read_cache_bytes else ()
    result = run(binary, args.seconds, args.writers, args.readers, extra, args.write_seconds, args.min_writes_per_second)
    print(json.dumps(dict(suite='mixed-concurrency', passed=True, **result)))


if __name__ == '__main__':
    main()
