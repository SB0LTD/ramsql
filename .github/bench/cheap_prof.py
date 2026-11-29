"""Where a cheap statement's server time goes (diagnostic, round 3 item 5).

One raw client runs each workload against RAMSQL (--workers 4) while perf
records the server at 20 kHz. Reports per request: server user and system
microseconds (/proc) and the top user-space symbols.

usage: python3 cheap_prof.py --engine label=BIN ... --perf PERF --out DIR
"""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import time

TICK = os.sysconf("SC_CLK_TCK")


def msg(t, payload=b""):
    return t + struct.pack("!I", len(payload) + 4) + payload


def m_query(sql):
    return msg(b"Q", sql.encode() + b"\0")


def m_parse(name, sql, types=()):
    return msg(b"P", name + b"\0" + sql.encode() + b"\0" + struct.pack("!H", len(types)) + b"".join(struct.pack("!I", t) for t in types))


def m_bes(stmt, params=()):
    p = b"\0" + stmt + b"\0" + struct.pack("!H", 0) + struct.pack("!H", len(params))
    for v in params:
        b = str(v).encode()
        p += struct.pack("!i", len(b)) + b
    return msg(b"B", p + struct.pack("!H", 0)) + msg(b"E", b"\0" + struct.pack("!I", 0)) + msg(b"S")


class Client:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port))
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        params = b"user\0postgres\0database\0postgres\0\0"
        self.s.sendall(struct.pack("!II", 8 + len(params), 196608) + params)
        self.buf = b""
        self.wait()

    def wait(self):
        buf = self.buf
        pos = 0
        while True:
            while len(buf) - pos < 5:
                chunk = self.s.recv(65536)
                if not chunk:
                    raise EOFError
                buf = buf[pos:] + chunk
                pos = 0
            end = pos + 1 + int.from_bytes(buf[pos + 1:pos + 5], "big")
            while len(buf) < end:
                chunk = self.s.recv(65536)
                if not chunk:
                    raise EOFError
                buf = buf[pos:] + chunk
                end -= pos
                pos = 0
            if buf[pos] == 0x45:
                raise RuntimeError(buf[pos:end])
            if buf[pos] == 0x5A:
                self.buf = buf[end:]
                return
            pos = end

    def run(self, data):
        self.s.sendall(data)
        self.wait()


SUB16 = "SELECT " + ", ".join(f"(SELECT COUNT(*) FROM tiny WHERE x > {i})" for i in range(16))
PK_CYCLE = ["SELECT id, val FROM t WHERE id = $1", "SELECT val FROM t WHERE id = $1", "SELECT name FROM t WHERE id = $1",
            "SELECT id, name FROM t WHERE id = $1", "SELECT val, name FROM t WHERE id = $1", "SELECT name, id FROM t WHERE id = $1"]


def m_unnamed(sql, types=(), params=()):
    """psycopg's shape for a statement's first executions: Parse, Bind,
    Describe, Execute and Sync of the unnamed statement."""
    p = b"\0\0" + struct.pack("!H", 0) + struct.pack("!H", len(params))
    for v in params:
        b = str(v).encode()
        p += struct.pack("!i", len(b)) + b
    return (m_parse(b"", sql, types) + msg(b"B", p + struct.pack("!H", 0)) + msg(b"D", b"P\0") +
            msg(b"E", b"\0" + struct.pack("!I", 0)) + msg(b"S"))


WORKLOADS = {
    "pk_cycle6": ("C", PK_CYCLE, (23,)),
    "describe_pk": ("U", "SELECT id, val FROM t WHERE id = $1", (23,)),
    "describe_sub16": ("U", SUB16, ()),
    "sub16": ("P", SUB16, ()),
    "select1_simple": ("Q", "SELECT 1", ()),
    "select1": ("P", "SELECT 1", ()),
    "scan10": ("P", "SELECT id, val FROM t WHERE id <= 10", ()),
    "count": ("P", "SELECT COUNT(*) FROM t", ()),
    "pk": ("P", "SELECT id, val FROM t WHERE id = $1", (23,)),
}


