"""Crash/restart, exclusive writer and corrupt-WAL server contracts (stdlib only).

Build RAMSQL, then run python tools/test_persistence.py. Every process uses
--insecure-local on loopback with a NEW test-owned WAL under sig-out. A crash is
an unconditional process kill after PostgreSQL acknowledged a durable commit.
Artifacts are retained for inspection; existing user databases are never opened.
"""

import argparse
from collections import deque
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import socket
import struct
import subprocess
import threading
import time
import zlib

import test_server as wire
from postgres_profile import options as postgres_profile_options


assertions = 0
cases = 0


def check(condition, message="persistence contract failed"):
    global assertions
    assertions += 1
    if not condition:
        raise AssertionError(message)


class DurableServer:
    def __init__(self, binary, wal, create=False, cwd=None, prepared=0, *, storage_options=()):
        self.binary = binary
        self.wal = wal
        self.create = create
        self.cwd = cwd
        self.prepared = prepared
        self.storage_options = storage_options
        self.process = None
        self.errors = deque(maxlen=40)
        self.port = None

    def command(self):
        return [str(self.binary), "--serve", "--insecure-local", "--data", str(self.wal),
                *(["--create-data"] if self.create else []),
                *(["--max-prepared-transactions", str(self.prepared)] if self.prepared else []),
                "--port", "0", "--idle-ms", "30000", "--max-clients", "8", *postgres_profile_options(), *self.storage_options]

    def __enter__(self):
        self.process = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, bufsize=1, cwd=self.cwd)
        output = queue.Queue()
        self.output_reader = threading.Thread(
            target=lambda: output.put(self.process.stdout.readline()), daemon=True)
        self.output_reader.start()

        def collect_errors():
            for line in self.process.stderr:
                self.errors.append(line.rstrip())

        self.error_reader = threading.Thread(target=collect_errors, daemon=True)
        self.error_reader.start()
        try:
            line = output.get(timeout=30)
            match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
            check(match is not None, f"startup failed: {line!r}; errors={list(self.errors)!r}")
            self.port = int(match.group(1))
            check(0 < self.port <= 65535, "no ephemeral PostgreSQL listener")
            return self
        except BaseException:
            self.crash()
            raise

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        pg = wire.PG(sock)
        try:
            pg.startup()
            return pg
        except BaseException:
            sock.close()
            raise

    def crash(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.kill()  # SIGKILL on POSIX; TerminateProcess on Windows.
        self.process.wait(timeout=10)
        self.output_reader.join(timeout=2)
        self.error_reader.join(timeout=2)
        self.process.stdout.close()
        self.process.stderr.close()

    def __exit__(self, *_):
        self.crash()


def refuse(binary, wal, expected, prepared=0, *, storage_options=()):
    global cases
    completed = subprocess.run(DurableServer(binary, wal, prepared=prepared, storage_options=storage_options).command(), capture_output=True,
                               text=True, timeout=15)
    check(completed.returncode != 0, "unsafe WAL startup succeeded")
    check("RAMSQL postgres" not in completed.stdout, "listener bound before WAL validation")
    check(any(name in completed.stderr for name in expected),
          f"wrong refusal reason: {completed.stderr!r}")
    cases += 1


def offline_backup(binary, source, target, expected_error=None):
    global cases
    completed = subprocess.run([str(binary), "--data", str(source), "--backup-to", str(target)],
                               capture_output=True, text=True, timeout=20)
    check("RAMSQL postgres" not in completed.stdout, "offline backup opened a listener")
    if expected_error is None:
        check(completed.returncode == 0, f"backup failed: {completed.stderr!r}")
        check(target.is_file(), "successful backup did not publish a destination")
    else:
        check(completed.returncode != 0, "unsafe offline backup succeeded")
        check(any(name in completed.stderr for name in expected_error),
              f"wrong backup refusal: {completed.stderr!r}")
    cases += 1


def assert_database(server, expected):
    pg = server.connect()
    try:
        pg.ok("SELECT * FROM durable ORDER BY id", expected)
    finally:
        pg.close()


def same_path(reported, expected):
    check(os.path.isabs(reported), f"data file path is not absolute: {reported!r}")
    check(os.path.normcase(os.path.realpath(reported)) == os.path.normcase(os.path.realpath(expected)),
          f"data file path {reported!r} is not {str(expected)!r}")


def data_notice(server, kind):
    """Return the absolute path from the startup notice ('opened' or 'created')."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for line in list(server.errors):
            match = re.fullmatch(r"ramsql: data file (.+) \((opened|created)\)", line)
            if match:
                check(match.group(2) == kind, f"expected a {kind} data file: {line!r}")
                return match.group(1)
        time.sleep(0.01)
    check(False, f"no data file notice: {list(server.errors)!r}")


def refuse_missing(command, missing, cwd=None):
    """Without --create-data a missing data file fails before any listener."""
    global cases
    completed = subprocess.run(command, capture_output=True, text=True, timeout=15, cwd=cwd)
    check(completed.returncode != 0, f"missing data file started a database: {completed.stdout!r}")
    check("RAMSQL postgres" not in completed.stdout, "listener bound for a missing data file")
    check("DataFileMissing" in completed.stderr and "--create-data" in completed.stderr,
          f"unclear missing data file refusal: {completed.stderr!r}")
    match = re.search(r"ramsql: data file (.+) does not exist", completed.stderr)
    check(match is not None, f"refusal does not name the data file: {completed.stderr!r}")
    same_path(match.group(1), missing)
    check(not Path(missing).exists(), "refused startup created the data file")
    cases += 1


def data_file_creation(binary, artifacts):
    """SRV-01: only --create-data creates a durable data file."""
    global cases
    # A typo in the file or directory name never becomes a new database.
    typo = artifacts / "typo-database.wal"
    refuse_missing(DurableServer(binary, typo).command(), typo)
    absent_directory = artifacts / "no-such-directory" / "database.wal"
    refuse_missing(DurableServer(binary, absent_directory).command(), absent_directory)
    check(not absent_directory.parent.exists(), "refused startup created a directory")
    # The default relative ramsql.wal in a wrong working directory is refused,
    # reported as the absolute path it resolved to, and not created.
    elsewhere = artifacts / "wrong-cwd"
    elsewhere.mkdir()
    default_data = [str(binary), "--serve", "--insecure-local", "--port", "0", "--max-clients", "8"]
    refuse_missing(default_data, elsewhere / "ramsql.wal", cwd=elsewhere)
    check(not any(elsewhere.iterdir()), "default data path created a file")
    # An existing path that cannot be opened as a WAL (a directory, or a FIFO
    # on POSIX) fails promptly, is never called missing and is left untouched.
    unusable = [artifacts / "directory.wal"]
    unusable[0].mkdir()
    if hasattr(os, "mkfifo"):
        unusable.append(artifacts / "fifo.wal")
        os.mkfifo(unusable[1])
    for path in unusable:
        for create in (False, True):
            completed = subprocess.run(DurableServer(binary, path, create=create).command(),
                                       capture_output=True, text=True, timeout=15)
            check(completed.returncode != 0 and "RAMSQL postgres" not in completed.stdout,
                  f"unusable data path started a database: {path}")
            check("does not exist" not in completed.stderr and "DataFileMissing" not in completed.stderr
                  and "(created)" not in completed.stderr, f"unusable data path called missing: {completed.stderr!r}")
        cases += 1
    check(not any(unusable[0].iterdir()), "directory data path was modified")
    # --create-data creates the missing file, which accepts a durable write.
    created = artifacts / "created.wal"
    with DurableServer(binary, created, create=True) as server:
        same_path(data_notice(server, "created"), created)
        pg = server.connect()
        try:
            pg.ok("CREATE TABLE durable (id INTEGER PRIMARY KEY, value TEXT)")
            pg.ok("INSERT INTO durable VALUES (1, 'created')")
        finally:
            pg.close()
    check(created.is_file() and created.stat().st_size > 0, "created data file holds no commit")
    cases += 1
    # A restart without the flag reopens that file with its data intact.
    with DurableServer(binary, created) as server:
        same_path(data_notice(server, "opened"), created)
        assert_database(server, [["1", "created"]])
    cases += 1
    # --create-data on an existing file opens it and never recreates it.
    with DurableServer(binary, created, create=True) as server:
        same_path(data_notice(server, "opened"), created)
        assert_database(server, [["1", "created"]])
    cases += 1
    # A relative --data resolves against the server's working directory.
    workdir = artifacts / "relative-cwd"
    (workdir / "nested").mkdir(parents=True)
    relative = os.path.join("nested", "relative.wal")
    refuse_missing(DurableServer(binary, relative).command(), workdir / relative, cwd=workdir)
    with DurableServer(binary, relative, create=True, cwd=workdir) as server:
        same_path(data_notice(server, "created"), workdir / relative)
    check((workdir / relative).is_file(), "relative data file was not created in the server directory")
    with DurableServer(binary, relative, cwd=workdir) as server:
        same_path(data_notice(server, "opened"), workdir / relative)
    cases += 1


def record(sequence, sql, kind=2):
    statement = sql.encode("utf-8")
    payload = struct.pack("<I", len(statement)) + statement
    return batch_record(sequence, payload, kind)


def batch_record(sequence, payload, kind=2):
    header = bytearray(struct.pack("<8sHHIQII", b"RAMSQLW1", 1, kind, len(payload), sequence, 0, 0))
    struct.pack_into("<I", header, 24, zlib.crc32(header))
    trailer = struct.pack("<I4sQ", zlib.crc32(payload), b"CMIT", sequence)
    return bytes(header) + payload + trailer


def change_payload(*ops):
    """Kind-3 change record: version 1, flags 0, op count, then op bytes."""
    return struct.pack("<HHI", 1, 0, len(ops)) + b"".join(ops)


def wal_bytes(path):
    """The WAL's records. A running server keeps a zero-filled reserve after
    them (wal_reserve_bytes) that a kill leaves behind; recovery reads it as
    the end of the log. Only an all-zero remainder at a frame boundary is
    dropped: any other tail is returned as it is."""
    data = path.read_bytes()
    end = 0
    while end + 48 <= len(data) and data[end:end + 8] == b"RAMSQLW1":
        end += 48 + struct.unpack_from("<I", data, end + 12)[0]
    return data[:end] if end < len(data) and not any(data[end:]) else data


def record_kinds(data):
    position = 0
    kinds = []
    while position < len(data):
        kind, length = struct.unpack_from("<HI", data, position + 10)
        kinds.append(kind)
        position += 48 + length
    return kinds


def last_record_start(data):
    position = 0
    start = 0
    while position < len(data):
        check(data[position:position + 8] == b"RAMSQLW1", "unknown WAL magic")
        length = struct.unpack_from("<I", data, position + 12)[0]
        start = position
        position += 48 + length
    check(position == len(data), "unexpected WAL framing")
    return start


def last_sequence(data):
    position = 0
    sequence = 0
    while position < len(data):
        check(data[position:position + 8] == b"RAMSQLW1", "unknown WAL magic")
        length, sequence = struct.unpack_from("<IQ", data, position + 12)
        position += 48 + length
    check(position == len(data), "unexpected WAL framing")
    return sequence


def concurrent_sequence_crash(binary, artifacts):
    """Kill with the log-ahead owner live, immediately after consumer ACK."""
    global cases
    for descending in (False, True):
        for variant in ("select", "insert"):
            wal = artifacts / (("sequence-desc-" if descending else "sequence-asc-") + variant + ".wal")
            with DurableServer(binary, wal, create=True) as server:
                owner, consumer = server.connect(), server.connect()
                try:
                    owner.ok("CREATE SEQUENCE shared_seq" + (" INCREMENT BY -1" if descending else ""))
                    owner.ok("CREATE TABLE issued (id BIGINT PRIMARY KEY)")
                    owner.ok("BEGIN", status=b"T")
                    owner.ok("SELECT nextval('shared_seq')", [["-1" if descending else "1"]], status=b"T")
                    # A bare SELECT commit must protect its result too.
                    consumer.ok("SELECT nextval('shared_seq')", [["-2" if descending else "2"]])
                    if variant == "insert":
                        consumer.ok("INSERT INTO issued VALUES (nextval('shared_seq')) RETURNING id", [["-3" if descending else "3"]])
                    server.crash()
                finally:
                    owner.close(terminate=False)
                    consumer.close(terminate=False)
            with DurableServer(binary, wal) as server:
                pg = server.connect()
                try:
                    pg.ok("SELECT id FROM issued", [["-3" if descending else "3"]] if variant == "insert" else [])
                    pg.ok("SELECT nextval('shared_seq')", [["-34" if descending else "34"]])
                finally:
                    pg.close()
            cases += 1


def prepared_transactions(binary, artifacts, *, storage_options=()):
    global cases
    wal = artifacts / "prepared.wal"
    scan = "SELECT id,amount FROM ledger ORDER BY id"
    precommit = [["1", "10"], ["2", "20"], ["3", "30"], ["5", "51"]]
    committed = [["1", "12"], ["2", "20"], ["4", "40"], ["5", "51"]]

    def command(pg, source, expected):
        result = pg.ok(source)
        check([body for tag, body in result if tag == b"C"] == [expected + b"\0"], source)

    with DurableServer(binary, wal, create=True, prepared=3, storage_options=storage_options) as server:
        admin, owner = server.connect(), server.connect()
        try:
            admin.ok("CREATE TABLE ledger(id INT PRIMARY KEY, amount INT)")
            if storage_options:
                wire.expect_error(admin.query("ALTER TABLE ledger ADD COLUMN unused INT"), "0A000")
            admin.ok("INSERT INTO ledger VALUES (1,10),(2,20),(3,30),(5,50)")
            admin.ok("CREATE ROLE tx_owner")
            admin.ok("CREATE ROLE tx_other")
            admin.ok("GRANT SELECT, INSERT, UPDATE, DELETE ON ledger TO tx_owner")
            owner.ok("SET ROLE tx_owner")
            owner.ok("BEGIN", status=b"T")
            owner.ok("SELECT id FROM ledger WHERE id=2 FOR SHARE", [["2"]], status=b"T")
            owner.ok("UPDATE ledger SET amount=11 WHERE id=1", status=b"T")
            owner.ok("UPDATE ledger SET amount=12 WHERE id=1", status=b"T")
            owner.ok("DELETE FROM ledger WHERE id=3", status=b"T")
            owner.ok("INSERT INTO ledger VALUES (4,40)", status=b"T")
            command(owner, "PREPARE TRANSACTION 'Mixed''Case'", b"PREPARE TRANSACTION")
            admin.ok("BEGIN", status=b"T")
            admin.ok("INSERT INTO ledger VALUES (8,80)", status=b"T")
            command(admin, "PREPARE TRANSACTION 'discard'", b"PREPARE TRANSACTION")
            admin.ok("UPDATE ledger SET amount=51 WHERE id=5")
            admin.ok(scan, precommit)
            wire.expect_error(admin.query("SELECT id FROM ledger WHERE id=1 FOR UPDATE NOWAIT"), "55P03")
        finally:
            owner.close()
            admin.close()
    pending = wal_bytes(wal)

    with DurableServer(binary, wal, prepared=3, storage_options=storage_options) as server:
        admin, resolver = server.connect(), server.connect()
        try:
            admin.ok(scan, precommit)
            for key in (1, 2):
                wire.expect_error(admin.query(f"SELECT id FROM ledger WHERE id={key} FOR UPDATE NOWAIT"), "55P03")
            resolver.ok("SET ROLE tx_other")
            wire.expect_error(resolver.query("COMMIT PREPARED 'Mixed''Case'"), "42501")
            resolver.ok("SET ROLE tx_owner")
            command(resolver, "COMMIT PREPARED 'Mixed''Case'", b"COMMIT PREPARED")
            command(admin, "ROLLBACK PREPARED 'discard'", b"ROLLBACK PREPARED")
            admin.ok(scan, committed)
            admin.ok("SELECT id FROM ledger WHERE id=2 FOR UPDATE NOWAIT", [["2"]])
        finally:
            resolver.close()
            admin.close()
    complete = wal_bytes(wal)
    check(complete.startswith(pending) and record_kinds(complete)[-2:] == [4, 4])
    with DurableServer(binary, wal, storage_options=storage_options) as server:
        pg = server.connect()
        try:
            pg.ok(scan, committed)
            wire.expect_error(pg.query("COMMIT PREPARED 'Mixed''Case'"), "42704")
        finally:
            pg.close()

    decision_length = struct.unpack_from("<I", complete, len(pending) + 12)[0]
    torn = artifacts / "prepared-torn.wal"
    torn_bytes = complete[:len(pending) + 32 + decision_length + 15]
    torn.write_bytes(torn_bytes)
    refuse(binary, torn, ("TransactionCapacity",), storage_options=storage_options)
    check(torn.read_bytes() == torn_bytes, "pending restore failure repaired the source WAL")
    with DurableServer(binary, torn, prepared=3, storage_options=storage_options) as server:
        pg = server.connect()
        try:
            pg.ok(scan, precommit)
            wire.expect_error(pg.query("SELECT id FROM ledger WHERE id=2 FOR UPDATE NOWAIT"), "55P03")
        finally:
            pg.close()
    check(wal_bytes(torn) == pending, "torn decision changed an acknowledged prepare")

    bad_decision = artifacts / "prepared-wrong-sequence.wal"
    decision = bytearray(complete[len(pending) + 32:len(pending) + 32 + decision_length])
    struct.pack_into("<Q", decision, 4, 1)
    damaged = pending + batch_record(len(record_kinds(pending)) + 1, decision, kind=4)
    bad_decision.write_bytes(damaged)
    refuse(binary, bad_decision, ("ChangeRecordConflict",), prepared=3, storage_options=storage_options)
    check(bad_decision.read_bytes() == damaged, "bad decision changed the WAL")
    cases += 4


def reopen_packed_hash_layouts(binary, artifacts, tables):
    global cases
    wal = artifacts / "packed-hash-layout.wal"
    args = ("--table-rows", ",".join(["96"] + ["1"] * (tables - 1)),
            "--table-versions", ",".join(["192"] + ["2"] * (tables - 1)),
            "--table-integral-words", ",".join(["1"] + ["0"] * (tables - 1)),
            "--typed-bank-memory-profile")
    denser = (*args, "--packed-hash-load-75")
    half = json.loads(subprocess.check_output([str(binary), "--capabilities", *args], timeout=15))
    packed = json.loads(subprocess.check_output([str(binary), "--capabilities", *denser], timeout=15))
    check(half["backing_bytes"] - packed["backing_bytes"] == (128 + 256) * 4,
          "packed replay must exercise differently sized physical indexes")
    rows = {key: key % 16 for key in range(64)}
    scan = "SELECT id,payload FROM packed_reopen ORDER BY id"

    with DurableServer(binary, wal, create=True, storage_options=args) as server, closing(server.connect()) as pg:
        pg.ok("CREATE TABLE packed_reopen (id INTEGER PRIMARY KEY, payload SMALLINT NOT NULL)")
        pg.ok("INSERT INTO packed_reopen VALUES " + ",".join(f"({key},{value})" for key, value in rows.items()))
    with DurableServer(binary, wal, storage_options=denser) as server, closing(server.connect()) as pg:
        pg.ok(scan, [[str(key), str(value)] for key, value in rows.items()])
        pg.ok("UPDATE packed_reopen SET payload=127 WHERE id=31")
        pg.ok("DELETE FROM packed_reopen WHERE id=63")
        rows[31] = 127
        del rows[63]
    complete = wal_bytes(wal)
    with DurableServer(binary, wal, storage_options=args) as server, closing(server.connect()) as pg:
        pg.ok(scan, [[str(key), str(value)] for key, value in rows.items()])
        wire.expect_error(pg.query("INSERT INTO packed_reopen VALUES (31,1)"), "23505")
    check(wal_bytes(wal) == complete, "rebuilding hash indexes changed committed WAL bytes")
    cases += 2


def out_of_line_values(binary, artifacts):
    """Values longer than -Dtext-bytes (ZPM value heap) are durable: their WAL
    records (value tag 51) replay into the reopened heap after a kill."""
    wal = artifacts / "out-of-line-values.wal"
    document = '{"k": "' + "x" * 1000000 + '"}'
    text = "v" * 100000 + "tail"
    expected = [["1", "1000000", "100004", hashlib.md5(text.encode()).hexdigest()]]
    with DurableServer(binary, wal, create=True) as server:
        pg = server.connect()
        try:
            pg.ok("CREATE TABLE durable_values (id INTEGER PRIMARY KEY, j JSONB, t TEXT)")
            pg.ok("INSERT INTO durable_values VALUES (1, ('{\"k\": \"' || repeat('x', 1000000) || '\"}')::jsonb, "
                  "repeat('v', 100000))")
            pg.ok("BEGIN", status=b"T")
            pg.ok("INSERT INTO durable_values VALUES (2, '{}', repeat('w', 300000))", status=b"T")
            pg.ok("UPDATE durable_values SET t = t || 'tail' WHERE id = 1", status=b"T")
            pg.ok("COMMIT")
            pg.ok("DELETE FROM durable_values WHERE id = 2")
            pg.ok("BEGIN", status=b"T")
            pg.ok("INSERT INTO durable_values VALUES (3, NULL, repeat('u', 200000))", status=b"T")
            server.crash()  # Acknowledged commits only; the open block is lost.
        finally:
            pg.close(terminate=False)
    for cycle in range(2):
        with DurableServer(binary, wal) as server:
            pg = server.connect()
            try:
                pg.ok("SELECT id, length(j ->> 'k'), length(t), md5(t) FROM durable_values ORDER BY id", expected)
                pg.ok("SELECT j FROM durable_values WHERE id = 1", [[document]])
                # The replayed heap stores new values; the next reopen
                # replays them after the earlier ones.
                row_id = 10 + cycle
                pg.ok(f"INSERT INTO durable_values VALUES ({row_id}, NULL, repeat('{cycle}', 250000))")
                expected.append([str(row_id), None, "250000", hashlib.md5(str(cycle).encode() * 250000).hexdigest()])
                server.crash()
            finally:
                pg.close(terminate=False)
    with DurableServer(binary, wal) as server:
        pg = server.connect()
        try:
            pg.ok("SELECT id, length(j ->> 'k'), length(t), md5(t) FROM durable_values ORDER BY id", expected)
        finally:
            pg.close()


def mixed_version_crash(binary, artifacts, profile):
    options = wire.mixed_version_options(profile)
    body = "r" * (profile["text_bytes"] + 33)
    wal = artifacts / "mixed-payloads.wal"
    with DurableServer(binary, wal, create=True, storage_options=options) as server:
        pg = server.connect()
        try:
            pg.ok("CREATE TABLE mixed (id INT PRIMARY KEY, size INT, rev INT, body TEXT)")
            pg.ok(f"INSERT INTO mixed VALUES (1,{len(body)},0,'{body}'), (2,NULL,0,NULL)")
            pg.ok("BEGIN", status=b"T")
            pg.ok("UPDATE mixed SET rev=1,body='pending' WHERE id=1", status=b"T")
            server.crash()
        finally:
            pg.close()
    with DurableServer(binary, wal, storage_options=options) as server:
        pg = server.connect()
        try:
            pg.ok("SELECT id,rev,body FROM mixed ORDER BY id", [["1", "0", body], ["2", "0", None]])
        finally:
            pg.close()


def main():
    global cases
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1]
    parser.add_argument("--binary", type=Path, default=root / "sig-out" / "bin" /
                        ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--cycles", type=int, default=5)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--integral-prepared", action="store_true",
                        help="also replay prepared changes and alternate hash layouts in packed integral banks")
    options = parser.parse_args()
    check(options.binary.is_file(), f"missing RAMSQL binary: {options.binary}")
    check(1 <= options.cycles <= 100, "cycles must be between 1 and 100")
    binary = options.binary.resolve()
    artifacts = options.artifacts or root / "sig-out" / f"persistence-crash-{time.time_ns()}"
    artifacts.mkdir(parents=True, exist_ok=False)
    data_file_creation(binary, artifacts)
    concurrent_sequence_crash(binary, artifacts)
    prepared_transactions(binary, artifacts)
    out_of_line_values(binary, artifacts)
    cases += 1
    banked = json.loads(subprocess.run([str(binary), "--capabilities"], capture_output=True, check=True,
                                       timeout=15).stdout).get("table_banks", False)
    # Packed fixed-slot layouts (--table-integral-words) do not exist with
    # table banks; tools/test_wide_schema.py replays banked storage.
    if options.integral_prepared and not banked:
        packed = artifacts / "packed"
        packed.mkdir()
        caps = subprocess.run([str(binary), "--capabilities"], capture_output=True, check=True, timeout=15)
        profile = json.loads(caps.stdout)
        check(profile["integral_version_banks"], "packed replay needs an integral-bank build")
        words = ",".join(["3"] + ["0"] * (profile["tables"] - 1))
        storage_options = ("--table-integral-words", words, "--typed-bank-memory-profile")
        caps = subprocess.run([str(binary), "--capabilities", *storage_options],
                              capture_output=True, check=True, timeout=15)
        first_bank = json.loads(caps.stdout)["table_storage"][0]
        check(first_bank["integral_row_words"] == 3 and not first_bank["committed_scan_projection"]
              and first_bank["secondary_hashes"] == 0, "packed replay needs the lean integral layout")
        prepared_transactions(binary, packed, storage_options=storage_options)
        reopen_packed_hash_layouts(binary, packed, profile["tables"])
        mixed_version_crash(binary, packed, profile)
    wal = artifacts / "database.wal"
    expected = [["1", "autocommit"], ["2", "transaction"], ["3", "literal; newline\nkept"]]
    with DurableServer(binary, wal, create=True) as server:
        pg = server.connect()
        try:
            pg.ok("CREATE TABLE durable (id INTEGER PRIMARY KEY, value TEXT)")
            pg.ok("INSERT INTO durable VALUES (1, 'autocommit')")
            pg.ok("BEGIN", status=b"T")
            pg.ok("INSERT INTO durable VALUES (2, 'transaction')", status=b"T")
            pg.ok("INSERT INTO durable VALUES (3, 'literal; newline\nkept')", status=b"T")
            pg.ok("COMMIT")
            pg.ok("BEGIN", status=b"T")
            pg.ok("INSERT INTO durable VALUES (999, 'rollback')", status=b"T")
            pg.ok("ROLLBACK")
            refuse(binary, wal, ("DataDirectoryBusy",))
            blocked_backup = artifacts / "blocked-live-backup.wal"
            offline_backup(binary, wal, blocked_backup, ("DataDirectoryBusy",))
            check(not blocked_backup.exists(), "backup of an active writer published data")
            pg.ok("BEGIN", status=b"T")
            pg.ok("INSERT INTO durable VALUES (777, 'uncommitted crash')", status=b"T")
            server.crash()
        finally:
            pg.close(terminate=False)
    cases += 1
    for cycle in range(options.cycles):
        with DurableServer(binary, wal) as server:
            assert_database(server, expected)
            pg = server.connect()
            try:
                row = [str(10 + cycle), f"crash {cycle}"]
                pg.ok(f"INSERT INTO durable VALUES ({row[0]}, '{row[1]}')")
                expected.append(row)
                server.crash()  # Kill immediately after ReadyForQuery acknowledgement.
            finally:
                pg.close(terminate=False)
        cases += 1
    with DurableServer(binary, wal) as server:
        assert_database(server, expected)
    cases += 1
    original = wal_bytes(wal)
    sequence = last_sequence(original)
    backup_path = artifacts / "restorable-backup.wal"
    offline_backup(binary, wal, backup_path)
    check(wal_bytes(backup_path) == original, "backup is not the complete original WAL")
    offline_backup(binary, wal, backup_path, ("FileRenameFailed",))
    check(wal_bytes(backup_path) == original, "existing backup was overwritten")
    with DurableServer(binary, backup_path) as server:
        assert_database(server, expected)
        pg = server.connect()
        try:
            pg.ok("INSERT INTO durable VALUES (101, 'restored independent database')")
        finally:
            pg.close()
    check(wal_bytes(wal) == original, "writing restored backup changed original database")
    cases += 1
    absent_source = artifacts / "missing-source.wal"
    absent_target = artifacts / "missing-source-backup.wal"
    offline_backup(binary, absent_source, absent_target, ("FileNotFound",))
    check(not absent_source.exists() and not absent_target.exists(), "missing backup source became an empty database")
    occupied_target = artifacts / "occupied-temp-backup.wal"
    occupied_temporary = Path(str(occupied_target) + ".tmp")
    occupied_temporary.write_bytes(b"pre-existing artifact")
    offline_backup(binary, wal, occupied_target, ("FileOpenFailed",))
    check(occupied_temporary.read_bytes() == b"pre-existing artifact" and not occupied_target.exists(),
          "backup overwrote a pre-existing temporary")
    partial = record(sequence + 1, "INSERT INTO durable VALUES (1000, 'torn append')")
    # Incomplete next commits must be repaired at every framing region while
    # preserving every already acknowledged row and exact committed WAL bytes.
    cuts = sorted({1, 7, 16, 31, 32, 33, len(partial) // 2, len(partial) - 17,
                   len(partial) - 16, len(partial) - 8, len(partial) - 1})
    for cut in cuts:
        candidate = artifacts / f"torn-{cut}.wal"
        candidate.write_bytes(original + partial[:cut])
        with DurableServer(binary, candidate) as server:
            assert_database(server, expected)
            check(wal_bytes(candidate) == original, "tail repair modified committed records")
        cases += 1
    # Damage in a record that valid records follow is mid-log corruption:
    # startup and backup fail closed and the WAL is never rewritten.
    for offset in (0, 24, 33):
        candidate = artifacts / f"corrupt-{offset}.wal"
        corrupt = bytearray(original)
        corrupt[offset] ^= 1
        candidate.write_bytes(corrupt)
        refuse(binary, candidate, ("CorruptLogHeader", "CorruptLogRecord"))
        check(candidate.read_bytes() == corrupt, "corrupt WAL was silently rewritten")
        corrupt_backup = artifacts / f"corrupt-{offset}-backup.wal"
        offline_backup(binary, candidate, corrupt_backup, ("CorruptLogHeader", "CorruptLogRecord"))
        check(not corrupt_backup.exists(), "corrupt WAL backup was published")
    # A complete final record may have been acknowledged before later damage.
    # Fail closed on every complete-frame corruption; never infer that an
    # acknowledged commit was an unfinished append merely from its position.
    tail = last_record_start(original)
    damaged_tails = {
        "flip-trailer": lambda data: data.__setitem__(len(data) - 1, data[-1] ^ 1),
        "flip-payload": lambda data: data.__setitem__(tail + 40, data[tail + 40] ^ 0x10),
        "flip-header": lambda data: data.__setitem__(tail + 12, data[tail + 12] ^ 4),
    }
    for name, damage in damaged_tails.items():
        candidate = artifacts / f"torn-final-{name}.wal"
        corrupt = bytearray(original)
        damage(corrupt)
        candidate.write_bytes(corrupt)
        refuse(binary, candidate, ("CorruptLogHeader", "CorruptLogRecord"))
        check(candidate.read_bytes() == corrupt, f"{name}: damaged acknowledged commit was rewritten")
        destination = artifacts / f"corrupt-final-{name}-backup.wal"
        offline_backup(binary, candidate, destination, ("CorruptLogHeader", "CorruptLogRecord"))
        check(not destination.exists(), f"{name}: corrupt final record was published as a backup")
        cases += 1
    # A power cut can persist the WAL's new length before the appended bytes
    # (ext4 commits i_size without ordering writes into an allocated block):
    # the cut append reads as zeros from where the last synced append ended
    # to the end of the file. It was never synced, so never acknowledged, and
    # is byte-for-byte the same as a final record later zeroed by the disk.
    # Startup trims it and opens (tools/test_power_failure.py replays it).
    reference = artifacts / "torn-zero-reference.wal"
    reference.write_bytes(original[:tail])
    with DurableServer(binary, reference) as server:
        pg = server.connect()
        try:
            before_last = wire.rows(pg.ok("SELECT * FROM durable ORDER BY id"))
        finally:
            pg.close()
    zero_tails = {
        "torn-zeroed-record": (bytearray(original[:tail]) + bytes(len(original) - tail), tail, before_last),
        "torn-zero-tail": (bytearray(original) + bytes(64), len(original), None),
    }
    for name, (contents, valid, wanted) in zero_tails.items():
        candidate = artifacts / f"{name}.wal"
        candidate.write_bytes(contents)
        with DurableServer(binary, candidate) as server:
            if wanted is None:
                assert_database(server, expected)
            else:
                pg = server.connect()
                try:
                    check(wire.rows(pg.ok("SELECT * FROM durable ORDER BY id")) == wanted, f"{name}: wrong rows after trim")
                finally:
                    pg.close()
        check(wal_bytes(candidate) == original[:valid], f"{name}: zero tail was not trimmed to the synced records")
        cases += 1
    # The server writes only kind-3 change records.
    check(set(record_kinds(original)) == {3}, "server wrote a non-kind-3 WAL record")
    # Checksummed kind-3 records with semantic or structural damage, and any
    # legacy SQL record after a kind-3 record, fail closed before listeners
    # bind and are never published as backups.
    durable_oid = 16384
    bad_changes = {
        "semantic": (change_payload(struct.pack("<BIQ", 5, durable_oid, 99999)), ("ChangeRecordConflict",)),
        # Ops 7..9 are the sequence ops since step 3.7; 10 is unknown.
        "unknown-op": (change_payload(struct.pack("<BIQ", 10, durable_oid, 1)), ("UnsupportedLogVersion",)),
        "truncated-op": (change_payload(struct.pack("<BI", 3, durable_oid)), ("InvalidChangeRecord",)),
        "legacy-after-change": (struct.pack("<I", 30) + b"INSERT INTO durable VALUES (4)", ("UnsupportedLogVersion",)),
    }
    for name, (payload, errors) in bad_changes.items():
        candidate = artifacts / f"change-{name}.wal"
        kind = 2 if name == "legacy-after-change" else 3
        contents = original + batch_record(sequence + 1, payload, kind)
        candidate.write_bytes(contents)
        refuse(binary, candidate, errors)
        check(candidate.read_bytes() == contents, "rejected change record rewrote WAL")
        target = artifacts / f"change-{name}-backup.wal"
        offline_backup(binary, candidate, target, errors)
        check(not target.exists(), "invalid change record was backed up")
    # Legacy (alpha kind-2) SQL batches replay through the alpha grammar.
    # These records have valid outer CRCs/trailers. Recovery must reject their
    # inner framing/SQL before opening listeners or publishing a backup. A valid
    # first statement must never hide a malformed/rejected later statement.
    legacy_base = record(1, "CREATE TABLE durable (id INTEGER PRIMARY KEY, value TEXT)")
    semantic = artifacts / "semantic-corruption.wal"
    bad_semantic = legacy_base + record(2, "INSERT INTO missing VALUES (1)")
    semantic.write_bytes(bad_semantic)
    refuse(binary, semantic, ("TableNotFound", "UnknownTable"))
    check(semantic.read_bytes() == bad_semantic, "semantic replay failure rewrote WAL")
    semantic_backup = artifacts / "semantic-backup.wal"
    offline_backup(binary, semantic, semantic_backup, ("TableNotFound", "UnknownTable"))
    check(not semantic_backup.exists(), "semantically invalid backup was published")
    non_alpha = artifacts / "legacy-non-alpha.wal"
    non_alpha_bytes = legacy_base + record(2, "DELETE FROM durable WHERE id = 1 OR id = 2")
    non_alpha.write_bytes(non_alpha_bytes)
    refuse(binary, non_alpha, ("UnsupportedLogVersion",))
    check(non_alpha.read_bytes() == non_alpha_bytes, "non-alpha legacy record rewrote WAL")
    first = b"INSERT INTO durable VALUES (2000, 'first')"
    framed = struct.pack("<I", len(first)) + first
    second = b"INSERT INTO missing VALUES (1)"
    bad_batches = {
        "length-tail": (framed + b"\x01", ("InvalidCommitBatch",)),
        "zero-length": (framed + struct.pack("<I", 0), ("InvalidCommitBatch",)),
        "missing-body": (framed + struct.pack("<I", 1), ("InvalidCommitBatch",)),
        "third-frame": (framed + framed + b"\x01", ("PrimaryKeyViolation", "InvalidCommitBatch")),
        "later-sql": (framed + struct.pack("<I", len(second)) + second, ("TableNotFound",)),
        "empty": (b"", ("InvalidPayloadLength",)),
    }
    for name, (payload, errors) in bad_batches.items():
        candidate = artifacts / f"batch-{name}.wal"
        contents = legacy_base + batch_record(2, payload)
        candidate.write_bytes(contents)
        refuse(binary, candidate, errors)
        check(candidate.read_bytes() == contents, "invalid batch modified its WAL")
        target = artifacts / f"batch-{name}-backup.wal"
        offline_backup(binary, candidate, target, errors)
        check(not target.exists(), "invalid transaction batch was backed up")
    legacy = artifacts / "legacy-integer64.wal"
    legacy_bytes = record(1, "CREATE TABLE durable (id INTEGER PRIMARY KEY, value TEXT)", kind=1)
    legacy.write_bytes(legacy_bytes)
    refuse(binary, legacy, ("UnsupportedLogVersion",))
    check(legacy.read_bytes() == legacy_bytes, "incompatible INTEGER semantics rewrote legacy WAL")
    legacy_backup = artifacts / "legacy-integer64-backup.wal"
    offline_backup(binary, legacy, legacy_backup, ("UnsupportedLogVersion",))
    check(not legacy_backup.exists(), "incompatible legacy WAL was published as a new-version backup")
    check(wal.read_bytes() == original, "test modified its baseline database unexpectedly")
    print(json.dumps({"suite": "persistence_crash", "pass": True, "cases": cases,
                      "assertions": assertions + wire.assertions, "crash_cycles": options.cycles,
                      "artifacts": str(artifacts.resolve())}))


if __name__ == "__main__":
    main()
