"""Service lifecycle contracts (stdlib only): graceful shutdown, pid file,
readiness line, health probe and, on Windows as administrator, the service.

Build RAMSQL, then run python tools/test_lifecycle.py [--service]. Every
server uses --insecure-local on loopback with a NEW test-owned WAL in a
temporary directory. For each serving mode (inline PostgreSQL reactor, the
single multi-protocol loop, parallel reactors) it starts a durable server
with --pid-file, opens one client inside a transaction, one idle client and
one running pg_sleep, then sends SIGTERM (POSIX) or CTRL_BREAK_EVENT to the
server's own process group (Windows). Every client must end with FATAL
57P01, the server must exit 0 and remove its pid file, and a restart must
show the committed row and not the uncommitted one. Two signals at once end
the process immediately (status 1) and the WAL still recovers. --health
exits 0 against a running server and 1 once it is gone.

--service (Windows, administrator; GitHub's Windows runners qualify)
installs a temporary service with sc.exe, starts it, probes it, stops it and
checks the service log and exit code, then deletes the service.
"""

import argparse
import ctypes
import json
import os
from pathlib import Path
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from test_server import PG, U32, packet, query_packet
from postgres_profile import options as postgres_profile_options


WINDOWS = os.name == "nt"
assertions = 0


def check(condition, message="lifecycle contract failed"):
    global assertions
    assertions += 1
    if not condition:
        raise AssertionError(message)


def default_binary():
    return Path("sig-out/bin/ramsql.exe" if WINDOWS else "sig-out/bin/ramsql")


class Server:
    """A durable RAMSQL server in its own process group, with its output collected."""

    def __init__(self, binary, wal, pid_file=None, create=False, extra=()):
        self.binary = binary
        self.wal = wal
        self.pid_file = pid_file
        self.create = create
        self.extra = tuple(extra)
        self.stdout = []
        self.stderr = []
        self.lines = queue.Queue()

    def start(self):
        command = [str(self.binary), "--serve", "--insecure-local", "--data", str(self.wal),
                   *(["--create-data"] if self.create else []),
                   *(["--pid-file", str(self.pid_file)] if self.pid_file else []),
                   "--port", "0", "--idle-ms", "60000", "--max-clients", "8",
                   *postgres_profile_options(), *self.extra]
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                        bufsize=1, creationflags=flags, start_new_session=not WINDOWS)

        def pump(stream, sink, tag):
            for line in stream:
                sink.append(line.rstrip("\n"))
                self.lines.put((tag, line.rstrip("\n")))

        self.readers = [threading.Thread(target=pump, args=(self.process.stdout, self.stdout, "out"), daemon=True),
                        threading.Thread(target=pump, args=(self.process.stderr, self.stderr, "err"), daemon=True)]
        for reader in self.readers:
            reader.start()
        try:
            # stdout and stderr are separate pipes: wait for both lines.
            deadline = time.monotonic() + 60
            while True:
                ports = [int(match.group(1)) for line in self.stdout
                         if (match := re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)", line))]
                if ports and any("ready to accept connections" in line for line in self.stderr):
                    break
                check(self.process.poll() is None, f"server exited during startup: {self.stderr!r}")
                check(time.monotonic() < deadline, f"no listener or readiness line: {self.stdout!r} {self.stderr!r}")
                try:
                    self.lines.get(timeout=0.5)
                except queue.Empty:
                    pass
            check(len(ports) == 1, f"one PostgreSQL listener expected: {self.stdout!r}")
            self.port = ports[0]
        except BaseException:
            self.kill()
            raise
        return self

    def signal(self):
        if WINDOWS:
            os.kill(self.process.pid, signal.CTRL_BREAK_EVENT)
        else:
            self.process.send_signal(signal.SIGTERM)

    def wait(self, timeout=30):
        try:
            status = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=10)
            raise AssertionError(f"server did not exit after the shutdown request: {self.stderr!r}")
        for reader in self.readers:
            reader.join(timeout=5)
        return status

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)


def connect(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=15)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    pg = PG(sock)
    body = U32.pack(196608) + b"user\0ramsql\0database\0ramsql\0\0"
    sock.sendall(U32.pack(len(body) + 4) + body)
    messages = pg.ready()
    check((b"R", b"\0" * 4) in messages, f"trust login expected: {messages!r}")
    return pg


def fields(body):
    return dict((part[0:1], part[1:]) for part in body.split(b"\0") if part)


def ok(pg, sql, status=b"I"):
    messages = pg.query(sql)
    check(not [m for m in messages if m[0] == b"E"], f"{sql}: {messages!r}")
    check(messages[-1] == (b"Z", status), f"{sql}: status {messages[-1]!r}")
    return messages


def rows(messages):
    found = []
    for tag, body in messages:
        if tag != b"D":
            continue
        count = int.from_bytes(body[:2], "big")
        at, row = 2, []
        for _ in range(count):
            size = int.from_bytes(body[at:at + 4], "big", signed=True)
            at += 4
            row.append(None if size < 0 else body[at:at + size].decode())
            at += max(size, 0)
        found.append(tuple(row))
    return found


