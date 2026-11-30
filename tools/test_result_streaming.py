"""Stock libpq plus raw PostgreSQL frames: bounded results and stalled peers.

Uses real SQL, sockets and shared-store mutations. No performance measurements.
The separate dbMeter job retains the original six datasets through 1M rows.
"""
import argparse
import hashlib
import json
from pathlib import Path
import select
import socket
import struct
import time

import psycopg

from test_postgres_compat import running_ramsql


def frame(tag, body=b""):
    return tag + struct.pack("!I", len(body) + 4) + body


class Wire:
    def __init__(self, endpoint):
        self.socket = socket.create_connection((endpoint["host"], endpoint["port"]), timeout=15)
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        startup = (struct.pack("!I", 196608) + b"user\0" + endpoint["user"].encode()
                   + b"\0database\0" + endpoint["dbname"].encode() + b"\0\0")
        self.socket.sendall(struct.pack("!I", len(startup) + 4) + startup)
        self.key = None
        assert not self.receive()["errors"]

    def close(self):
        self.socket.close()

    def exact(self, size):
        result = bytearray()
        while len(result) < size:
            chunk = self.socket.recv(size - len(result))
            if not chunk:
                raise RuntimeError("Server closed an incomplete PostgreSQL response")
            result.extend(chunk)
        return bytes(result)

    def receive(self, terminal=b"Z", keep=True):
        result = dict(rows=[], row_count=0, commands=[], errors=[])
        while True:
            tag = self.exact(1)
            size, = struct.unpack("!I", self.exact(4))
            assert 4 <= size <= 16 * 1024 * 1024, size
            body = self.exact(size - 4)
            if tag == b"K":
                self.key = struct.unpack("!II", body)
            elif tag == b"D":
                result["row_count"] += 1
                if keep:
                    count, = struct.unpack_from("!H", body)
                    pos, row = 2, []
                    for _ in range(count):
                        length, = struct.unpack_from("!i", body, pos)
                        pos += 4
                        row.append(None if length == -1 else body[pos:pos + length].decode())
                        if length != -1:
                            pos += length
                    assert pos == len(body)
                    result["rows"].append(row)
            elif tag == b"C":
                result["commands"].append(body.rstrip(b"\0").decode())
            elif tag == b"E":
                fields = dict((field[:1].decode(), field[1:].decode())
                              for field in body.split(b"\0") if field)
                result["errors"].append(fields.get("C"))
            if tag == terminal or tag == b"Z":
                result["terminal"] = tag.decode()
                return result

    def query(self, sql, *, receive=True, keep=True):
        self.socket.sendall(frame(b"Q", sql.encode() + b"\0"))
        return self.receive(keep=keep) if receive else None

    def prepare(self, sql):
        self.socket.sendall(frame(b"P", b"\0" + sql.encode() + b"\0\0\0")
                            + frame(b"B", b"scan\0\0" + struct.pack("!HHH", 0, 0, 0)))

    def execute(self, count, *, terminal=b"Z"):
        self.socket.sendall(frame(b"E", b"scan\0" + struct.pack("!I", count))
                            + frame(b"H" if terminal == b"s" else b"S"))
        return self.receive(terminal)


def expected(row_id):
    return (row_id, row_id % 10, (row_id * 7919) % 1000003, f"row-{row_id}")


def verify(rows, count):
    seen = set()
    for row in rows:
        row = tuple(row)
        assert row == expected(row[0]), row
        assert row[0] not in seen
        seen.add(row[0])
    assert seen == set(range(1, count + 1)), len(seen)


def lock_available(connection):
    try:
        with connection.transaction(force_rollback=True):
            connection.execute("LOCK TABLE block_rows IN ACCESS EXCLUSIVE MODE NOWAIT")
        return True
    except psycopg.Error as error:
        if error.sqlstate != "55P03":
            raise
        return False


def wait_for(predicate, message):
    deadline = time.monotonic() + 8
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.01)


