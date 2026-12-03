"""Contract: the prepared primary-key path costs exactly one receive and one
send per request in steady state and never leaves the fused read path.

A raw PostgreSQL client prepares dbMeter's lookup statement the way the
JDBC driver does after its prepare threshold (named statement, binary int4
parameter, binary int4 / text results), then sends N single-segment
Bind/Execute/Sync exchanges. The server runs with --reactor-stats, which
prints each reactor's counters when it becomes idle. Every exchange must be
one recvfrom with data, one send and one fused detached read, under each
reactor wait strategy, so a regression fails here instead of in a
benchmark. Each reply is checked byte-for-byte.
"""
import argparse
import json
from pathlib import Path
import struct
import time

import test_server
from test_server import PG, Server, check, packet, startup_packet

U16 = struct.Struct("!H")
U32 = struct.Struct("!I")
I32 = struct.Struct("!i")
SQL = "SELECT id, grp, val, name FROM t_pk WHERE id = $1"


def cstr(text):
    return text.encode() + b"\0"


def read_until_ready(pg):
    tags = []
    while True:
        tag, body = pg.message()
        tags.append(tag)
        check(tag != b"E", f"server error: {body!r}")
        if tag == b"Z":
            return tags


def exchange(key):
    bind = packet(b"B", cstr("") + cstr("S_1") + U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + I32.pack(key)
                  + U16.pack(4) + U16.pack(1) * 3 + U16.pack(0))
    return bind + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S")


def expected_reply(key):
    name = f"row-{key}".encode()
    row = (U16.pack(4) + U32.pack(4) + I32.pack(key) + U32.pack(4) + I32.pack(key % 10) + U32.pack(4)
           + I32.pack(key * 7919 % 1000003) + U32.pack(len(name)) + name)
    return packet(b"2") + packet(b"D", row) + packet(b"C", b"SELECT 1\0") + packet(b"Z", b"I")


def run(binary, spin_us, requests, rows, workers=2):
    stats = []
    with Server(binary, max_clients=4, extra_arguments=("--workers", str(workers), "--reactor-stats", "--reactor-spin-us", str(spin_us))) as server:
        sock = server.raw()
        sock.settimeout(10)
        pg = PG(sock)
        round_trips = 0
        sock.sendall(startup_packet("postgres"))
        round_trips += 1
        read_until_ready(pg)
        setup = [
            "CREATE TABLE t_pk (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)",
            f"INSERT INTO t_pk SELECT i, i % 10, (i * 7919) % 1000003, 'row-' || i FROM generate_series(1, {rows}) i",
        ]
        for sql in setup:
            sock.sendall(packet(b"Q", cstr(sql)))
            round_trips += 1
            read_until_ready(pg)
        # As the JDBC driver after prepareThreshold: Parse a named statement
        # with an int4 parameter, Describe it, then Bind/Execute/Sync.
        sock.sendall(packet(b"P", cstr("S_1") + cstr(SQL) + U16.pack(1) + U32.pack(23)) +
                     packet(b"D", b"S" + cstr("S_1")) + packet(b"S"))
        round_trips += 1
        tags = read_until_ready(pg)
        check(tags == [b"1", b"t", b"T", b"Z"], f"prepare replies {tags!r}")
        # Warm-up exchanges may take the regular path once (plan install).
        warm = 8
        for key in range(1, warm + 1):
            sock.sendall(exchange(key))
            round_trips += 1
            read_until_ready(pg)
        mark = round_trips
        for i in range(requests):
            key = 1 + (i * 48271) % rows
            sock.sendall(exchange(key))
            round_trips += 1
            want = expected_reply(key)
            got = pg.exact(len(want))
            check(got == want, f"reply for key {key}: {got!r} != {want!r}")
        sock.sendall(packet(b"X"))
        sock.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            stats = [json.loads(line)["reactor_stats"] for line in list(server.errors) if line.startswith('{"reactor_stats"')]
            if stats:
                break
            time.sleep(0.05)
    check(len(stats) == 1, f"one reactor served the connection: {stats!r}")
    s = stats[0]
    # Every client send is one segment and one server receive; every reply
    # one send. The steady-state exchanges all took the fused read path.
    check(s["recv_data"] == round_trips, f"receives with data {s['recv_data']} != client round trips {round_trips}")
    check(s["sends"] == round_trips, f"sends {s['sends']} != round trips {round_trips}")
    check(s["fast"] >= requests, f"fused reads {s['fast']} < steady-state requests {requests}")
    check(s["fast"] <= round_trips - mark + warm, f"fused reads {s['fast']} beyond the exchanges sent")
    return dict(workers=workers, spin_us=spin_us, requests=requests, round_trips=round_trips, **s)


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / "ramsql"
    p.add_argument("binary", nargs="?", default=default)
    p.add_argument("--requests", type=int, default=2000)
    p.add_argument("--rows", type=int, default=1000)
    a = p.parse_args()
    binary = Path(a.binary)
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    results = [run(binary, 0, a.requests, a.rows, workers=1)]
    results.extend(run(binary, spin, a.requests, a.rows) for spin in (0, 200))
    print(json.dumps({"suite": "pk-path", "pass": True, "assertions": test_server.assertions, "runs": results}))


if __name__ == "__main__":
    main()
