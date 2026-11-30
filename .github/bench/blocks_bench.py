"""Reads inside transaction blocks against autocommit (diagnostic, round 3).

Raw PostgreSQL v3 clients (one process each) run a prepared PK lookup or a
~1 ms scan in four modes, as the read-path probe did:
  auto      the statement alone (autocommit)
  txn       BEGIN; statement; COMMIT as three round trips (psycopg's shape)
  txn_pipe  BEGIN, statement and COMMIT pipelined in one round trip
  txn_long  every statement inside one long block
Counts iterations (one statement each) per second and per-iteration p99.

usage: python3 blocks_bench.py --engine label=BIN[:extra args] ... --out DIR
"""
import argparse
import json
import multiprocessing as mp
import os
from pathlib import Path
import random
import re
import socket
import statistics
import struct
import subprocess
import time


def msg(t, payload=b""):
    return t + struct.pack("!I", len(payload) + 4) + payload


def m_parse(name, sql, ptypes=()):
    return msg(b"P", name + b"\0" + sql.encode() + b"\0" + struct.pack("!H", len(ptypes)) + b"".join(struct.pack("!I", o) for o in ptypes))


def m_bes(stmt, params=()):
    p = b"\0" + stmt + b"\0" + struct.pack("!H", 0) + struct.pack("!H", len(params))
    for v in params:
        b = str(v).encode()
        p += struct.pack("!i", len(b)) + b
    return msg(b"B", p + struct.pack("!H", 0)) + msg(b"E", b"\0" + struct.pack("!I", 0)) + msg(b"S")


def m_query(sql):
    return msg(b"Q", sql.encode() + b"\0")


class Client:
    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port))
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        params = b"user\0postgres\0database\0postgres\0\0"
        self.s.sendall(struct.pack("!II", 8 + len(params), 196608) + params)
        self.buf = b""
        self.wait(1)

    def wait(self, count):
        buf = self.buf
        pos = 0
        err = None
        while True:
            while len(buf) - pos < 5:
                chunk = self.s.recv(65536)
                if not chunk:
                    raise EOFError("server closed")
                buf = buf[pos:] + chunk
                pos = 0
            end = pos + 1 + int.from_bytes(buf[pos + 1:pos + 5], "big")
            while len(buf) < end:
                chunk = self.s.recv(65536)
                if not chunk:
                    raise EOFError("server closed")
                buf = buf[pos:] + chunk
                end -= pos
                pos = 0
            typ = buf[pos]
            if typ == 0x45:
                err = buf[pos + 5:end].replace(b"\0", b" | ").decode("utf-8", "replace")
            elif typ == 0x5A:
                count -= 1
                if count == 0:
                    self.buf = buf[end:]
                    if err:
                        raise RuntimeError(err)
                    return
            pos = end

    def run(self, data, ready=1):
        self.s.sendall(data)
        self.wait(ready)


ROWS = [100000, 25000]  # ts, tm: their slots in creation order


QUERIES = {
    "pk": ("SELECT id, val FROM ts WHERE id = $1", (23,)),
    "scan": ("SELECT COUNT(*) FROM tm WHERE grp = 3 OR val > 990000", ()),
}


def worker(port, mode, query, start, duration, seed, out):
    sql, types = QUERIES[query]
    c = Client(port)
    c.run(m_parse(b"q", sql, types) + msg(b"S"))
    rnd = random.Random(seed)
    stmts = [m_bes(b"q", (rnd.randint(1, 100000),)) if types else m_bes(b"q") for _ in range(4096)]
    begin, commit = m_query("BEGIN"), m_query("COMMIT")
    pipes = [begin + s + commit for s in stmts]
    c.run(stmts[0])
    while time.time() < start:
        pass
    lat = []
    cpu_start = time.process_time()
    pc = time.perf_counter
    end = pc() + duration
    i = 0
    if mode == "txn_long":
        c.run(begin)
    while True:
        t0 = pc()
        if t0 >= end:
            break
        if mode in ("auto", "txn_long"):
            c.run(stmts[i & 4095])
        elif mode == "txn":
            c.run(begin)
            c.run(stmts[i & 4095])
            c.run(commit)
        else:
            c.run(pipes[i & 4095], 3)
        lat.append(pc() - t0)
        i += 1
    if mode == "txn_long":
        c.run(commit)
    lat.sort()
    cpu = time.process_time() - cpu_start
    out.put({"n": i, "cpu_s": cpu, "p99_us": lat[min(len(lat) - 1, int(len(lat) * 0.99))] * 1e6 if lat else None})


def cpu_ticks(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[11]), int(fields[12])
    except (OSError, IndexError, ValueError):
        return None


def measure(port, mode, query, clients, duration, pid=None):
    out = mp.Queue()
    start = time.time() + 1.0
    procs = [mp.Process(target=worker, args=(port, mode, query, start, duration, 1000 + i, out)) for i in range(clients)]
    for p in procs:
        p.start()
    while time.time() < start:
        time.sleep(0.001)
    before = cpu_ticks(pid) if pid else None
    time.sleep(duration)
    after = cpu_ticks(pid) if pid else None
    results = [out.get(timeout=duration + 60) for _ in procs]
    for p in procs:
        p.join(30)
    n = sum(r["n"] for r in results)
    row = {"qps": round(n / duration), "p99_us": round(max(r["p99_us"] for r in results), 1)}
    if n:
        row["client_cpu_us"] = round(sum(r["cpu_s"] for r in results) * 1e6 / n, 2)
    if before and after and n:
        hz = os.sysconf("SC_CLK_TCK")
        row["server_user_us"] = round((after[0] - before[0]) / hz * 1e6 / n, 2)
        row["server_sys_us"] = round((after[1] - before[1]) / hz * 1e6 / n, 2)
    return row