def stalled(endpoint, control, mode):
    wire = Wire(endpoint)
    try:
        if mode == "timeout":
            assert not wire.query("SET statement_timeout=1500")["errors"]
        # Change the receive budget after SYN negotiated window scaling. The
        # query is much larger than both socket buffers; don't read its output.
        wire.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        wire.query("SELECT payload,payload,payload,payload,payload,payload,payload,payload FROM block_rows",
                   receive=False)
        wait_for(lambda: not lock_available(control), "Streaming query did not retain its table lock")
        # Observe a full, stable receive window without consuming any bytes.
        # Keep the SQL lock held until this observation: a completed query whose
        # bytes merely remain in the kernel must not satisfy this check.
        deadline = time.monotonic() + 5
        previous, stable_since = 0, time.monotonic()
        while True:
            if time.monotonic() >= deadline:
                raise AssertionError("No stable unread output window before " + mode)
            if not select.select([wire.socket], [], [], 0.05)[0]:
                continue
            queued = len(wire.socket.recv(1024 * 1024, socket.MSG_PEEK))
            if queued != previous:
                previous, stable_since = queued, time.monotonic()
            elif queued >= 1024 and time.monotonic() - stable_since >= 0.2:
                assert not lock_available(control), "Query ended before backpressure was observed"
                break
            time.sleep(0.01)
        if mode == "cancel":
            assert wire.key is not None
            with socket.create_connection((endpoint["host"], endpoint["port"]), timeout=5) as cancel:
                cancel.sendall(struct.pack("!IIII", 16, 80877102, *wire.key))
        elif mode == "disconnect":
            wire.close()
        wait_for(lambda: lock_available(control), "Stalled reader retained SQL resources after " + mode)
        if mode != "disconnect":
            wire.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
            response = wire.receive(keep=False)
            assert response["errors"] == ["57014"], response
            assert not response["commands"], response
            assert wire.query("SELECT 1")["rows"] == [["1"]]
        return dict(mode=mode, unread_bytes=queued, stable_window=True, resources_released=True)
    finally:
        wire.close()


def run(binary, workers, count, caps):
    slots = caps["tables"]
    banks = [count + 16, count + 16] + [1] * (slots - 2)
    versions = [2 * (count + 16) + 256] * 2 + [2] * (slots - 2)
    options = ("--workers", str(workers), "--table-rows", ",".join(map(str, banks)),
               "--table-versions", ",".join(map(str, versions)), "--work-rows", "4", "--result-rows", "3")
    with running_ramsql(binary, extra_arguments=options) as endpoint:
        with psycopg.connect(**endpoint, prepare_threshold=None) as db:
            db.execute("CREATE TABLE stream_rows(id INT PRIMARY KEY,grp INT,val INT,name TEXT)")
            db.execute("CREATE TABLE block_rows(id INT PRIMARY KEY,payload TEXT)")
            for start in range(1, count + 1, 100):
                ids = range(start, min(start + 100, count + 1))
                values = ",".join(f"({i},{i%10},{(i*7919)%1000003},'row-{i}')" for i in ids)
                db.execute("INSERT INTO stream_rows VALUES " + values)
                values = ",".join(f"({i},'{('x'*120)}')" for i in ids)
                db.execute("INSERT INTO block_rows VALUES " + values)
            sql = "SELECT id,grp,val,name FROM stream_rows"
            for binary_format in (False, True):
                with db.cursor(binary=binary_format) as cursor:
                    cursor.execute(sql, prepare=False)
                    verify(cursor.fetchall(), count)
            for source in (sql, sql + "; " + sql):
                result = db.pgconn.exec_(source.encode())
                assert result.status == psycopg.pq.ExecStatus.TUPLES_OK, result.error_message
                verify([(int(result.get_value(i, 0)), int(result.get_value(i, 1)),
                         int(result.get_value(i, 2)), result.get_value(i, 3).decode())
                        for i in range(result.ntuples)], count)
            wire = Wire(endpoint)
            try:
                assert not wire.query("BEGIN")["errors"]
                wire.prepare(sql)
                first = wire.execute(5, terminal=b"s")
                assert first["terminal"] == "s" and first["row_count"] == 5 and not first["errors"]
                db.execute("UPDATE stream_rows SET val=999 WHERE id=%s", (count - 1,))
                db.execute("DELETE FROM stream_rows WHERE id=%s", (count - 2,))
                db.execute("INSERT INTO stream_rows VALUES (%s,0,0,'later')", (count + 1,))
                rest = wire.execute(0)
                assert not rest["errors"] and rest["commands"] == [f"SELECT {count-5}"], rest
                verify([(int(a), int(b), int(c), d) for a, b, c, d in first["rows"] + rest["rows"]], count)
                assert not wire.query("COMMIT")["errors"]
            finally:
                wire.close()
            stalls = [stalled(endpoint, db, mode) for mode in ("cancel", "timeout", "disconnect")]
    return dict(workers=workers, rows=count, work_rows=4, result_rows=3,
                text=True, binary=True, simple_batch=True, snapshot=True,
                stalled_peer_cleanup=stalls, passed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--workers", type=int, nargs="+", default=[1])
    parser.add_argument("--rows", type=int, default=10000)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    import subprocess
    binary = args.binary.resolve(strict=True)
    caps = json.loads(subprocess.check_output([str(binary), "--capabilities"], text=True))
    assert caps["tables"] >= 2 and caps["columns"] >= 4 and caps["text_bytes"] >= 120
    assert args.rows >= 10000, "Use enough real output to exercise socket backpressure"
    report = dict(scope="functional correctness; no throughput claim", passed=False, cases=[])
    with binary.open("rb") as source:
        report["binary_sha256"] = hashlib.file_digest(source, "sha256").hexdigest()
    try:
        for workers in args.workers:
            report["cases"].append(run(binary, workers, args.rows, caps))
        report["passed"] = True
    finally:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
