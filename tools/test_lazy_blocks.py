"""Contract: read-only transaction blocks run on the parallel read lane.

BEGIN (and START TRANSACTION, at READ COMMITTED or REPEATABLE READ, READ
ONLY or not) takes no transaction slot, and the COMMIT or ROLLBACK of a block
that has only read is answered without the exclusive lane. Reads inside it
run detached with PostgreSQL's snapshot rules: READ COMMITTED takes a
snapshot per statement, REPEATABLE READ the block's snapshot taken by its
first statement. The first statement that needs a transaction (a write, a
lock, FOR UPDATE, SAVEPOINT, SET, SHOW, ...) gives the block its slot
without changing what it has already seen, and a writer entering the
exclusive lane does the same for every lazy block that has read something,
so the tables such a block read hold ACCESS SHARE against DDL.

Checks:
- --reactor-stats counters: a read-only block never takes the exclusive
  lane (`exclusive` stays 0 across simple and extended reads, START
  TRANSACTION modes, ROLLBACK and a failed block);
- visibility under a concurrent writer at READ COMMITTED and REPEATABLE
  READ, including a writer between BEGIN and the first statement;
- the upgrade path: a write, FOR UPDATE, SAVEPOINT and SET TRANSACTION
  after a lazy read;
- ACCESS SHARE of a lazy read against ALTER TABLE (lock_timeout 55P03);
- pg_stat_activity, idle_in_transaction_session_timeout and a failed block.
"""
import argparse
import json
from pathlib import Path
import struct
import time

import test_server
from test_server import PG, Server, check, connection, errors, expect_error, packet, rows

U16 = struct.Struct("!H")
U32 = struct.Struct("!I")


def cstr(text):
    return text.encode() + b"\0"