def cpu(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[11]) / TICK, int(fields[12]) / TICK


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", action="append", required=True)
    ap.add_argument("--perf", default="perf")
    ap.add_argument("--seconds", type=float, default=6.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for spec in a.engine:
        label, binary = spec.split("=", 1)
        log = (out / f"{label}-server.log").open("w")
        caps = json.loads(subprocess.check_output([binary, "--capabilities"], text=True))
        rows = [1000, 10] + [1] * (caps["tables"] - 2)
        server = subprocess.Popen([binary, "--serve", "--memory", "--insecure-local", "--protocol", "postgres", "--port", "0",
                                   "--max-clients", "8", "--workers", "4", "--work-rows", "65536", "--result-rows", "2048",
                                   "--table-rows", ",".join(map(str, rows)), "--table-versions", ",".join(str(max(2, r * 2)) for r in rows),
                                   "--reactor-spin-us", "0"], stdout=subprocess.PIPE, stderr=log, text=True)
        port = int(re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", server.stdout.readline()).group(1))
        try:
            c = Client(port)
            c.run(m_query("CREATE TABLE t (id INT PRIMARY KEY, val INT NOT NULL, name TEXT NOT NULL)"))
            c.run(m_query("INSERT INTO t SELECT i, i * 7, 'row-' || i FROM generate_series(1, 1000) i"))
            c.run(m_query("CREATE TABLE tiny (id INT PRIMARY KEY, x INT NOT NULL)"))
            c.run(m_query("INSERT INTO tiny SELECT i, i FROM generate_series(1, 10) i"))
            for name, (kind, sql, types) in WORKLOADS.items():
                if kind == "P":
                    c.run(m_parse(name.encode(), sql, types) + msg(b"S"))
                    requests = [m_bes(name.encode(), (1 + (i * 48271) % 1000,) if types else ()) for i in range(1024)]
                elif kind == "C":
                    c.run(b"".join(m_parse(f"{name}{j}".encode(), s, types) for j, s in enumerate(sql)) + msg(b"S"))
                    requests = [m_bes(f"{name}{i % len(sql)}".encode(), (1 + (i * 48271) % 1000,)) for i in range(1024)]
                elif kind == "U":
                    requests = [m_unnamed(sql, types, (1 + (i * 48271) % 1000,) if types else ()) for i in range(1024)]
                else:
                    requests = [m_query(sql)]
                for r in requests[:64]:
                    c.run(r)
                perf_data = out / f"{label}-{name}.data"
                rec = subprocess.Popen([a.perf, "record", "-F", "20000", "-p", str(server.pid), "-o", str(perf_data), "--", "sleep", str(a.seconds)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(0.3)
                u0, s0 = cpu(server.pid)
                t0 = time.monotonic()
                n = 0
                while time.monotonic() - t0 < a.seconds - 0.8:
                    c.run(requests[n & (len(requests) - 1)] if len(requests) > 1 else requests[0])
                    n += 1
                u1, s1 = cpu(server.pid)
                rec.wait(60)
                report = subprocess.run([a.perf, "report", "-i", str(perf_data), "--no-children", "--sort", "dso,sym", "--stdio"],
                                        capture_output=True, text=True).stdout
                (out / f"{label}-{name}.txt").write_text(report)
                user_lines = [l for l in report.splitlines() if l.strip() and not l.startswith("#") and "[.]" in l]
                row = {"engine": label, "workload": name, "requests": n,
                       "user_us": round((u1 - u0) * 1e6 / n, 3), "sys_us": round((s1 - s0) * 1e6 / n, 3),
                       "top": [re.sub(r"\(\.\{.*", "(...)", l.strip())[:140] for l in user_lines[:25]]}
                print(json.dumps({k: v for k, v in row.items() if k != "top"}), flush=True)
                rows.append(row)
                perf_data.unlink(missing_ok=True)
        finally:
            server.terminate()
            server.wait(30)
            log.close()
    (out / "cheap.json").write_text(json.dumps(rows, indent=1))


if __name__ == "__main__":
    main()
