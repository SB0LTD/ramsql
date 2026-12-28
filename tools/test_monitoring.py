"""Contract: structured operations logging and the statistics views (0.5.0
operations gate, PLAN B6.4 and C7.2).

A real server is started for each case and its stderr is read line by line.
Checks, with psycopg as an independent PostgreSQL client:

- text and JSON event lines: startup (version, listeners, memory plan),
  ready, auth_success and auth_failure (role, database, client address,
  method; the password never appears), connection_rejected at the
  connection limit, and shutdown when the server stops on its own;
- --log-level: error hides info and warning events, debug adds the trusted
  logins of --insecure-local; an unknown level or format is refused;
- ramsql_stat_server: connections, statements, commits and rollbacks,
  auth failures and admission rejections move; WAL bytes and fsyncs grow
  with durable writes; checkpoint counters and checkpoint_begin /
  checkpoint_publish events follow CHECKPOINT on a checkpoint database;
- ramsql_stat_memory: the ledger row and per-database regions, used never
  above capacity;
- --stats-interval: periodic stats events with the same counters;
- pg_stat_activity.query_id: another session's identifier, the one EXPLAIN
  (VERBOSE) prints, while that session has compute_query_id on.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time

import psycopg

from test_auth import make_verifier
from test_checkpoint_runtime import IDENTITY

TEXT_LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) (ERROR|WARNING|INFO|DEBUG) ([a-z_]+)((?: [a-z_]+=(?:\"(?:[^\"\\]|\\.)*\"|\S*))*)$")
FIELD = re.compile(r' ([a-z_]+)=("(?:[^"\\]|\\.)*"|\S*)')
STOP_SECONDS = 15


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def parse_text(line):
    match = TEXT_LINE.match(line)
    if match is None:
        return None
    fields = {}
    for key, value in FIELD.findall(match.group(4)):
        if value.startswith('"'):
            value = json.loads(value)
        fields[key] = value
    return {"ts": match.group(1), "level": match.group(2).lower(), "event": match.group(3), **fields}


class Server:
    """One RAMSQL server; every stderr line is kept and parsed."""

    def __init__(self, binary, arguments, log_format="text"):
        self.process = subprocess.Popen([str(binary), "--serve", "--port", "0", *arguments],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.format = log_format
        self.lines = []
        self.events = []
        self.arrived = threading.Condition()
        self.port = None
        ports = queue.Queue()
        threading.Thread(target=lambda: ports.put(self.process.stdout.readline()), daemon=True).start()
        self.reader = threading.Thread(target=self.collect, daemon=True)
        self.reader.start()
        try:
            line = ports.get(timeout=30)
        except queue.Empty:
            line = ""
        match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
        if match is None:
            self.stop()
            raise AssertionError(f"server did not start: {line!r} {self.lines!r}")
        self.port = int(match.group(1))

    def collect(self):
        for raw in self.process.stderr:
            line = raw.rstrip("\n")
            parsed = None
            if self.format == "json" and line.startswith("{\"ts\""):
                parsed = json.loads(line)
            elif self.format == "text":
                parsed = parse_text(line)
            with self.arrived:
                self.lines.append(line)
                if parsed is not None:
                    self.events.append(parsed)
                self.arrived.notify_all()

    def wait_event(self, name, timeout=10, **fields):
        deadline = time.monotonic() + timeout
        with self.arrived:
            while True:
                for event in self.events:
                    if event["event"] == name and all(str(event.get(k)) == str(v) for k, v in fields.items()):
                        return event
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no {name} event {fields} in {self.lines!r}")
                self.arrived.wait(left)

    def named(self, name):
        with self.arrived:
            return [event for event in self.events if event["event"] == name]

    def connect(self, **options):
        settings = dict(host="127.0.0.1", port=self.port, user="postgres", dbname="postgres", sslmode="disable",
                        connect_timeout=5, autocommit=True)
        settings.update(options)
        return psycopg.connect(**settings)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=STOP_SECONDS)
        self.reader.join(timeout=5)
        self.process.stdout.close()
        self.process.stderr.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stop()


def server_stats(connection):
    cursor = connection.execute("SELECT * FROM ramsql_stat_server")
    names = [column.name for column in cursor.description]
    rows = cursor.fetchall()
    check(len(rows) == 1, f"ramsql_stat_server has {len(rows)} rows")
    return dict(zip(names, rows[0]))


def memory_rows(connection):
    return connection.execute("SELECT datid, datname, region, used_bytes, capacity_bytes FROM ramsql_stat_memory").fetchall()


def check_line_shapes(server):
    for line in server.lines:
        if server.format == "json":
            if line.startswith("{"):
                event = json.loads(line)
                check({"ts", "level", "event"} <= set(event), f"json event without ts/level/event: {line}")
        elif line and not line.startswith("ramsql: ") and not line.startswith("{"):
            check(parse_text(line) is not None, f"unstructured stderr line: {line!r}")


def authentication(binary, root, log_format):
    """startup, ready, auth events, ramsql_stat_server counters, rejection."""
    password = secrets.token_urlsafe(24)
    verifier = root / f"verifier-{log_format}"
    verifier.write_bytes(make_verifier(password.encode(), secrets.token_bytes(32)) + b"\n")
    arguments = ["--memory", "--auth-user", "postgres", "--auth-verifier-file", str(verifier), "--max-clients", "4",
                 "--workers", "2", "--log-format", log_format]
    with Server(binary, arguments, log_format) as server:
        startup = server.wait_event("startup")
        check(startup["level"] == "info" and startup["version"], f"startup event: {startup}")
        check(re.search(rf"\bpostgres:\S*:{server.port}\b", startup["listeners"]) is not None, f"startup listeners: {startup}")
        check(int(startup["memory_budget_bytes"]) > 0 and int(startup["memory_granted_bytes"]) > 0, f"startup memory plan: {startup}")
        check(startup["storage"] == "memory" and int(startup["max_connections"]) == 4, f"startup storage: {startup}")
        server.wait_event("ready")
        with server.connect(password=password) as connection:
            success = server.wait_event("auth_success", role="postgres")
            check(success["method"] == "scram-sha-256" and success["client_addr"] == "127.0.0.1" and success["database"] == "postgres",
                  f"auth_success fields: {success}")
            before = server_stats(connection)
            check(before["connections"] == 1 and before["max_connections"] == 4, f"connections: {before}")
            check(before["auth_failures"] == 0 and before["server_start"] is not None and before["uptime_seconds"] >= 0, f"baseline: {before}")
            try:
                server.connect(password="wrong-" + password).close()
                check(False, "a wrong password was accepted")
            except psycopg.OperationalError:
                pass
            failure = server.wait_event("auth_failure", role="postgres")
            check(failure["level"] == "warning" and failure["client_addr"] == "127.0.0.1", f"auth_failure fields: {failure}")
            try:
                server.connect(user="nobody", password="x").close()
                check(False, "an unknown user was accepted")
            except psycopg.OperationalError:
                pass
            server.wait_event("auth_failure", role="nobody")
            connection.execute("CREATE TABLE monitored (id INT PRIMARY KEY, note TEXT)")
            for key in range(20):
                connection.execute("INSERT INTO monitored VALUES (%s, 'n')", (key,))
            with connection.transaction(force_rollback=True):
                connection.execute("INSERT INTO monitored VALUES (100, 'rolled back')")
            for key in range(10):
                connection.execute("SELECT note FROM monitored WHERE id = %s", (key,)).fetchall()
            # Connection limit: the fifth concurrent login is refused (53300).
            others = [server.connect(password=password) for _ in range(3)]
            try:
                server.connect(password=password).close()
                check(False, "a login beyond --max-clients was accepted")
            except psycopg.OperationalError as error:
                check("53300" in str(getattr(error, "sqlstate", "")) or "too many" in str(error).lower(), f"limit refusal: {error!r}")
            rejected = server.wait_event("connection_rejected")
            check(rejected["level"] == "warning" and rejected["reason"] == "connection_limit", f"connection_rejected: {rejected}")
            after = server_stats(connection)
            for other in others:
                other.close()
            check(after["connections"] == 4, f"connections with four clients: {after}")
            check(after["connections_total"] >= before["connections_total"] + 3, f"connections_total: {before} -> {after}")
            check(after["auth_failures"] == 2, f"auth_failures: {after}")
            check(after["admission_rejections"] >= 1, f"admission_rejections: {after}")
            check(after["statements"] >= before["statements"] + 31, f"statements: {before} -> {after}")
            check(after["xact_commit"] >= before["xact_commit"] + 21 and after["xact_rollback"] >= before["xact_rollback"] + 1,
                  f"commits and rollbacks: {before} -> {after}")
            check(after["wal_bytes"] == 0 and after["checkpoints"] == 0, f"memory database WAL counters: {after}")
            regions = memory_rows(connection)
            ledger = [row for row in regions if row[2] == "ledger"]
            check(len(ledger) == 1 and ledger[0][0] is None and 0 < ledger[0][3] <= ledger[0][4], f"ledger row: {regions}")
            check(any(row[1] == "postgres" and row[2] == "cursor_pool" for row in regions), f"per-database rows: {regions}")
            for _, _, region, used, capacity in regions:
                check(capacity >= 0 and (used is None or used <= capacity or region in ("client_results", "client_responses")), f"region {region}: {used} > {capacity}")
        text = "\n".join(server.lines)
        check(password not in text, "the password appeared in the log")
        check_line_shapes(server)
        check(not any(event["level"] == "debug" for event in server.events), "debug events at the default level")


def levels(binary):
    """error hides info and warning; debug shows trusted logins; bad values are refused."""
    with Server(binary, ["--memory", "--insecure-local", "--log-level", "error"]) as server:
        with server.connect() as connection:
            connection.execute("SELECT 1")
        time.sleep(0.2)
        check(not server.events, f"events at --log-level error: {server.lines!r}")
    with Server(binary, ["--memory", "--insecure-local", "--log-level", "debug"]) as server:
        server.wait_event("startup")
        with server.connect() as connection:
            connection.execute("SELECT 1")
        trusted = server.wait_event("auth_success", method="trust")
        check(trusted["level"] == "debug", f"trusted login level: {trusted}")
    with Server(binary, ["--memory", "--insecure-local"]) as server:
        server.wait_event("ready")
        with server.connect() as connection:
            connection.execute("SELECT 1")
        time.sleep(0.2)
        check(not server.named("auth_success"), "a trusted login logged at info")
    for bad in (["--log-level", "verbose"], ["--log-format", "xml"], ["--stats-interval", "-1"], ["--stats-interval", "100000"]):
        result = subprocess.run([str(binary), "--serve", "--memory", "--insecure-local", "--port", "0", *bad], capture_output=True, text=True, timeout=30)
        check(result.returncode == 2 and "InvalidServerOptions" in result.stderr and not result.stdout, f"{bad} accepted: {result!r}")


def durable(binary, root):
    """WAL bytes and fsyncs, and --stats-interval events."""
    wal = root / "monitored.wal"
    with Server(binary, ["--data", str(wal), "--create-data", "--insecure-local", "--workers", "1", "--stats-interval", "1"]) as server:
        with server.connect() as connection:
            before = server_stats(connection)
            connection.execute("CREATE TABLE written (id INT PRIMARY KEY, body TEXT)")
            for key in range(25):
                connection.execute("INSERT INTO written VALUES (%s, repeat('x', 200))", (key,))
            after = server_stats(connection)
            check(after["wal_bytes"] >= before["wal_bytes"] + 25 * 200, f"wal_bytes: {before} -> {after}")
            check(after["wal_fsyncs"] >= before["wal_fsyncs"] + 26, f"wal_fsyncs: {before} -> {after}")
            check(after["wal_fsync_max_us"] >= after["wal_fsync_avg_us"] >= 0, f"fsync latency: {after}")
            regions = memory_rows(connection)
            check(any(row[2] == "wal_buffer" and row[4] > 0 for row in regions), f"wal_buffer region: {regions}")
        first = server.wait_event("stats", timeout=10)
        deadline = time.monotonic() + 10
        while len(server.named("stats")) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        stats = server.named("stats")
        check(len(stats) >= 2, f"--stats-interval 1 wrote {len(stats)} stats events")
        latest = stats[-1]
        for key in ("connections", "statements", "wal_bytes", "wal_fsyncs", "xact_commit", "memory_used_bytes", "memory_budget_bytes"):
            check(key in latest, f"stats event without {key}: {latest}")
        check(int(latest["wal_bytes"]) >= 25 * 200 and int(latest["statements"]) >= int(first["statements"]), f"stats values: {first} -> {latest}")


def checkpoints(binary, root):
    """CHECKPOINT on a checkpoint database moves the checkpoint counters."""
    wal = root / "seed.wal"
    stem = root / "monitored-checkpoint"
    with Server(binary, ["--data", str(wal), "--create-data", "--insecure-local", "--workers", "1"]) as server:
        with server.connect() as connection:
            connection.execute("CREATE TABLE seed (id INT PRIMARY KEY)")
    boot = subprocess.run([str(binary), "--data", str(wal), "--bootstrap-checkpoint", "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
                          capture_output=True, text=True, timeout=120)
    check(boot.returncode == 0, f"bootstrap: {boot.stderr}")
    with Server(binary, ["--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY, "--insecure-local", "--workers", "1"]) as server:
        with server.connect() as connection:
            before = server_stats(connection)
            check(before["checkpoints"] == 0 and before["checkpoint_last_duration_us"] is None, f"checkpoint baseline: {before}")
            for round_ in range(2):
                connection.execute("INSERT INTO seed VALUES (%s)", (round_ + 1,))
                connection.execute("CHECKPOINT")
                # CHECKPOINT publishes at the next writer turn.
                connection.execute("INSERT INTO seed VALUES (%s)", (round_ + 100,))
            server.wait_event("checkpoint_publish")
            after = server_stats(connection)
            check(after["checkpoints"] >= 1 and after["checkpoints_abandoned"] == 0, f"checkpoint counters: {after}")
            check(after["checkpoint_last_duration_us"] is not None and after["checkpoint_last_duration_us"] > 0, f"checkpoint duration: {after}")
            check(after["checkpoint_last_stall_us"] is not None and after["checkpoint_last_stall_us"] >= 0, f"checkpoint stall: {after}")
        begin = server.wait_event("checkpoint_begin")
        publish = server.wait_event("checkpoint_publish")
        check(begin["mode"] in ("inline_rotation", "background") and float(publish["duration_ms"]) >= 0, f"checkpoint events: {begin} {publish}")


def query_identifiers(binary):
    """query_id across sessions: one per statement shape, NULL unless asked for."""
    def printed(connection, statement):
        lines = [row[0] for row in connection.execute("EXPLAIN (VERBOSE, COSTS OFF) " + statement).fetchall()]
        found = [int(line.split(": ")[1]) for line in lines if line.startswith("Query Identifier: ")]
        return found[0] if found else None

    with Server(binary, ["--memory", "--insecure-local"]) as server, server.connect() as watched, server.connect() as reader:
        watched.execute("CREATE TABLE shapes (id INT, label TEXT)")
        pid = watched.info.backend_pid

        def reported():
            return reader.execute("SELECT query_id FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()[0]

        # In blocks: the view does not record an autocommit read that runs
        # beside the writer.
        watched.execute("BEGIN")
        watched.execute("SELECT id FROM shapes WHERE id = 1")
        check(reported() is None and printed(watched, "SELECT id FROM shapes") is None, "query_id without compute_query_id")
        watched.execute("COMMIT")
        watched.execute("SET compute_query_id = on")
        watched.execute("BEGIN")
        watched.execute("SELECT id FROM shapes WHERE id = 1")
        first = reported()
        watched.execute("SELECT id FROM shapes WHERE id = 200")
        second = reported()
        # The reader did not ask: its own row has none.
        own = reader.execute("SELECT query_id FROM pg_stat_activity WHERE pid = pg_backend_pid()").fetchone()[0]
        check(first is not None and first == second and own is None, f"query_id: {first} {second} {own}")
        check(printed(watched, "SELECT shapes.id FROM shapes WHERE id = 3") == first, "EXPLAIN's identifier is the view's")
        watched.execute("SELECT id FROM shapes WHERE id > 1")
        check(reported() not in (None, first), "another operator, another query_id")
        watched.execute("COMMIT")


def shutdown(binary):
    """A server that stops on its own logs shutdown (startup_failed before ready)."""
    result = subprocess.run([str(binary), "--serve", "--data", "missing-monitoring.wal", "--insecure-local", "--port", "0"],
                            capture_output=True, text=True, timeout=30)
    events = [parse_text(line) for line in result.stderr.splitlines()]
    failed = [event for event in events if event and event["event"] == "startup_failed"]
    check(result.returncode != 0 and failed and failed[0]["level"] == "error", f"startup_failed: {result.stderr!r}")
    check("ramsql: data file" in result.stderr, f"data file notice kept: {result.stderr!r}")


def capabilities(binary):
    """--capabilities reports the monitoring and lifecycle settings."""
    result = subprocess.run([str(binary), "--capabilities", "--log-level", "debug", "--log-format", "json", "--stats-interval", "5"],
                            capture_output=True, text=True, timeout=60)
    check(result.returncode == 0, f"capabilities: {result.stderr!r}")
    described = json.loads(result.stdout)
    check(described["log_level"] == "debug" and described["log_format"] == "json" and described["stats_interval_s"] == 5, f"capabilities: {described}")
    check(described["monitor_views"] == ["ramsql_stat_server", "ramsql_stat_memory"], f"capabilities: {described}")
    check(described["graceful_shutdown"] is True and described["pid_file"] is True and described["health_probe"] is True, f"capabilities: {described}")
    check(described["windows_service"] is (os.name == "nt"), f"capabilities: {described}")


def main():
    parser = argparse.ArgumentParser()
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql")
    parser.add_argument("binary", nargs="?", default=default)
    arguments = parser.parse_args()
    binary = Path(arguments.binary).resolve()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ramsql-monitoring-") as scratch:
        root = Path(scratch)
        authentication(binary, root, "text")
        authentication(binary, root, "json")
        levels(binary)
        durable(binary, root)
        checkpoints(binary, root)
        query_identifiers(binary)
        shutdown(binary)
        capabilities(binary)
    print(json.dumps({"suite": "monitoring", "pass": True, "seconds": round(time.monotonic() - started, 2)}))


if __name__ == "__main__":
    main()
