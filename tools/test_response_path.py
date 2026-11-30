"""Contract: a complete multi-row response leaves in one send.

A prepared statement returning 1,000 (id, val) rows in binary (about 23 KB
on the wire, dbMeter's filter case shape) is executed repeatedly as pgjdbc
does after its prepare threshold (Bind, Execute, Sync). --reactor-stats
counts, per reactor: sends and the bytes the kernel accepted, sends that left
bytes for a later writable pass, responses fully handed to the kernel, serve
turns, and the server's wall time from a request's arrival to its last byte
in the kernel against the time spent in the protocol session.

Every response must take one send with no partial send in this unbackpressured
fixture, and the kernel must have accepted the bytes the client read. Every
returned value is checked, including exchanges after an intentional idle pause.
Serve turns also count periodic idle maintenance: record them as diagnostics,
since they depend on client scheduling and cannot count productive query turns.
"""
import argparse
import json
from pathlib import Path
import struct
import time

import test_server
from test_server import PG, Server, check, connection, packet

U16 = struct.Struct("!H")
U32 = struct.Struct("!I")
I32 = struct.Struct("!i")
ROWS = 1000
SQL = "SELECT id, val FROM resp_t WHERE grp = $1 AND val >= 0"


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
    result = run(pg)
    pg.close()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(reports(server)) <= before:
        time.sleep(0.05)
    later = reports(server)[before:]
    check(len(later) == 1, f"one reactor report per session: {later!r}")
    return later[0], result


def raw_until_ready(pg):
    """Read one response; return its byte count and messages."""
    total = 0
    messages = []
    while True:
        tag, body = pg.message()
        total += 5 + len(body)
        messages.append((tag, body))
        check(tag != b"E", f"server error: {body!r}")
        if tag == b"Z":
            return total, messages


def run(binary, requests, workers):
    with Server(binary, max_clients=4, extra_arguments=("--workers", str(workers), "--reactor-stats")) as server:
        def setup(pg):
            pg.ok("CREATE TABLE resp_t (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL)")
            pg.ok(f"INSERT INTO resp_t SELECT i, 0, i * 7 FROM generate_series(1, {ROWS}) i")
        session(server, setup)

        def exchanges(pg):
            pg.sock.sendall(packet(b"P", cstr("S_1") + cstr(SQL) + U16.pack(1) + U32.pack(23)) + packet(b"D", b"S" + cstr("S_1")) + packet(b"S"))
            raw_until_ready(pg)
            bind = packet(b"B", cstr("") + cstr("S_1") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + I32.pack(0) +
                          U16.pack(2) + U16.pack(1) + U16.pack(1))
            request = bind + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S")
            received = 0
            for i in range(requests):
                pg.sock.sendall(request)
                size, messages = raw_until_ready(pg)
                received += size
                rows = [body for tag, body in messages if tag == b"D"]
                check(len(rows) == ROWS, f"rows {len(rows)}")
                for n, body in enumerate(rows):
                    check(body == U16.pack(2) + U32.pack(4) + I32.pack(n + 1) + U32.pack(4) + I32.pack((n + 1) * 7), f"row {n}: {body!r}")
                check(messages[-2] == (b"C", f"SELECT {ROWS}".encode() + b"\0"), f"completion {messages[-2]!r}")
                if i == 0:
                    # A pooled client may idle while the reactor visits it.
                    # Those visits do not imply extra sends or query work.
                    time.sleep(0.05)
            return received

        stats, received = session(server, exchanges)
        # The session's own startup reply and its prepare are responses too.
        extra = stats["responses"] - requests
        check(0 <= extra <= 3, f"responses {stats['responses']} for {requests} requests: {stats!r}")
        check(stats["partial_sends"] == 0, f"partial sends: {stats!r}")
        check(stats["sends"] == stats["responses"], f"sends {stats['sends']} != responses {stats['responses']}: {stats!r}")
        check(stats["send_bytes"] >= received, f"kernel accepted {stats['send_bytes']} bytes, client read {received}: {stats!r}")
        # One parse and bind per request: the statement's single integer
        # parameter is remembered as not being a primary-key lookup.
        check(stats["prepares"] <= requests + 3, f"prepares {stats['prepares']} for {requests} requests: {stats!r}")
        per = lambda key: round(stats[key] / stats["responses"], 2)
        return dict(workers=workers, requests=requests, bytes_per_response=round(received / requests),
                    sends_per_response=per("sends"), turns_per_response=per("turns"),
                    prepares_per_response=per("prepares"),
                    response_us=round(stats["response_ns"] / stats["responses"] / 1000, 1),
                    session_us=round(stats["session_ns"] / stats["responses"] / 1000, 1))


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / "ramsql"
    p.add_argument("binary", nargs="?", default=default)
    p.add_argument("--requests", type=int, default=200)
    a = p.parse_args()
    binary = Path(a.binary)
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    runs = [run(binary, a.requests, workers) for workers in (2, 4)]
    print(json.dumps({"suite": "response-path", "pass": True, "assertions": test_server.assertions, "runs": runs}))


if __name__ == "__main__":
    main()
