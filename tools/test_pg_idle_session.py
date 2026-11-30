"""Compare PostgreSQL's idle_session_timeout on live wire sessions.

The setting ends a session that waits for its next command outside a
transaction block: the timer starts when ReadyForQuery goes out, any
complete message from the client stops it, 0 disables it, and expiry sends
FATAL 57P05 "terminating connection due to idle-session timeout" and closes
the connection. Inside an open or failed block it does not run (the block
has idle_in_transaction_session_timeout). The same observations are taken
from RAMSQL with each worker count and, with --reference-port, from a
PostgreSQL server; they must be equal.
"""

import argparse
import json
from pathlib import Path
import struct
import time

from test_pg_idle_transaction import connect, expect_fatal, no_messages, ready_after, scalar, sql
from test_server import Server, packet, query_packet


SETTING = "idle_session_timeout"
BLOCK_SETTING = "idle_in_transaction_session_timeout"
INTERVAL_MS = 400
INTERVAL = INTERVAL_MS / 1000


def run(port, user, database):
    def client(options=None):
        return connect(port, user, database, options)

    def expired(pg, started):
        return expect_fatal(pg, started, code=b"57P05")

    facts = {}
    show = "SHOW " + SETTING
    limit = f"SET {SETTING} = {INTERVAL_MS}"
    with client() as pg, client() as separate:
        assert scalar(pg, show) == scalar(separate, show) == "0"
        sql(pg, f"SET {SETTING} = '1.25s'")
        facts["fractional"] = scalar(pg, show)
        assert facts["fractional"] == "1250ms"
        sql(pg, f"SET {SETTING} = '1500us'")
        assert scalar(pg, show) == "2ms"
        sql(pg, f"SET {SETTING} = -1", error=b"22023")
        sql(pg, f"SET {SETTING} = '2147483648'", error=b"22023")
        # 0 disables it: an idle session stays.
        sql(pg, f"SET {SETTING} = 0")
        no_messages(pg, INTERVAL * 1.3)
        assert scalar(pg, show) == "0"
        # SET LOCAL lasts as long as its block; a block's SET is undone by ROLLBACK.
        sql(pg, "BEGIN", b"T")
        sql(pg, f"SET LOCAL {SETTING} = '10s'", b"T")
        sql(pg, "SAVEPOINT timer_scope", b"T")
        assert scalar(pg, f"SELECT set_config('{SETTING}', '12s', false)", b"T") == "12s"
        assert scalar(pg, f"SELECT current_setting('{SETTING}')", b"T") == "12s"
        sql(pg, "ROLLBACK TO timer_scope", b"T")
        assert scalar(pg, show, b"T") == "10s"
        sql(pg, "COMMIT")
        assert scalar(pg, show) == "0"
        sql(pg, "BEGIN", b"T")
        sql(pg, f"SET {SETTING} = '10s'", b"T")
        sql(pg, "ROLLBACK")
        assert scalar(pg, show) == "0"
        sql(pg, "CREATE TABLE idle_session_rows (id INT PRIMARY KEY, value INT)")
        sql(pg, "INSERT INTO idle_session_rows VALUES (1,10)")
        # One session's limit is its own.
        sql(pg, f"SET {SETTING} = '10s'")
        assert scalar(separate, show) == "0"

    with client(f"-c {SETTING}=2s") as pg:
        assert scalar(pg, show) == "2s"
        sql(pg, f"SET {SETTING} = 0")
        sql(pg, f"RESET {SETTING}")
        facts["startup_reset"] = scalar(pg, show)
        assert facts["startup_reset"] == "2s"

    # A startup option arms it before the first statement.
    started = time.monotonic()
    with client(f"-c {SETTING}={INTERVAL_MS}") as pg:
        facts["startup_idle"] = expired(pg, started)

    # An idle session is ended; its own statements do not count as idle.
    with client() as pg:
        started = ready_after(pg, limit, b"I")
        facts["idle"] = expired(pg, started)

    with client() as pg:
        sql(pg, limit)
        started = time.monotonic()
        sql(pg, f"SELECT pg_sleep({INTERVAL * 1.5})")
        assert time.monotonic() - started >= INTERVAL * 1.4
        started = time.monotonic()
        facts["after_long_statement"] = expired(pg, started)

    # Every complete message restarts the timer.
    with client() as pg:
        sql(pg, limit)
        for _ in range(6):
            time.sleep(INTERVAL * 0.5)
            started = ready_after(pg, "SELECT 1", b"I")
        facts["activity_restarts"] = expired(pg, started)

    # Inside a block it does not run: a block that only read, one that
    # wrote, one that failed. It runs again once the block has ended.
    for name, steps, ending in (("read_block", ("SELECT count(*) FROM idle_session_rows",), "COMMIT"),
                                ("written_block", ("UPDATE idle_session_rows SET value = value + 1 WHERE id=1",), "ROLLBACK"),
                                ("failed_block", (), "ROLLBACK")):
        with client() as pg:
            sql(pg, limit)
            sql(pg, "BEGIN", b"T")
            for step in steps:
                sql(pg, step, b"T")
            if name == "failed_block":
                sql(pg, "SELECT 1/0", b"E", error=b"22012")
            no_messages(pg, INTERVAL * 1.3)
            started = ready_after(pg, ending, b"I")
            facts[name] = expired(pg, started)

    # The block's own limit is the one that ends an idle block.
    with client() as pg:
        sql(pg, f"SET {SETTING} = '10s'")
        sql(pg, f"SET {BLOCK_SETTING} = {INTERVAL_MS}")
        started = ready_after(pg, "BEGIN", b"T")
        facts["block_limit"] = expect_fatal(pg, started)

    # Extended protocol: nothing runs between Parse and Sync; ReadyForQuery arms it.
    with client() as pg:
        sql(pg, limit)
        pg.sock.sendall(packet(b"P", b"\0SELECT 1\0\0\0") + packet(b"H"))
        assert pg.message() == (b"1", b"")
        no_messages(pg, INTERVAL * 1.3)
        started = time.monotonic()
        pg.sock.sendall(packet(b"S"))
        assert pg.ready()[-1] == (b"Z", b"I")
        facts["extended_sync"] = expired(pg, started)

    # A prepared key lookup, answered many times, then silence.
    with client() as pg:
        sql(pg, limit)
        pg.sock.sendall(packet(b"P", b"lookup\0SELECT value FROM idle_session_rows WHERE id=$1\0" + struct.pack("!HI", 1, 23)) + packet(b"S"))
        assert [tag for tag, _ in pg.ready()] == [b"1", b"Z"]
        exchange = (packet(b"B", b"\0lookup\0" + struct.pack("!HHHI", 1, 1, 1, 4) + struct.pack("!i", 1) + struct.pack("!H", 0)) +
                    packet(b"E", b"\0" + struct.pack("!I", 0)) + packet(b"S"))
        for _ in range(8):
            time.sleep(INTERVAL * 0.2)
            started = time.monotonic()
            pg.sock.sendall(exchange)
            reply = pg.ready()
            assert [tag for tag, _ in reply] == [b"2", b"D", b"C", b"Z"], reply
        facts["prepared_lookups"] = expired(pg, started)

    # A partial command does not stop the timer.
    with client() as pg:
        started = ready_after(pg, limit, b"I")
        pg.sock.sendall(query_packet("SELECT 1")[:2])
        facts["partial_command"] = expired(pg, started)

    # COPY input is not idleness.
    with client() as pg:
        sql(pg, limit)
        pg.sock.sendall(query_packet("COPY idle_session_rows FROM STDIN"))
        assert pg.message()[0] == b"G"
        no_messages(pg, INTERVAL * 1.3)
        started = time.monotonic()
        pg.sock.sendall(packet(b"d", b"2\t30\n") + packet(b"c"))
        assert pg.ready()[-1] == (b"Z", b"I")
        facts["copy_input"] = expired(pg, started)

    with client() as pg:
        facts["rows"] = scalar(pg, "SELECT count(*) FROM idle_session_rows")
        assert facts["rows"] == "2"
        sql(pg, "DROP TABLE idle_session_rows")
    return facts


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--binary", type=Path, required=True)
    ap.add_argument("--workers", type=int, nargs="+", default=[1, 4])
    ap.add_argument("--reference-port", type=int)
    ap.add_argument("--reference-user", default="postgres")
    ap.add_argument("--reference-database", default="postgres")
    ap.add_argument("--report", type=Path, required=True)
    args = ap.parse_args()
    reference = run(args.reference_port, args.reference_user, args.reference_database) if args.reference_port else None
    modes = []
    for workers in args.workers:
        Server.test_workers = workers
        with Server(args.binary.resolve(), max_clients=8) as server:
            result = run(server.port, "ramsql", "ramsql")
        if reference is not None:
            assert result == reference, (workers, result, reference)
        modes.append({"workers": workers, "observed": result})
    report = {"pass": True, "postgres_reference": reference, "ramsql": modes}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
