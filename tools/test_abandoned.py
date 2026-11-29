"""Contract: a statement whose client disconnects is canceled at its next
execution checkpoint, as a CancelRequest would cancel it.

A client starts a long statement and closes its socket without Terminate.
The statement must stop within a fraction of a second, so another client's
write (which needs the serialized lane, and so waits for running reads and
writes alike) completes at once and pg_stat_activity shows no active
statement. This holds for reads on the parallel read lane, for statements on
the serialized lane, and for the single-reactor server. A client that sends
Terminate before closing (a fire-and-forget statement) has not abandoned its
statement: it runs to completion, as in PostgreSQL.
"""
import argparse
from pathlib import Path
import time

from test_server import PG, SLOW_CONTROL_QUERY, Server, check, connection, packet, query_packet, rows, startup_packet

ROWS = 1024


def seed(pg):
    pg.ok("CREATE TABLE running_work (id INT PRIMARY KEY, value INT)")
    for start in range(0, ROWS, 256):
        pg.ok("INSERT INTO running_work VALUES " + ",".join(f"({i},{i})" for i in range(start, start + 256)))


def abandon(server, sql, terminate=False):
    sock = server.raw()
    pg = PG(sock)
    pg.startup()
    data = query_packet(sql)
    if terminate:
        data += packet(b"X")
    sock.sendall(data)
    time.sleep(0.3)
    sock.close()


def wait_writable(pg, key, limit):
    started = time.monotonic()
    pg.ok(f"INSERT INTO running_work VALUES ({key}, 0)")
    return time.monotonic() - started


def active(pg):
    found = rows(pg.query("SELECT COUNT(*) FROM pg_stat_activity WHERE state = 'active' AND query LIKE 'SELECT a.id FROM running_work%'"))
    return int(found[0][0])


def run(binary, workers):
    with Server(binary, max_clients=4, extra_arguments=("--workers", str(workers))) as server:
        with connection(server) as pg:
            seed(pg)
            started = time.monotonic()
            # A long read: parallel read lane (workers > 1), serialized lane otherwise.
            abandon(server, SLOW_CONTROL_QUERY)
            took = wait_writable(pg, 100001, 3)
            check(took < 2.0, f"abandoned read kept running (writer waited {took:.2f} s, workers {workers})")
            check(active(pg) == 0, "abandoned read still active in pg_stat_activity")
            # A statement on the serialized lane.
            abandon(server, "SELECT pg_sleep(60)")
            took = wait_writable(pg, 100002, 3)
            check(took < 2.0, f"abandoned serialized statement kept running (writer waited {took:.2f} s, workers {workers})")
            # Terminate before close: the statement completes.
            abandon(server, "INSERT INTO running_work SELECT 100003, 1 FROM (SELECT pg_sleep(0.5)) s", terminate=True)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if rows(pg.query("SELECT COUNT(*) FROM running_work WHERE id = 100003"))[0][0] == "1":
                    break
                time.sleep(0.05)
            else:
                check(False, f"a statement followed by Terminate was canceled (workers {workers})")
            pg.ok("SELECT COUNT(*) FROM running_work", [[str(ROWS + 3)]])
            return round(time.monotonic() - started, 3)


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / ("ramsql.exe" if __import__("os").name == "nt" else "ramsql")
    p.add_argument("binary", nargs="?", default=default)
    a = p.parse_args()
    binary = Path(a.binary).resolve()
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    seconds = {workers: run(binary, workers) for workers in (1, 2)}
    print('{"suite": "abandoned", "pass": true, "seconds": %s}' % {str(k): v for k, v in seconds.items()}.__repr__().replace("'", '"'))


if __name__ == "__main__":
    main()