def extended(pg, sql):
    """psycopg's shape for a parameterless query: Parse, Bind, Describe,
    Execute and Sync of the unnamed statement."""
    pg.sock.sendall(packet(b"P", cstr("") + cstr(sql) + U16.pack(0)) + packet(b"B", cstr("") + cstr("") + U16.pack(0) + U16.pack(0) + U16.pack(0))
                    + packet(b"D", b"P" + cstr("")) + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
    return pg.ready()


def reactor_reports(server):
    return [json.loads(line)["reactor_stats"] for line in list(server.errors) if line.startswith('{"reactor_stats"')]


def wait_reports(server, count, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = reactor_reports(server)
        if len(found) >= count:
            return found
        time.sleep(0.05)
    return reactor_reports(server)


def session_counts(server, run):
    """Reactor counters of one session: a reactor reports (and resets) when
    its last connection is gone."""
    before = len(reactor_reports(server))
    with connection(server) as pg:
        run(pg)
    reports = wait_reports(server, before + 1)
    later = reports[before:]
    check(len(later) == 1, f"one reactor report per session: {reports!r}")
    return later[0]


def test_counters(binary, blocks):
    with Server(binary, max_clients=4, extra_arguments=("--workers", "2", "--reactor-stats")) as server:
        def setup(pg):
            pg.ok("CREATE TABLE lazy_t (id INT PRIMARY KEY, val INT NOT NULL)")
            pg.ok("INSERT INTO lazy_t SELECT i, i * 10 FROM generate_series(1, 100) i")
        session_counts(server, setup)
        # A session that only connects and leaves: startup and Terminate.
        idle = session_counts(server, lambda pg: None)

        def read_only_blocks(pg):
            for i in range(blocks):
                key = 1 + i % 100
                pg.ok("BEGIN", status=b"T")
                pg.ok(f"SELECT val FROM lazy_t WHERE id = {key}", [[str(key * 10)]], status=b"T")
                messages = extended(pg, "SELECT COUNT(*) FROM lazy_t WHERE val > 500")
                check(not errors(messages) and messages[-1] == (b"Z", b"T") and rows(messages) == [["50"]], f"extended read in a block: {messages!r}")
                pg.ok("COMMIT")
            pg.ok("START TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY", status=b"T")
            pg.ok("SELECT COUNT(*) FROM lazy_t", [["100"]], status=b"T")
            pg.ok("ROLLBACK")
            pg.ok("begin work isolation level read committed read write;", status=b"T")
            pg.ok("SELECT 1", [["1"]], status=b"T")
            pg.ok("end")

        busy = session_counts(server, read_only_blocks)
        # Every request of the blocks stayed off the exclusive lane: the
        # session took it exactly as often as one that did nothing.
        check(busy["exclusive"] == idle["exclusive"], f"read-only blocks took the exclusive lane: {busy!r} vs idle {idle!r}")
        check(busy["lazy"] == 2 * blocks + 4, f"lazy control statements {busy['lazy']} != {2 * blocks + 4}: {busy!r}")

        # pgjdbc's prepared PK lookup (unnamed Bind of a named int4
        # statement, Execute, Sync) inside lazy blocks takes the fused read
        # that autocommit takes: each lone exchange is answered on readiness.
        lookups = 64

        def key_blocks(pg):
            pg.sock.sendall(packet(b"P", cstr("pk") + cstr("SELECT val FROM lazy_t WHERE id = $1") + U16.pack(1) + U32.pack(23)) + packet(b"S"))
            pg.ready()
            for level in ("READ COMMITTED", "REPEATABLE READ"):
                pg.ok(f"BEGIN ISOLATION LEVEL {level}", status=b"T")
                for i in range(lookups // 2):
                    key = 1 + (i * 37) % 100
                    pg.sock.sendall(packet(b"B", cstr("") + cstr("pk") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + struct.pack("!i", key) + U16.pack(0))
                                    + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                    messages = pg.ready()
                    check(not errors(messages) and messages[-1] == (b"Z", b"T") and rows(messages) == [[str(key * 10)]],
                          f"prepared PK lookup in a {level} block: {messages!r}")
                pg.ok("COMMIT")

        keyed = session_counts(server, key_blocks)
        check(keyed["fast"] - idle["fast"] >= lookups - 4, f"fused PK reads in lazy blocks {keyed['fast']} < {lookups - 4}: {keyed!r}")
        check(keyed["lazy"] == 4, f"lazy control statements {keyed['lazy']} != 4: {keyed!r}")
        check(keyed["exclusive"] <= idle["exclusive"] + 1, f"PK blocks took the exclusive lane: {keyed!r} vs idle {idle!r}")

        # As in PostgreSQL, a block keeps the unnamed portal of a fused PK
        # read, run to completion, after Sync: Execute and Describe still see
        # it, and the block's end closes it.
        def portal_after_sync(pg):
            pg.sock.sendall(packet(b"P", cstr("pk") + cstr("SELECT val FROM lazy_t WHERE id = $1") + U16.pack(1) + U32.pack(23)) + packet(b"S"))
            pg.ready()
            for key in (7, 1000):
                pg.ok("BEGIN", status=b"T")
                for _ in range(3):
                    pg.sock.sendall(packet(b"B", cstr("") + cstr("pk") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + struct.pack("!i", key) + U16.pack(0))
                                    + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                    messages = pg.ready()
                    check(not errors(messages) and rows(messages) == ([[str(key * 10)]] if key <= 100 else []), f"PK lookup in a block: {messages!r}")
                tag = b"SELECT 1\0" if key <= 100 else b"SELECT 0\0"
                pg.sock.sendall(packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                messages = pg.ready()
                check(messages == [(b"C", tag), (b"Z", b"T")], f"Execute of the block's completed unnamed portal: {messages!r}")
                pg.sock.sendall(packet(b"D", b"P" + cstr("")) + packet(b"S"))
                messages = pg.ready()
                check(not errors(messages) and [m[0] for m in messages] == [b"T", b"Z"], f"Describe of the block's unnamed portal: {messages!r}")
                pg.ok("COMMIT")
                pg.sock.sendall(packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                expect_error(pg.ready(), "34000")
            # The fused read's portal is bound only when a message could see
            # it, as it stood: here a Parse replaces the unnamed statement it
            # was bound from, and its Describe still shows that statement's
            # one column. A Close of the unnamed portal and a new Bind drop it.
            # (Parse after BEGIN: a simple Query drops the unnamed statement.)
            pg.ok("BEGIN", status=b"T")
            pg.sock.sendall(packet(b"P", cstr("") + cstr("SELECT val FROM lazy_t WHERE id = $1") + U16.pack(1) + U32.pack(23)) + packet(b"S"))
            pg.ready()
            for _ in range(3):
                pg.sock.sendall(packet(b"B", cstr("") + cstr("") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + struct.pack("!i", 9) + U16.pack(0))
                                + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                messages = pg.ready()
                check(not errors(messages) and rows(messages) == [["90"]], f"unnamed-statement PK lookup in a block: {messages!r}")
            pg.sock.sendall(packet(b"P", cstr("") + cstr("SELECT id, val, id FROM lazy_t") + U16.pack(0)) + packet(b"D", b"P" + cstr("")) + packet(b"S"))
            messages = pg.ready()
            described = [body for tag, body in messages if tag == b"T"]
            check(not errors(messages) and len(described) == 1 and U16.unpack(described[0][:2])[0] == 1,
                  f"the deferred portal keeps the statement it was bound from: {messages!r}")
            pg.sock.sendall(packet(b"C", b"P" + cstr("")) + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
            messages = pg.ready()
            check((b"3", b"") in messages, f"Close of the unnamed portal: {messages!r}")
            expect_error(messages, "34000")
            pg.ok("ROLLBACK")

        portal = session_counts(server, portal_after_sync)
        check(portal["fast"] - idle["fast"] >= 4, f"fused PK reads before the portal checks {portal['fast']}: {portal!r}")
        return dict(blocks=blocks, exclusive=busy["exclusive"], exclusive_idle_session=idle["exclusive"], lazy=busy["lazy"],
                    key_lookups=lookups, fused_in_blocks=keyed["fast"] - idle["fast"])


def test_visibility(binary):
    with Server(binary, max_clients=4, extra_arguments=("--workers", "2")) as server:
        with connection(server) as writer, connection(server) as reader:
            writer.ok("CREATE TABLE vis (id INT PRIMARY KEY, val INT NOT NULL)")
            writer.ok("INSERT INTO vis VALUES (1, 0), (2, 0)")
            # READ COMMITTED: every statement sees the latest commit.
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["0"]], status=b"T")
            writer.ok("UPDATE vis SET val = 1 WHERE id = 1")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["1"]], status=b"T")
            writer.ok("UPDATE vis SET val = 2 WHERE id = 1")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["2"]], status=b"T")
            reader.ok("COMMIT")
            # REPEATABLE READ: the first statement, not BEGIN, takes the snapshot.
            reader.ok("BEGIN ISOLATION LEVEL REPEATABLE READ", status=b"T")
            writer.ok("UPDATE vis SET val = 3 WHERE id = 1")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["3"]], status=b"T")
            writer.ok("UPDATE vis SET val = 4 WHERE id = 1")
            writer.ok("UPDATE vis SET val = 4 WHERE id = 2")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["3"]], status=b"T")
            reader.ok("SELECT SUM(val) FROM vis", [["3"]], status=b"T")
            messages = extended(reader, "SELECT val FROM vis ORDER BY id")
            check(rows(messages) == [["3"], ["0"]], f"extended read at the block snapshot: {rows(messages)!r}")
            reader.ok("COMMIT")
            reader.ok("SELECT SUM(val) FROM vis", [["8"]])
            # A REPEATABLE READ block with no writer in between stays lazy and
            # still reads one snapshot.
            reader.ok("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY", status=b"T")
            reader.ok("SELECT SUM(val) FROM vis", [["8"]], status=b"T")
            reader.ok("SELECT SUM(val) FROM vis", [["8"]], status=b"T")
            reader.ok("COMMIT")
            # Upgrade: a write after lazy reads; the block sees its own write
            # and keeps its REPEATABLE READ snapshot for the rest.
            reader.ok("BEGIN ISOLATION LEVEL REPEATABLE READ", status=b"T")
            reader.ok("SELECT val FROM vis WHERE id = 2", [["4"]], status=b"T")
            writer.ok("UPDATE vis SET val = 5 WHERE id = 1")
            reader.ok("UPDATE vis SET val = val + 100 WHERE id = 2", status=b"T")
            reader.ok("SELECT val FROM vis ORDER BY id", [["4"], ["104"]], status=b"T")
            reader.ok("COMMIT")
            writer.ok("SELECT val FROM vis ORDER BY id", [["5"], ["104"]])
            # A write to a row changed after the block's snapshot fails as in
            # PostgreSQL (40001).
            reader.ok("BEGIN ISOLATION LEVEL REPEATABLE READ", status=b"T")
            reader.ok("SELECT val FROM vis WHERE id = 1", [["5"]], status=b"T")
            writer.ok("UPDATE vis SET val = 6 WHERE id = 1")
            expect_error(reader.query("UPDATE vis SET val = 7 WHERE id = 1"), "40001")
            reader.ok("ROLLBACK")
            # FOR UPDATE, SAVEPOINT and SET TRANSACTION after a lazy read.
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT val FROM vis WHERE id = 2", [["104"]], status=b"T")
            reader.ok("SELECT val FROM vis WHERE id = 2 FOR UPDATE", [["104"]], status=b"T")
            reader.ok("SAVEPOINT s", status=b"T")
            reader.ok("UPDATE vis SET val = 0 WHERE id = 2", status=b"T")
            reader.ok("ROLLBACK TO SAVEPOINT s", status=b"T")
            reader.ok("COMMIT")
            writer.ok("SELECT val FROM vis WHERE id = 2", [["104"]])
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT 1", [["1"]], status=b"T")
            expect_error(reader.query("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"), "25001")
            reader.ok("ROLLBACK")
            reader.ok("BEGIN", status=b"T")
            reader.ok("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ", status=b"T")
            reader.ok("SHOW transaction_isolation", [["repeatable read"]], status=b"T")
            reader.ok("COMMIT")
            # ACCESS SHARE of a lazy read holds off ACCESS EXCLUSIVE.
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT COUNT(*) FROM vis", [["2"]], status=b"T")
            writer.ok("SET lock_timeout = 200")
            expect_error(writer.query("ALTER TABLE vis ADD COLUMN extra INT"), "55P03")
            reader.ok("COMMIT")
            writer.ok("ALTER TABLE vis ADD COLUMN extra INT")
            writer.ok("SET lock_timeout = 0")
            # A named prepared PK lookup with a binary parameter (pgjdbc after
            # its prepare threshold) inside lazy blocks, under a writer.
            reader.sock.sendall(packet(b"P", cstr("pk") + cstr("SELECT val FROM vis WHERE id = $1") + U16.pack(1) + U32.pack(23)) + packet(b"S"))
            reader.ready()

            def pk(key, status=b"T"):
                bind = packet(b"B", cstr("") + cstr("pk") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + struct.pack("!i", key) + U16.pack(0))
                reader.sock.sendall(bind + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                messages = reader.ready()
                check(not errors(messages) and messages[-1] == (b"Z", status), f"prepared PK lookup in a block: {messages!r}")
                return rows(messages)

            start = int(pk(1, b"I")[0][0])
            reader.ok("BEGIN ISOLATION LEVEL REPEATABLE READ", status=b"T")
            check(pk(1) == [[str(start)]], "prepared PK lookup at the block snapshot")
            writer.ok("UPDATE vis SET val = val + 1 WHERE id = 1")
            check(pk(1) == [[str(start)]], "a REPEATABLE READ block keeps its snapshot for prepared PK lookups")
            reader.ok("COMMIT")
            reader.ok("BEGIN", status=b"T")
            check(pk(1) == [[str(start + 1)]], "READ COMMITTED sees the latest commit")
            writer.ok("UPDATE vis SET val = val + 1 WHERE id = 1")
            check(pk(1) == [[str(start + 2)]], "READ COMMITTED takes a snapshot per statement")
            reader.ok("COMMIT")
            # A failed lazy block: its error, 25P02, then COMMIT reports ROLLBACK.
            reader.ok("BEGIN", status=b"T")
            messages = reader.query("SELECT 1 / (val - val) FROM vis WHERE id = 1")
            expect_error(messages, "22012")
            check(messages[-1] == (b"Z", b"E"), "a failed read must fail the block")
            expect_error(reader.query("SELECT 1"), "25P02")
            messages = reader.query("COMMIT")
            check((b"C", b"ROLLBACK\0") in messages and messages[-1] == (b"Z", b"I"), f"COMMIT of a failed block: {messages!r}")
            # A lazy BEGIN is a simple Query: it drops the unnamed statement
            # (exec_simple_query), as the serialized lane does.
            reader.sock.sendall(packet(b"P", cstr("") + cstr("SELECT 1") + U16.pack(0)) + packet(b"S"))
            reader.ready()
            reader.ok("BEGIN", status=b"T")
            reader.sock.sendall(packet(b"B", cstr("") + cstr("") + U16.pack(0) + U16.pack(0) + U16.pack(0)) + packet(b"S"))
            messages = reader.ready()
            expect_error(messages, "26000")
            check(messages[-1] == (b"Z", b"E"), f"a failed Bind fails the block: {messages!r}")
            reader.ok("ROLLBACK")
            # pg_stat_activity of an idle lazy block.
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT 1", [["1"]], status=b"T")
            found = rows(writer.query("SELECT state, xact_start IS NOT NULL FROM pg_stat_activity WHERE state LIKE 'idle in%'"))
            check(found == [["idle in transaction", "t"]], f"pg_stat_activity of a lazy block: {found!r}")
            reader.ok("COMMIT")
            # idle_in_transaction_session_timeout ends an idle lazy block.
            reader.ok("SET idle_in_transaction_session_timeout = 300")
            reader.ok("BEGIN", status=b"T")
            reader.ok("SELECT 1", [["1"]], status=b"T")
            time.sleep(0.8)
            messages = []
            try:
                while True:
                    messages.append(reader.message())
            except (EOFError, OSError):
                pass
            states = [e["C"] for e in errors(messages)]
            check(states == ["25P03"], f"idle lazy block was not ended by its timeout: {messages!r}")


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / "ramsql"
    p.add_argument("binary", nargs="?", default=default)
    p.add_argument("--blocks", type=int, default=200)
    a = p.parse_args()
    binary = Path(a.binary)
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    counters = test_counters(binary, a.blocks)
    test_visibility(binary)
    print(json.dumps({"suite": "lazy-blocks", "pass": True, "assertions": test_server.assertions, "counters": counters}))


if __name__ == "__main__":
    main()
