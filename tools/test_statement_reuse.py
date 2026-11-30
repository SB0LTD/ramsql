"""Contract: prepared reads are not parsed or bound again in a steady state.

--reactor-stats reports, per reactor, how many statements its read context
parsed and bound (`prepares`) and how many requests it served from a
retained PK plan (`plan_hits`).

- Statement reuse: a client cycles through six different prepared PK
  lookups (as an ORM's statement set). After one warm-up execution of each,
  every exchange is served from the connection's retained plans: the
  session parses and binds exactly six times, however many exchanges follow.
- Describe: psycopg's shape for a statement's first executions (Parse,
  Bind, Describe, Execute and Sync of the unnamed statement in one write)
  parses and binds once per request: Describe copies the row description
  of the plan the Execute then runs.
Every reply is checked.
"""
import argparse
import json
from pathlib import Path
import struct
import time

import test_server
from test_server import PG, Server, check, connection, packet, startup_packet

U16 = struct.Struct("!H")
U32 = struct.Struct("!I")
I32 = struct.Struct("!i")
LOOKUPS = [
    "SELECT id, grp FROM reuse_t WHERE id = $1",
    "SELECT val FROM reuse_t WHERE id = $1",
    "SELECT name FROM reuse_t WHERE id = $1",
    "SELECT id, val, name FROM reuse_t WHERE id = $1",
    "SELECT grp, val FROM reuse_t WHERE id = $1",
    "SELECT name, id FROM reuse_t WHERE id = $1",
]
ROWS = 500


def cstr(text):
    return text.encode() + b"\0"


def reports(server):
    return [json.loads(line)["reactor_stats"] for line in list(server.errors) if line.startswith('{"reactor_stats"')]


def session(server, run):
    before = len(reports(server))
    sock = server.raw()
    sock.settimeout(10)
    pg = PG(sock)
    pg.startup()
    run(pg)
    pg.close()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(reports(server)) <= before:
        time.sleep(0.05)
    later = reports(server)[before:]
    check(len(later) == 1, f"one reactor report per session: {later!r}")
    return later[0]


def until_ready(pg):
    messages = []
    while True:
        tag, body = pg.message()
        messages.append((tag, body))
        check(tag != b"E", f"server error: {body!r}")
        if tag == b"Z":
            return messages


def expected(key, sql):
    values = {"id": str(key), "grp": str(key % 10), "val": str(key * 7), "name": f"row-{key}"}
    columns = [c.strip() for c in sql.split("SELECT ", 1)[1].split(" FROM", 1)[0].split(",")]
    return [values[c] for c in columns]


def text_rows(messages):
    return test_server.rows(messages)


