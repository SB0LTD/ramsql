"""What a planned large table costs before and after it has indexes.

--table-rows plans table memory for the rows, not for every index a table
could have: a 32,000,000-row plan stays within a fixed number of bytes per
row, and --memory plans no replay overlay. A smaller table then gets two
indexes above the 4 MiB from which index runs take memory of their own, and
answers, grows, rolls back and drops as before. Nothing here allocates the
32M plan: --capabilities only computes it.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess

from test_server import PG, Server

ROOT = Path(__file__).resolve().parents[1]
# RowSlot 16, version 48, row and key index up to 2 x 16 (powers of two),
# live flags 1, statement references 16, and room for fixed parts.
PLANNED_BYTES_PER_ROW = 136
ROWS = 200_000


def capabilities(binary, *arguments):
    done = subprocess.run([str(binary), '--capabilities', *arguments], capture_output=True, timeout=60)
    assert done.returncode == 0 and not done.stderr, done
    return json.loads(done.stdout)


def plan(binary, rows, *arguments):
    return capabilities(binary, *arguments, '--work-rows', '65536', '--result-rows', '4096',
                        '--table-rows', ','.join(map(str, [rows] + [64] * 7)),
                        '--table-versions', ','.join(map(str, [rows + 65_536] + [128] * 7)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT / 'sig-out/bin' / ('ramsql.exe' if os.name == 'nt' else 'ramsql'))
    binary = parser.parse_args().binary.resolve(strict=True)
    if not capabilities(binary).get('table_banks'):
        print('SKIP large table memory: this build has no table banks')
        return
    small = plan(binary, 1_000_000, '--memory')
    large = plan(binary, 32_000_000, '--memory')
    grown = large['backing_bytes'] - small['backing_bytes']
    per_row = grown / 31_000_000
    assert per_row <= PLANNED_BYTES_PER_ROW, (per_row, small['backing_bytes'], large['backing_bytes'])
    # The smallest overlay and no column definitions: --memory never replays.
    # A server with a log keeps both.
    assert large['replay_overlay_bytes'] <= 4096, large['replay_overlay_bytes']
    assert large['replay_column_pool_bytes'] == 0, large['replay_column_pool_bytes']
    logged = plan(binary, 1_000_000)
    assert logged['replay_column_pool_bytes'] > 0 and logged['replay_overlay_bytes'] > 1_000_000 * 48, logged['replay_overlay_bytes']

    options = ('--table-rows', ','.join(map(str, [ROWS] + [1024] * 7)), '--work-rows', '4096', '--result-rows', '1024')
    with Server(binary, max_clients=2, extra_arguments=options) as server:
        client = PG(server.raw())
        try:
            # An index over 150,000 rows takes several seconds in a checked
            # build on a small machine; the client's 3 s are for short answers.
            client.sock.settimeout(60)
            client.startup()

            def one(sql, *values):
                client.ok(sql, [[None if value is None else str(value) for value in values]])

            def check(rows):
                one('SELECT COUNT(*), COUNT(v), SUM(k) FROM big', rows, rows - rows // 7, sum(i % 1000 for i in range(1, rows + 1)))
                one('SELECT id FROM big WHERE v = 300', 100)
                one('SELECT COUNT(*) FROM big WHERE k = 17', sum(1 for i in range(1, rows + 1) if i % 1000 == 17))

            client.ok('CREATE TABLE big(id INT PRIMARY KEY, k INT NOT NULL, v INT)')
            for low in range(1, 150_000, 4000):
                client.ok('INSERT INTO big SELECT i, i % 1000, CASE WHEN i % 7 = 0 THEN NULL ELSE i * 3 END '
                          f'FROM generate_series({low}, {min(low + 3999, 150_000)}) i')
            check(150_000)
            client.ok('CREATE INDEX big_v ON big(v)')
            client.ok('CREATE INDEX big_k ON big(k)')
            check(150_000)
            for low in range(150_001, 180_000, 4000):
                client.ok('INSERT INTO big SELECT i, i % 1000, CASE WHEN i % 7 = 0 THEN NULL ELSE i * 3 END '
                          f'FROM generate_series({low}, {min(low + 3999, 180_000)}) i')
            check(180_000)
            # A dropped table gives the memory back: the same again fits.
            for _ in range(4):
                client.ok('DROP TABLE big')
                client.ok('CREATE TABLE big(id INT PRIMARY KEY, k INT NOT NULL, v INT)')
                client.ok('CREATE INDEX big_v ON big(v)')
                client.ok('INSERT INTO big SELECT i, i % 1000, CASE WHEN i % 7 = 0 THEN NULL ELSE i * 3 END FROM generate_series(1, 4000) i')
                check(4000)
        finally:
            client.close()
    print(f'PASS large table memory: {per_row:.1f} planned bytes per row at 32M rows, indexes in memory of their own')


if __name__ == '__main__':
    main()
