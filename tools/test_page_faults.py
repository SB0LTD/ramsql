"""Contract: an active connection does not churn pages.

Each dbMeter query class runs a few thousand times on one connection, as
pgjdbc runs it after its prepare threshold (named statement; Bind, Execute
and Sync; binary integer results): a primary-key lookup, a filter returning
1,000 rows, a top-N and an analytic join. After a warm-up, the server's
minor page faults per request must be (nearly) zero: no result, response or
value page may go back to the kernel between requests of an active
connection only to be faulted in again (PERF-16 keeps them resident, charged
as a surplus, until the connection has been idle for 250 ms). The session's
--reactor-stats must report no released pages while it is active.

Page faults come from /proc/<pid>/stat (Linux) or psutil (Windows).
"""
import argparse
import json
import os
from pathlib import Path
import struct
import time

import test_server
from test_server import PG, Server, check, packet

U16 = struct.Struct("!H")
U32 = struct.Struct("!I")
I32 = struct.Struct("!i")
ROWS = 2000
QUERIES = [
    ("pk", "SELECT id, grp, val, name FROM churn_f WHERE id = $1", True, 1),
    ("filter", "SELECT id, val FROM churn_f WHERE grp = $1 AND val >= 0", True, ROWS // 2),
    ("topn", "SELECT id, val FROM churn_f ORDER BY val DESC LIMIT 10", False, 10),
    ("join", "SELECT d.x, COUNT(*), SUM(f.val) FROM churn_f f JOIN churn_d d ON d.id = f.k GROUP BY d.x", False, 4),
]


def cstr(text):
    return text.encode() + b"\0"


def faults(pid):
    if os.path.exists(f"/proc/{pid}/stat"):
        fields = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        return int(fields[7])  # minflt
    import psutil
    return psutil.Process(pid).memory_info().num_page_faults


def until_ready(pg):
    rows = 0
    while True:
        tag, body = pg.message()
        check(tag != b"E", f"server error: {body!r}")
        if tag == b"D":
            rows += 1
        if tag == b"Z":
            return rows


def reports(server):
    return [json.loads(line)["reactor_stats"] for line in list(server.errors) if line.startswith('{"reactor_stats"')]


def run(binary, requests, warmup):
    results = {}
    with Server(binary, max_clients=4, extra_arguments=("--workers", "2", "--reactor-stats")) as server:
        pid = server.process.pid
        sock = server.raw()
        sock.settimeout(10)
        pg = PG(sock)
        pg.startup()
        pg.ok("CREATE TABLE churn_f (id INT PRIMARY KEY, k INT NOT NULL, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)")
        pg.ok(f"INSERT INTO churn_f SELECT i, i % 20, i % 2, (i * 7919) % 1000003, 'row-' || i FROM generate_series(1, {ROWS}) i")
        pg.ok("CREATE TABLE churn_d (id INT PRIMARY KEY, x INT NOT NULL)")
        pg.ok("INSERT INTO churn_d SELECT i, i % 4 FROM generate_series(0, 19) i")
        for index, (name, sql, keyed, expected_rows) in enumerate(QUERIES):
            statement = f"S_{index}"
            types = U16.pack(1) + U32.pack(23) if keyed else U16.pack(0)
            pg.sock.sendall(packet(b"P", cstr(statement) + cstr(sql) + types) + packet(b"D", b"S" + cstr(statement)) + packet(b"S"))
            until_ready(pg)

            def request(i):
                params = (U16.pack(1) + U16.pack(1) + U16.pack(1) + U32.pack(4) + I32.pack(1 + i % ROWS if name == "pk" else i % 2)) if keyed else (U16.pack(0) + U16.pack(0))
                bind = packet(b"B", cstr("") + cstr(statement) + params + U16.pack(1) + U16.pack(1))
                return bind + packet(b"E", cstr("") + U32.pack(0)) + packet(b"S")

            for i in range(warmup):
                pg.sock.sendall(request(i))
                check(until_ready(pg) == expected_rows, f"{name} rows")
            before = faults(pid)
            started = time.monotonic()
            for i in range(requests):
                pg.sock.sendall(request(i))
                check(until_ready(pg) == expected_rows, f"{name} rows")
            per = (faults(pid) - before) / requests
            results[name] = dict(faults_per_request=round(per, 4), us_per_request=round((time.monotonic() - started) * 1e6 / requests, 1))
            check(per <= 0.05, f"{name}: {per:.3f} page faults per request on an active connection")
        mark = len(reports(server))
        pg.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and len(reports(server)) <= mark:
            time.sleep(0.05)
        stats = reports(server)[mark:]
        released = sum(r.get("pages_released", 0) for r in stats)
        check(released == 0, f"pages released while the connection was active: {stats!r}")
        results["pages_released"] = released
        results["surplus_charges"] = sum(r.get("surplus_charges", 0) for r in stats)
    return results


def main():
    p = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / "ramsql"
    p.add_argument("binary", nargs="?", default=default)
    p.add_argument("--requests", type=int, default=3000)
    p.add_argument("--warmup", type=int, default=200)
    a = p.parse_args()
    binary = Path(a.binary)
    if not binary.exists() and binary.with_suffix(".exe").exists():
        binary = binary.with_suffix(".exe")
    results = run(binary, a.requests, a.warmup)
    print(json.dumps({"suite": "page-faults", "pass": True, "assertions": test_server.assertions, **results}))


if __name__ == "__main__":
    main()
