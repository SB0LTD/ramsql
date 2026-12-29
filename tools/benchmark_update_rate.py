"""Single-row updates per second beside analytic readers.

The mixed read/write shape: a sales fact (1,000,000 rows by default) with a
customers and a stores dimension, readers that run aggregates and joins over
them all the time, and clients that update one sale or one customer per
commit. A third phase updates a table no reader reads. The report has the
updates per second and their latency for each phase, and the reads finished
meanwhile, so that a faster write that costs readers shows.

Every phase is checked: the sum a reader sees never goes back, and the sums
at the end equal what the writers saw commit.

    python tools/benchmark_update_rate.py --binary sig-out/bin/ramsql.exe
    python tools/benchmark_update_rate.py --url "host=127.0.0.1 user=postgres dbname=bench"

With --url it measures that server instead (PostgreSQL, or a running RamSQL);
the tables update_rate_* are created there and dropped at the end.

The server it starts plans each of the four tables at its own size
(--table-rows; by default a table holds 4,096 rows), with twice as many
version slots. Updates take no row slot. They need one version slot per row
and one per update not yet published, so rows + writers would do.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mixed_concurrency import serve

CUSTOMERS, STORES, SIDE, CHUNK = 20000, 200, 1000, 10000
TABLES = ('update_rate_sales', 'update_rate_customers', 'update_rate_stores', 'update_rate_side')
READS = (
    'SELECT s.store_id, COUNT(*), SUM(s.amount) FROM update_rate_sales s GROUP BY s.store_id',
    'SELECT c.tier, COUNT(*), SUM(s.amount) FROM update_rate_sales s JOIN update_rate_customers c ON c.id = s.customer_id GROUP BY c.tier',
    'SELECT t.region, SUM(s.amount) FROM update_rate_sales s JOIN update_rate_stores t ON t.id = s.store_id WHERE s.quantity >= 3 GROUP BY t.region',
    'SELECT COUNT(*), SUM(amount) FROM update_rate_sales WHERE day BETWEEN 100 AND 130',
)
TOTAL = 'SELECT SUM(amount) FROM update_rate_sales'
UPDATES = {
    'sales': 'UPDATE update_rate_sales SET amount = amount + 1 WHERE id = %s',
    'customers': 'UPDATE update_rate_customers SET visits = visits + 1 WHERE id = %s',
    'side': 'UPDATE update_rate_side SET visits = visits + 1 WHERE id = %s',
}


def load(psycopg, conn, rows):
    with psycopg.connect(**conn, autocommit=True) as db:
        for table in TABLES: db.execute(f'DROP TABLE IF EXISTS {table}')
        db.execute('CREATE TABLE update_rate_sales(id INT PRIMARY KEY, customer_id INT NOT NULL, store_id INT NOT NULL,'
                   ' day INT NOT NULL, quantity INT NOT NULL, amount BIGINT NOT NULL)')
        db.execute('CREATE TABLE update_rate_customers(id INT PRIMARY KEY, tier INT NOT NULL, visits BIGINT NOT NULL)')
        db.execute('CREATE TABLE update_rate_stores(id INT PRIMARY KEY, region INT NOT NULL)')
        db.execute('CREATE TABLE update_rate_side(id INT PRIMARY KEY, visits BIGINT NOT NULL)')
        for low in range(0, rows, CHUNK):
            db.execute(f'INSERT INTO update_rate_sales SELECT i, i % {CUSTOMERS}, i % {STORES}, i % 365, i % 7, i % 1000'
                       f' FROM generate_series({low}, {min(low + CHUNK, rows) - 1}) i')
        for low in range(0, CUSTOMERS, CHUNK):
            db.execute(f'INSERT INTO update_rate_customers SELECT i, i % 5, 0 FROM generate_series({low}, {low + CHUNK - 1}) i')
        db.execute(f'INSERT INTO update_rate_stores SELECT i, i % 8 FROM generate_series(0, {STORES - 1}) i')
        db.execute(f'INSERT INTO update_rate_side SELECT i, 0 FROM generate_series(0, {SIDE - 1}) i')
        return int(db.execute(TOTAL).fetchone()[0])


def percentile(ordered, share):
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * share))] * 1000, 2) if ordered else None


def phase(psycopg, conn, rows, kinds, readers, writers, seconds, opening):
    """`writers` clients update the tables of `kinds` in turn."""
    spans = dict(sales=rows, customers=CUSTOMERS, side=SIDE)
    lock = threading.Lock()
    done = {kind: 0 for kind in kinds}
    latencies, read_latencies = [], []
    connected = threading.Barrier(readers + writers)
    ends = [0.0]

    def begin():
        if connected.wait() == 0: ends[0] = time.monotonic() + seconds
        connected.wait()
        return ends[0]

    def writer(identity):
        rng = random.Random(identity)
        counts, waits = {kind: 0 for kind in kinds}, []
        with psycopg.connect(**conn, autocommit=True) as db:
            stop = begin()
            step = identity
            while time.monotonic() < stop:
                kind = kinds[step % len(kinds)]
                step += 1
                started = time.monotonic()
                assert db.execute(UPDATES[kind], (rng.randrange(spans[kind]),), prepare=True).rowcount == 1
                waits.append(time.monotonic() - started)
                counts[kind] += 1
        with lock:
            latencies.extend(waits)
            for kind, count in counts.items(): done[kind] += count

    def reader(identity):
        waits, seen, step = [], opening, identity
        with psycopg.connect(**conn, autocommit=True) as db:
            stop = begin()
            while time.monotonic() < stop:
                started = time.monotonic()
                if step % 8 == 0:
                    total = int(db.execute(TOTAL).fetchone()[0])
                    assert total >= seen, f'the total went back from {seen} to {total}'
                    seen = total
                else: db.execute(READS[step % len(READS)]).fetchall()
                waits.append(time.monotonic() - started)
                step += 1
        with lock: read_latencies.extend(waits)

    with ThreadPoolExecutor(max_workers=readers + writers) as pool:
        futures = [pool.submit(writer, n) for n in range(writers)] + [pool.submit(reader, n) for n in range(readers)]
        for future in futures: future.result()
    latencies.sort()
    read_latencies.sort()
    return done, dict(updates_per_second=round(len(latencies) / seconds, 1), update_p50_ms=percentile(latencies, .5),
                      update_p99_ms=percentile(latencies, .99), reads_per_second=round(len(read_latencies) / seconds, 1),
                      read_p50_ms=percentile(read_latencies, .5), read_p99_ms=percentile(read_latencies, .99))


def capacity(rows):
    """Row slots of each table in the order load() creates them, and work rows for joins with the customers."""
    return ('--table-rows', f'{rows},{CUSTOMERS},{STORES},{SIDE}', '--work-rows', '65536')


@contextmanager
def target(arguments, psycopg):
    if arguments.url:
        yield psycopg.conninfo.conninfo_to_dict(arguments.url)
        return
    with tempfile.TemporaryDirectory(prefix='ramsql-update-rate-') as folder:
        options = ('--workers', 'auto', '--max-clients', str(arguments.readers + arguments.writers + 4),
                   *capacity(arguments.rows), *arguments.server_args)
        with serve(arguments.binary.resolve(strict=True), Path(folder) / 'database.wal', options, create=True) as (conn, _):
            yield conn


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    parser.add_argument('--url', help='measure this server (a libpq connection string) instead of starting RamSQL')
    parser.add_argument('--rows', type=int, default=1000000)
    parser.add_argument('--readers', type=int, default=8)
    parser.add_argument('--writers', type=int, default=2)
    parser.add_argument('--seconds', type=float, default=15, help='length of each phase')
    parser.add_argument('--min-side-updates-per-second', type=float, default=0,
                        help='fail below this rate of updates of the table no reader reads')
    parser.add_argument('--server-args', nargs=argparse.REMAINDER, default=[], help='last: more arguments of the RamSQL server')
    arguments = parser.parse_args()
    import psycopg
    with target(arguments, psycopg) as conn:
        opening = load(psycopg, conn, arguments.rows)
        started = opening
        committed = dict(sales=0, customers=0, side=0)
        phases = {}
        for name, kinds, readers in (('without_readers', ('sales', 'customers'), 0), ('mixed', ('sales', 'customers'), arguments.readers),
                                     ('unread_table', ('side',), arguments.readers)):
            done, phases[name] = phase(psycopg, conn, arguments.rows, kinds, readers, arguments.writers, arguments.seconds, opening)
            for kind, count in done.items(): committed[kind] += count
            opening = started + committed['sales']
        with psycopg.connect(**conn, autocommit=True) as db:
            assert int(db.execute(TOTAL).fetchone()[0]) == started + committed['sales'], 'sales differ from the updates the writers saw commit'
            for kind in ('customers', 'side'):
                assert int(db.execute(f'SELECT SUM(visits) FROM update_rate_{kind}').fetchone()[0]) == committed[kind], \
                    f'{kind} differ from the updates the writers saw commit'
            for table in TABLES: db.execute(f'DROP TABLE {table}')
    rate = phases['unread_table']['updates_per_second']
    passed = rate >= arguments.min_side_updates_per_second
    print(json.dumps(dict(suite='update-rate', passed=passed, server='url' if arguments.url else 'ramsql', rows=arguments.rows,
                          readers=arguments.readers, writers=arguments.writers, seconds=arguments.seconds, **phases), indent=1))
    if not passed: raise SystemExit(f'{rate} updates/s of a table no reader reads, below {arguments.min_side_updates_per_second}')


if __name__ == '__main__': main()