def terminated(pg):
    """Read to end of stream: the last message must be FATAL 57P01."""
    errors = []
    while True:
        try:
            tag, body = pg.message()
        except (EOFError, ConnectionResetError, ConnectionAbortedError):
            break
        if tag == b"E":
            errors.append(fields(body))
    check(errors, "no FATAL before the connection closed")
    last = errors[-1]
    check(last.get(b"C") == b"57P01" and last.get(b"V") == b"FATAL", f"FATAL 57P01 expected: {errors!r}")
    pg.sock.close()
    return last[b"M"].decode()


def health(binary, port, timeout_ms=3000):
    completed = subprocess.run([str(binary), "--health", "--host", "127.0.0.1", "--port", str(port),
                                "--timeout-ms", str(timeout_ms)], capture_output=True, text=True, timeout=60)
    return completed.returncode, completed.stdout.strip()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def graceful(binary, workdir, mode, extra):
    wal = workdir / f"{mode}.wal"
    pid_file = workdir / f"{mode}.pid"
    server = Server(binary, wal, pid_file, create=True, extra=extra).start()
    facts = {"mode": mode}
    try:
        check(pid_file.read_text().strip() == str(server.process.pid), "pid file holds the server's process id")
        # A second server cannot take the same pid file.
        second = subprocess.run([str(binary), "--serve", "--insecure-local", "--memory", "--port", "0",
                                 "--pid-file", str(pid_file), *postgres_profile_options()],
                                capture_output=True, text=True, timeout=60)
        check(second.returncode != 0 and "pid file" in second.stderr, f"second pid file owner refused: {second.stderr!r}")
        check(pid_file.read_text().strip() == str(server.process.pid), "the refused server left the pid file alone")
        status, line = health(binary, server.port)
        check(status == 0 and "accepting connections" in line, f"health while up: {status} {line!r}")

        writer = connect(server.port)
        ok(writer, "CREATE TABLE life (id INTEGER PRIMARY KEY, note TEXT)")
        ok(writer, "INSERT INTO life VALUES (1, 'committed')")
        ok(writer, "BEGIN", b"T")
        ok(writer, "INSERT INTO life VALUES (2, 'uncommitted')", b"T")
        idle = connect(server.port)
        sleeper = connect(server.port)
        sleeper.sock.sendall(query_packet("SELECT pg_sleep(30)"))
        time.sleep(0.3)
        started = time.monotonic()
        server.signal()
        messages = [terminated(pg) for pg in (writer, idle, sleeper)]
        check(all(m == "terminating connection due to administrator command" for m in messages), messages)
        status = server.wait()
        facts["shutdown_seconds"] = round(time.monotonic() - started, 3)
        check(status == 0, f"graceful exit status {status}: {server.stderr!r}")
        check(facts["shutdown_seconds"] < 10, f"pg_sleep was not interrupted: {facts}")
        source = "CTRL_BREAK_EVENT" if WINDOWS else "SIGTERM"
        check(any(f"shutdown requested ({source})" in line for line in server.stderr), f"stopping line: {server.stderr!r}")
        check(server.stderr[-1] == "ramsql: shutdown complete", f"final line: {server.stderr!r}")
        # Monitoring events on the graceful path: the request, then shutdown with its source.
        check(any(f" INFO shutdown_requested source={source} " in line for line in server.stderr), f"shutdown_requested event: {server.stderr!r}")
        check(any(f" INFO shutdown reason={source} " in line for line in server.stderr), f"shutdown event: {server.stderr!r}")
        check(not pid_file.exists(), "pid file removed on clean exit")
        status, line = health(binary, server.port, 1000)
        check(status == 1 and "no response" in line, f"health after exit: {status} {line!r}")
    finally:
        server.kill()

    reopened = Server(binary, wal, extra=extra).start()
    try:
        pg = connect(reopened.port)
        found = rows(ok(pg, "SELECT id, note FROM life ORDER BY id"))
        check(found == [("1", "committed")], f"committed row only after restart: {found!r}")
        pg.close()
        # Two requests at once: the second exits immediately; the WAL recovers.
        pg = connect(reopened.port)
        ok(pg, "INSERT INTO life VALUES (3, 'before immediate exit')")
        if WINDOWS:
            os.kill(reopened.process.pid, signal.CTRL_BREAK_EVENT)
            os.kill(reopened.process.pid, signal.CTRL_BREAK_EVENT)
        else:
            # Two different signals: a second pending SIGINT would merge
            # with the first (POSIX does not queue standard signals).
            os.kill(reopened.process.pid, signal.SIGTERM)
            os.kill(reopened.process.pid, signal.SIGINT)
        status = reopened.wait()
        check(status == 1, f"immediate exit status {status}: {reopened.stderr!r}")
        check(any("exiting immediately" in line for line in reopened.stderr), f"immediate notice: {reopened.stderr!r}")
        pg.sock.close()
    finally:
        reopened.kill()

    recovered = Server(binary, wal, extra=extra).start()
    try:
        pg = connect(recovered.port)
        found = rows(ok(pg, "SELECT id FROM life ORDER BY id"))
        check(found == [("1",), ("3",)], f"recovered after immediate exit: {found!r}")
        pg.close()
        recovered.signal()
        check(recovered.wait() == 0, f"idle graceful exit: {recovered.stderr!r}")
    finally:
        recovered.kill()
    return facts


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def sc(*arguments, allow_failure=False):
    completed = subprocess.run(["sc.exe", *arguments], capture_output=True, text=True, timeout=60)
    if not allow_failure:
        check(completed.returncode == 0, f"sc.exe {' '.join(arguments)}: {completed.stdout} {completed.stderr}")
    return completed.stdout