def test_reuse(binary, exchanges):
    with Server(binary, max_clients=4, extra_arguments=("--workers", "2", "--reactor-stats")) as server:
        def setup(pg):
            pg.ok("CREATE TABLE reuse_t (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)")
            pg.ok(f"INSERT INTO reuse_t SELECT i, i % 10, i * 7, 'row-' || i FROM generate_series(1, {ROWS}) i")
        session(server, setup)

        def cycle(pg):
            parse = b"".join(packet(b"P", cstr(f"S_{i}") + cstr(sql) + U16.pack(1) + U32.pack(23)) for i, sql in enumerate(LOOKUPS))
            pg.sock.sendall(parse + packet(b"S"))
            until_ready(pg)
            for n in range(len(LOOKUPS) + exchanges):
                i = n % len(LOOKUPS)
                key = 1 + (n * 48271) % ROWS
                bind = packet(b"B", cstr("") + cstr(f"S_{i}") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + I32.pack(key) + U16.pack(0))
                pg.sock.sendall(bind + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                got = text_rows(until_ready(pg))
                check(got == [expected(key, LOOKUPS[i])], f"{LOOKUPS[i]} key {key}: {got!r}")
        reuse = session(server, cycle)
        check(reuse["prepares"] == len(LOOKUPS), f"six statements were parsed and bound {reuse['prepares']} times: {reuse!r}")
        check(reuse["plan_hits"] >= exchanges, f"retained plans served {reuse['plan_hits']} of {exchanges} exchanges: {reuse!r}")

        sql = "SELECT COUNT(*) FROM reuse_t WHERE grp = 3"
        requests = 100

        def described(pg):
            for _ in range(requests):
                frames = (packet(b"P", cstr("") + cstr(sql) + U16.pack(0)) +
                          packet(b"B", cstr("") + cstr("") + U16.pack(0) + U16.pack(0) + U16.pack(0)) +
                          packet(b"D", b"P" + cstr("")) + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S"))
                pg.sock.sendall(frames)
                messages = until_ready(pg)
                tags = [tag for tag, _ in messages]
                check(tags == [b"1", b"2", b"T", b"D", b"C", b"Z"], f"Describe/Execute replies {tags!r}")
                check(text_rows(messages) == [[str(ROWS // 10)]], f"count {text_rows(messages)!r}")
        describe = session(server, described)
        # Bound once: Describe copies the plan's row description, Execute
        # runs it, and later requests for the same text run the retained plan.
        check(describe["prepares"] == 1, f"{requests} described requests parsed and bound {describe['prepares']} times: {describe!r}")
        check(describe["plan_hits"] >= requests - 1, f"retained plan served {describe['plan_hits']} of {requests}: {describe!r}")

        # Cheap statements run their retained plan; a commit, a new
        # statement text or a session-relevant change binds again, and
        # clocks are read at run time.
        def cheap(pg):
            for _ in range(requests):
                pg.ok("SELECT 1", [["1"]])
            for _ in range(requests):
                pg.ok("SELECT COUNT(*) FROM reuse_t", [[str(ROWS)]])
            other = PG(server.raw())
            other.startup()
            other.ok(f"INSERT INTO reuse_t VALUES ({ROWS + 1}, 1, 7, 'late')")
            other.close()
            pg.ok("SELECT COUNT(*) FROM reuse_t", [[str(ROWS + 1)]])
            pg.ok("SELECT COUNT(*) FROM reuse_t", [[str(ROWS + 1)]])
            first = test_server.rows(pg.query("SELECT clock_timestamp() < statement_timestamp() + interval '1 hour', statement_timestamp()"))
            time.sleep(0.05)
            second = test_server.rows(pg.query("SELECT clock_timestamp() < statement_timestamp() + interval '1 hour', statement_timestamp()"))
            check(first[0][1] != second[0][1], f"a retained plan reused a statement clock: {first!r} {second!r}")
        before = len(reports(server))
        sock = server.raw()
        sock.settimeout(10)
        pg = PG(sock)
        pg.startup()
        cheap(pg)
        time.sleep(0.5)  # the writer's reactor reports when its connection is gone
        mark = len(reports(server))
        pg.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(reports(server)) <= mark:
            time.sleep(0.05)
        cheap_stats = reports(server)[before:]
        prepares = sum(r["prepares"] for r in cheap_stats)
        hits = sum(r["plan_hits"] for r in cheap_stats)
        # SELECT 1, COUNT(*) (twice: before and after the commit) and the two
        # clock reads; the writer's INSERT runs serialized.
        check(prepares <= 6, f"cheap statements parsed and bound {prepares} times: {cheap_stats!r}")
        check(hits >= 2 * requests - 2, f"retained plan served {hits} of {2 * requests} cheap statements: {cheap_stats!r}")
        return dict(reuse=reuse, describe=describe, cheap=dict(prepares=prepares, plan_hits=hits))


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / "ramsql"
    p.add_argument("binary", nargs="?", default=default)
    p.add_argument("--exchanges", type=int, default=600)
    a = p.parse_args()
    binary = Path(a.binary)
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    result = test_reuse(binary, a.exchanges)
    print(json.dumps({"suite": "statement-reuse", "pass": True, "assertions": test_server.assertions, **result}))


if __name__ == "__main__":
    main()