def start_server(binary, extra, out, label):
    log = (out / f"{label}-server.log").open("w")
    caps = json.loads(subprocess.check_output([binary, "--capabilities"], text=True))
    rows = ROWS + [1] * (caps["tables"] - len(ROWS))
    workers = [] if "--workers" in extra else ["--workers", "4"]
    args = [binary, "--serve", "--memory", "--insecure-local", "--protocol", "postgres", "--port", "0",
            "--max-clients", "16", *workers, "--work-rows", "65536", "--result-rows", "2048",
            "--table-rows", ",".join(map(str, rows)), "--table-versions", ",".join(str(max(2, r * 2)) for r in rows), *extra]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=log, text=True)
    line = p.stdout.readline()
    m = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
    if not m:
        p.kill()
        raise RuntimeError(f"server start: {line!r}")
    return p, int(m.group(1)), log


def load(port):
    c = Client(port)
    for table, rows in (("ts", 100000), ("tm", 25000)):
        c.run(m_query(f"CREATE TABLE {table}(id INT PRIMARY KEY, k INT NOT NULL, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)"))
        step = 25000
        for lo in range(1, rows + 1, step):
            hi = min(rows, lo + step - 1)
            c.run(m_query(f"INSERT INTO {table} SELECT i, i % 5000, i % 7, (i * 7919) % 1000003, 'row-' || i FROM generate_series({lo}, {hi}) i"))
    c.s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", action="append", required=True)
    ap.add_argument("--duration", type=float, default=5.0)
    ap.add_argument("--trials", type=int, default=2)
    ap.add_argument("--out", required=True)
    ap.add_argument("--queries", default="pk,scan")
    ap.add_argument("--modes", default="auto,txn,txn_pipe,txn_long")
    ap.add_argument("--clients", default="1,8")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    engines = []
    for spec in a.engine:
        label, rest = spec.split("=", 1)
        binary, _, extra = rest.partition(":")
        engines.append((label, binary, extra.split()))
    rows = []
    for trial in range(1, a.trials + 1):
        order = engines if trial % 2 else list(reversed(engines))
        for label, binary, extra in order:
            server, port, log = start_server(binary, extra, out, label)
            try:
                load(port)
                for query in a.queries.split(","):
                    for mode in a.modes.split(","):
                        for clients in map(int, a.clients.split(",")):
                            r = measure(port, mode, query, clients, a.duration, server.pid)
                            row = dict(engine=label, trial=trial, query=query, mode=mode, clients=clients, **r)
                            print(json.dumps(row), flush=True)
                            rows.append(row)
                            (out / "blocks.json").write_text(json.dumps(rows, indent=1))
            finally:
                server.terminate()
                server.wait(30)
                log.close()
    try:
        cpu = subprocess.run(["lscpu"], capture_output=True, text=True).stdout
    except OSError:
        cpu = ""
    workers_note = "--workers 4 unless the engine sets it"
    model = next((l.split(":", 1)[1].strip() for l in cpu.splitlines() if l.startswith("Model name")), "")
    if not model:
        try:
            model = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip() or "?"
        except OSError:
            model = "?"
    lines = [f"### Reads in transaction blocks on {model}, {a.trials} trials of {a.duration:.0f} s, {workers_note}", "",
             "| engine | query | clients | auto q/s | txn q/s (vs auto) | txn_pipe q/s (vs auto) | txn_long q/s (vs auto) | p99 auto / txn_pipe us |",
             "|---|---|---|---|---|---|---|---|"]
    for label, _, _ in engines:
        for query in a.queries.split(","):
            for clients in map(int, a.clients.split(",")):
                med = {}
                p99 = {}
                for mode in ("auto", "txn", "txn_pipe", "txn_long"):
                    rs = [r for r in rows if r["engine"] == label and r["query"] == query and r["clients"] == clients and r["mode"] == mode]
                    med[mode] = statistics.median(r["qps"] for r in rs) if rs else 0
                    p99[mode] = statistics.median(r["p99_us"] for r in rs) if rs else 0
                auto = med["auto"] or 1
                lines.append(f"| {label} | {query} | {clients} | {med['auto']:,.0f} | {med['txn']:,.0f} ({med['txn'] / auto:.2f}) | "
                             f"{med['txn_pipe']:,.0f} ({med['txn_pipe'] / auto:.2f}) | {med['txn_long']:,.0f} ({med['txn_long'] / auto:.2f}) | "
                             f"{p99['auto']:.0f} / {p99['txn_pipe']:.0f} |")
    lines += ["", "CPU per iteration, us (server user / server sys / clients, median):", "",
              "| engine | query | clients | auto | txn | txn_pipe | txn_long |", "|---|---|---|---|---|---|---|"]
    for label, _, _ in engines:
        for query in a.queries.split(","):
            for clients in map(int, a.clients.split(",")):
                cells = []
                for mode in ("auto", "txn", "txn_pipe", "txn_long"):
                    rs = [r for r in rows if r["engine"] == label and r["query"] == query and r["clients"] == clients and r["mode"] == mode and "server_user_us" in r]
                    cells.append(f"{statistics.median(r['server_user_us'] for r in rs):.2f} / {statistics.median(r['server_sys_us'] for r in rs):.2f} / {statistics.median(r.get('client_cpu_us', 0) for r in rs):.2f}" if rs else "-")
                lines.append(f"| {label} | {query} | {clients} | " + " | ".join(cells) + " |")
    text = "\n".join(lines) + "\n"
    (out / "blocks.md").write_text(text)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text)


if __name__ == "__main__":
    main()