def service_state(name):
    output = sc("queryex", name)
    match = re.search(r"STATE\s*:\s*\d+\s+(\w+)", output)
    exit_code = re.search(r"WIN32_EXIT_CODE\s*:\s*(\d+)", output)
    return (match.group(1) if match else "UNKNOWN"), (int(exit_code.group(1)) if exit_code else None)


def wait_state(name, wanted, seconds=60):
    deadline = time.monotonic() + seconds
    while True:
        state, code = service_state(name)
        if state == wanted:
            return code
        check(time.monotonic() < deadline, f"service {name} stayed {state}, wanted {wanted}")
        time.sleep(0.5)


def windows_service(binary, workdir):
    check(WINDOWS and is_admin(), "--service needs Windows and an elevated (administrator) shell")
    # Outside the Service Control Manager --service explains itself.
    console = subprocess.run([str(binary), "--service", "--serve", "--insecure-local", "--memory", "--port", "0"],
                             capture_output=True, text=True, timeout=60)
    check(console.returncode == 1 and "Service Control Manager" in console.stderr, f"console --service: {console.stderr!r}")
    name = f"RamSQLLifecycle{os.getpid()}"
    port = free_port()
    log = workdir / "service.log"
    wal = workdir / "service.wal"
    command = (f'"{Path(binary).resolve()}" --service --service-log "{log}" --serve --insecure-local '
               f'--data "{wal}" --create-data --port {port} --max-clients 8 '
               + " ".join(postgres_profile_options()))
    sc("create", name, "binPath=", command, "start=", "demand")
    try:
        sc("start", name)
        wait_state(name, "RUNNING")
        status, line = health(binary, port)
        check(status == 0, f"health of the running service: {line!r}")
        pg = connect(port)
        ok(pg, "CREATE TABLE service_rows (id INTEGER PRIMARY KEY)")
        ok(pg, "INSERT INTO service_rows VALUES (1)")
        sc("stop", name)
        check(terminated(pg) == "terminating connection due to administrator command", "service session ended")
        code = wait_state(name, "STOPPED")
        check(code == 0, f"service exit code {code}")
        status, line = health(binary, port, 1000)
        check(status == 1, f"health after stop: {line!r}")
        text = log.read_text(errors="replace")
        check("ready to accept connections" in text, f"service log readiness: {text!r}")
        check("shutdown requested (SERVICE_CONTROL_STOP)" in text and "shutdown complete" in text, f"service log: {text!r}")
        # The stopped service's WAL holds the committed row.
        server = Server(binary, wal).start()
        try:
            pg = connect(server.port)
            check(rows(ok(pg, "SELECT id FROM service_rows")) == [("1",)], "service data reopened")
            pg.close()
            server.signal()
            check(server.wait() == 0, "reopened server stops")
        finally:
            server.kill()
    finally:
        sc("stop", name, allow_failure=True)
        sc("delete", name, allow_failure=True)
    return {"service": name, "log_bytes": log.stat().st_size}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", type=Path, default=default_binary())
    parser.add_argument("--service", action="store_true", help="also install, start and stop a Windows service (administrator)")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    check(args.binary.exists(), f"build RAMSQL first: {args.binary}")
    report = {"suite": "lifecycle", "os": sys.platform, "modes": []}
    with tempfile.TemporaryDirectory(prefix="ramsql-lifecycle-") as scratch:
        workdir = Path(scratch)
        status, line = health(args.binary, free_port(), 500)
        check(status == 1 and "no response" in line, f"health without a server: {status} {line!r}")
        bad = subprocess.run([str(args.binary), "--health", "--port", "notaport"], capture_output=True, text=True, timeout=60)
        check(bad.returncode == 2, f"bad health arguments exit 2: {bad.returncode}")
        for mode, extra in (("inline", ("--workers", "1")),
                            ("loop", ("--workers", "1", "--mysql-port", "0")),
                            ("parallel", ("--workers", "2"))):
            report["modes"].append(graceful(args.binary, workdir, mode, extra))
        if args.service:
            report["windows_service"] = windows_service(args.binary, workdir)
    report["assertions"] = assertions
    report["pass"] = True
    text = json.dumps(report)
    if args.report:
        args.report.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
