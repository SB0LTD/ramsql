"""Run adversarial PostgreSQL wire and TCP lifecycle contracts (stdlib only).

Build RAMSQL first, then run ``python tools/test_server.py``. The server is
started on an OS-selected loopback port and terminated after every test run.
This checks RAMSQL's documented SQL subset, not full PostgreSQL SQL semantics.
"""

import argparse
from collections import deque
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
import threading
import time


U32 = struct.Struct("!I")
assertions = 0
cases = 0


def check(condition, message="contract failed"):
    global assertions
    assertions += 1
    if not condition:
        raise AssertionError(message)


def packet(tag, body=b""):
    return tag + U32.pack(len(body) + 4) + body


def query_packet(sql):
    return packet(b"Q", sql.encode("utf-8") + b"\0")


def startup_packet(user="ramsql"):
    body = U32.pack(196608) + b"user\0" + user.encode() + b"\0database\0ramsql\0client_encoding\0UTF8\0\0"
    return U32.pack(len(body) + 4) + body


class Server:
    test_workers = 1
    def __init__(self, binary, idle_ms=30000, max_clients=16, max_query_work=0, extra_arguments=(), workers=None):
        self.binary = binary
        self.workers = workers
        self.idle_ms = idle_ms
        self.max_clients = max_clients
        self.max_query_work = max_query_work
        self.extra_arguments = tuple(extra_arguments)
        self.errors = deque(maxlen=100)
        self.process = None
        self.port = None

    def __enter__(self):
        self.process = subprocess.Popen(
            [str(self.binary), "--serve", "--memory", "--insecure-local", "--protocol", "postgres", "--port", "0",
             "--idle-ms", str(self.idle_ms), "--max-clients", str(self.max_clients),
             "--workers", str(self.workers or min(self.test_workers,self.max_clients)),
             *(["--max-query-work", str(self.max_query_work)] if self.max_query_work else []), *self.extra_arguments],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
        )
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(self.process.stdout.readline()), daemon=True).start()

        def collect_errors():
            for line in self.process.stderr:
                self.errors.append(line.rstrip())

        self.error_reader = threading.Thread(target=collect_errors, daemon=True)
        self.error_reader.start()
        try:
            line = lines.get(timeout=15)
            match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
            diagnostic=''
            if match is None:
                facts=subprocess.run([str(self.binary),'--machine-capacity',*self.extra_arguments],
                                     capture_output=True,text=True,timeout=15)
                diagnostic=f'; capacity={facts.stdout!r}; probe_error={facts.stderr!r}'
            check(match is not None, f"bad server startup {line!r}; stderr={list(self.errors)!r}{diagnostic}")
            self.port = int(match.group(1))
            check(0 < self.port <= 65535, "server did not report an actual ephemeral port")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            self.process.stdout.close()
            self.error_reader.join(timeout=1)
            self.process.stderr.close()

    def raw(self, recv_buffer=None):
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(3)
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if recv_buffer:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, recv_buffer)
        client.connect(("127.0.0.1", self.port))
        return client


class PG:
    def __init__(self, sock, read_chunk=16384):
        self.sock = sock
        self.read_chunk = read_chunk
        self.buffer = bytearray()

    def exact(self, length):
        while len(self.buffer) < length:
            data = self.sock.recv(min(self.read_chunk, max(4096, length - len(self.buffer))))
            if not data:
                raise EOFError("server closed a PostgreSQL connection")
            self.buffer.extend(data)
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result

    def message(self):
        header = self.exact(5)
        length = U32.unpack(header[1:])[0]
        check(4 <= length <= 4 * 1024 * 1024, f"invalid backend message length: {length}")
        return header[:1], self.exact(length - 4)

    def ready(self):
        messages = []
        for _ in range(10000):
            tag, body = self.message()
            messages.append((tag, body))
            if tag == b"Z":
                check(body in (b"I", b"T", b"E"), f"invalid transaction status {body!r}")
                return messages
        raise AssertionError("backend never returned ReadyForQuery")

    def startup(self, chunks=None):
        data = startup_packet()
        if chunks is None:
            self.sock.sendall(data)
        else:
            self.fragments(data, chunks)
        messages = self.ready()
        check((b"R", b"\0\0\0\0") in messages, "expected AuthenticationOk for trust login")
        check(not errors(messages), f"startup returned error: {errors(messages)!r}")
        params = dict(body[:-1].split(b"\0", 1) for tag, body in messages if tag == b"S")
        check(params.get(b"client_encoding") == b"UTF8", "missing UTF8 ParameterStatus")
        check(messages[-1] == (b"Z", b"I"), "new connection must be idle")
        return messages

    def fragments(self, data, chunks=(1, 2, 3, 5, 8)):
        at = 0
        turn = 0
        while at < len(data):
            size = chunks[turn % len(chunks)]
            self.sock.sendall(data[at:at + size])
            at += size
            turn += 1
            # Introduce actual gaps around frame headers rather than assuming
            # a particular relationship between send() and TCP recv().
            if turn <= 8:
                time.sleep(0.002)

    def query(self, sql):
        self.sock.sendall(query_packet(sql))
        return self.ready()

    def ok(self, sql, expected_rows=None, status=b"I"):
        messages = self.query(sql)
        check(not errors(messages), f"{sql!r}: {errors(messages)!r}")
        check(messages[-1] == (b"Z", status), f"{sql!r}: wrong transaction status {messages[-1]!r}")
        if expected_rows is not None:
            check(rows(messages) == expected_rows, f"{sql!r}: got {rows(messages)!r}, expected {expected_rows!r}")
        return messages

    def close(self, terminate=True):
        if terminate:
            try:
                self.sock.sendall(packet(b"X"))
            except OSError:
                pass
        self.sock.close()


def errors(messages):
    found = []
    for tag, body in messages:
        if tag != b"E":
            continue
        fields = {}
        at = 0
        while at < len(body) and body[at]:
            key = chr(body[at])
            end = body.find(b"\0", at + 1)
            check(end >= 0, "unterminated ErrorResponse field")
            fields[key] = body[at + 1:end].decode("utf-8")
            at = end + 1
        check(at == len(body) - 1 and body[at] == 0, "malformed ErrorResponse terminator")
        check(len(fields.get("C", "")) == 5, "ErrorResponse must contain a SQLSTATE")
        found.append(fields)
    return found


def rows(messages):
    result = []
    for tag, body in messages:
        if tag != b"D":
            continue
        count = struct.unpack_from("!H", body)[0]
        at = 2
        row = []
        for _ in range(count):
            length = struct.unpack_from("!i", body, at)[0]
            at += 4
            if length == -1:
                row.append(None)
            else:
                check(0 <= length <= len(body) - at, "invalid DataRow cell length")
                row.append(body[at:at + length].decode("utf-8"))
                at += length
        check(at == len(body), "unexpected trailing DataRow bytes")
        result.append(row)
    return result


def expect_error(messages, state):
    found = errors(messages)
    check(len(found) == 1 and found[0]["C"] == state, f"expected SQLSTATE {state}, got {found!r}")


@contextmanager
def connection(server, **options):
    pg = PG(server.raw(**options))
    try:
        pg.startup()
        yield pg
    finally:
        pg.close()


def test_parameterized_primary_key(server):
    statement = b"lookup\0"
    portal = b"\0"
    query = b"SELECT label FROM prepared_rows WHERE id=$1\0"

    def request(value, binary=False, result_formats=()):
        formats = struct.pack("!HHH", 1, int(binary), 1)
        value_length = U32.pack(0xffffffff if value is None else len(value))
        result_layout = struct.pack(f"!{len(result_formats) + 1}H", len(result_formats), *result_formats)
        bind = packet(b"B", portal + statement + formats + value_length + (value or b"") + result_layout)
        execute = packet(b"E", portal + U32.pack(0))
        return bind + execute + packet(b"S")

    def select(pg, value, expected, binary=False, result_formats=(), state=None):
        pg.sock.sendall(request(value, binary, result_formats))
        messages = pg.ready()
        if state is not None:
            expect_error(messages, state)
            check([tag for tag, _ in messages] == [b"2", b"E", b"Z"])
            return
        check(not errors(messages), f"prepared PK lookup failed: {errors(messages)!r}")
        check(rows(messages) == expected, f"prepared PK lookup returned {rows(messages)!r}")
        check([tag for tag, _ in messages] == [b"2"] + [b"D"] * len(expected) + [b"C", b"Z"])

    with connection(server) as reader, connection(server) as writer:
        writer.ok("CREATE TABLE prepared_rows (id BIGINT PRIMARY KEY, label TEXT)")
        writer.ok("INSERT INTO prepared_rows VALUES (-9,'before'),(7,'other')")
        reader.sock.sendall(packet(b"P", statement + query + struct.pack("!HI", 1, 20)) + packet(b"S"))
        check([tag for tag, _ in reader.ready()] == [b"1", b"Z"])
        select(reader, struct.pack("!q", -9), [["before"]], binary=True)
        select(reader, struct.pack("!q", -9), [["before"]], binary=True, result_formats=(1,))
        reader.fragments(request(b"-9"), chunks=(1, 3, 2))
        check(rows(reader.ready()) == [["before"]])
        reader.sock.sendall(request(b"7") + request(b"-9"))
        check(rows(reader.ready()) == [["other"]])
        check(rows(reader.ready()) == [["before"]])
        select(reader, b"7", [], result_formats=(0, 0), state="08P01")
        select(reader, b"+7", [["other"]])
        select(reader, None, [])
        reader.ok("SET search_path TO ''")
        select(reader, b"7", [], state="42P01")
        reader.ok("RESET search_path")
        select(reader, b"7", [["other"]])
        writer.ok("UPDATE prepared_rows SET label='after' WHERE id=-9")
        select(reader, b"-9", [["after"]])
        writer.ok("DROP TABLE prepared_rows")


def test_read_error_reports(server):
    """An error is worded for its own request, never with an earlier one's text.

    With read workers, a worker's read context describes the statements it
    fails, one after another and for every connection its reactor serves,
    and not every request starts a statement there: a Bind runs none, and a
    prepared key lookup runs from a retained plan with no prepare. Here a
    statement is refused with a description (54000, the columns limit), and
    the next request is the key lookup's Bind with more result formats than
    a portal holds: the same error, which the protocol words with its fixed
    text. Before ZPM cleared the context's report at a frame's start the
    client was told the refused statement's text again. The second pair is
    a data error described on the read worker, then the fused key lookup
    refused for its result formats.
    """
    statement = b"report_lookup\0"

    def lookup(value, result_formats=()):
        layout = struct.pack(f"!{len(result_formats) + 1}H", len(result_formats), *result_formats)
        bind = packet(b"B", b"\0" + statement + struct.pack("!HHH", 1, 0, 1) + U32.pack(len(value)) + value + layout)
        return bind + packet(b"E", b"\0" + U32.pack(0)) + packet(b"S")

    def found(pg):
        pg.sock.sendall(lookup(b"7"))
        messages = pg.ready()
        check(not errors(messages) and rows(messages) == [["seven"]], f"prepared key lookup: {messages!r}")

    with connection(server) as pg:
        pg.ok("CREATE TABLE report_rows (id INT PRIMARY KEY, label TEXT)")
        pg.ok("INSERT INTO report_rows VALUES (7,'seven')")
        pg.sock.sendall(packet(b"P", statement + b"SELECT label FROM report_rows WHERE id=$1\0" + struct.pack("!HI", 1, 23)) + packet(b"S"))
        check([tag for tag, _ in pg.ready()] == [b"1", b"Z"])
        # The first execution binds the lookup; the plan is retained after it.
        for _ in range(3):
            found(pg)

        # More GROUP BY entries than the columns limit of fixed-slot builds
        # (at most 255) and the list_keys limit (64) of every build.
        wide = "SELECT count(*) FROM report_rows GROUP BY " + ", ".join(f"id + {n}" for n in range(300))
        refused = errors(pg.query(wide))
        check(len(refused) == 1 and refused[0]["C"] == "54000" and
              ("columns limit" in refused[0]["M"] or "list_keys limit" in refused[0]["M"]),
              f"statement over the columns limit: {refused!r}")
        pg.sock.sendall(lookup(b"7", result_formats=(0,) * 257))
        messages = pg.ready()
        failed = errors(messages)
        check([tag for tag, _ in messages] == [b"E", b"Z"], f"Bind with 257 result formats: {messages!r}")
        check(len(failed) == 1 and failed[0]["C"] == "54000" and
              failed[0]["M"] == 'too many columns or arguments for this server (capacity "columns")',
              f"Bind with 257 result formats was told {failed!r} after {refused[0]['M']!r}")
        found(pg)

        data = errors(pg.query("SELECT (id + 40000)::int2 FROM report_rows"))
        check(len(data) == 1 and data[0]["C"] == "22003" and data[0]["M"] == "smallint out of range",
              f"data error on a read: {data!r}")
        pg.sock.sendall(lookup(b"7", result_formats=(0, 0, 0)))
        messages = pg.ready()
        failed = errors(messages)
        check([tag for tag, _ in messages] == [b"2", b"E", b"Z"], f"key lookup with three result formats: {messages!r}")
        check(len(failed) == 1 and failed[0]["C"] == "08P01" and failed[0]["M"] != data[0]["M"],
              f"key lookup with three result formats was told {failed!r}")
        found(pg)
        pg.ok("DROP TABLE report_rows")


def test_catalog_read_routing(server):
    with connection(server) as pg:
        pg.ok("CREATE TABLE wire_catalog (id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY)")
        pg.ok("SELECT 'wire_catalog'::regclass::text, to_regclass('wire_missing') IS NULL",
              [["wire_catalog", "t"]])
        pg.ok("SELECT pg_get_serial_sequence('wire_catalog','id')", [["public.wire_catalog_id_seq"]])
        expect_error(pg.query("SELECT 'wire_missing'::regclass"), "42P01")
        pg.ok("CREATE VIEW wire_catalog_view AS SELECT 'wire_catalog'::regclass::text AS relation")
        statement = b"catalog\0"
        query = b"SELECT relation FROM wire_catalog_view WHERE relation=$1\0"
        parse = packet(b"P", statement + query + struct.pack("!HI", 1, 0))
        argument = b"wire_catalog"
        bind = packet(b"B", b"\0" + statement + struct.pack("!HHI", 0, 1, len(argument)) + argument + b"\0\0")
        describe = packet(b"D", b"P\0")
        execute = packet(b"E", b"\0" + U32.pack(0))
        pg.sock.sendall(parse + bind + describe + execute + packet(b"S"))
        messages = pg.ready()
        check(not errors(messages), f"prepared catalog lookup failed: {errors(messages)!r}")
        check([tag for tag, _ in messages] == [b"1", b"2", b"T", b"D", b"C", b"Z"])
        check(rows(messages) == [["wire_catalog"]])
        pg.ok("DROP VIEW wire_catalog_view")
        pg.ok("DROP TABLE wire_catalog")


def test_routine_queries_extended(server):
    """Functions, triggers and rules that run queries, called from
    extended-protocol statements. The server parses a bound statement
    before its writer section: a nested query must leave it intact, on
    the second and later executions too.
    """
    def run(pg, statement, query, argument, parse=True):
        bind = packet(b"B", b"\0" + statement + struct.pack("!HHI", 0, 1, len(argument)) + argument + b"\0\0")
        message = packet(b"P", statement + query + b"\0" + struct.pack("!H", 0)) if parse else b""
        pg.sock.sendall(message + bind + packet(b"D", b"P\0") + packet(b"E", b"\0" + U32.pack(0)) + packet(b"S"))
        messages = pg.ready()
        check(not errors(messages), f"{query!r}: {errors(messages)!r}")
        return rows(messages)

    with connection(server) as pg:
        pg.ok("CREATE TABLE wire_nest (a INTEGER)")
        pg.ok("CREATE TABLE wire_nest_log (a INTEGER, seen BIGINT)")
        pg.ok("INSERT INTO wire_nest SELECT generate_series(0, 19)")
        pg.ok("CREATE FUNCTION wire_nested(INTEGER) RETURNS INTEGER LANGUAGE plpgsql STABLE AS "
              "'BEGIN RETURN (SELECT count(*) FROM wire_nest) * 0 + $1; END'")
        pg.ok("CREATE FUNCTION wire_logged() RETURNS trigger LANGUAGE plpgsql AS "
              "'BEGIN INSERT INTO wire_nest_log SELECT NEW.a, count(*) FROM wire_nest; RETURN NEW; END'")
        read = b"SELECT count(*), 'after' FROM wire_nest WHERE a < wire_nested(1) + $1"
        for statement in (b"\0", b"nested\0"):
            for turn in range(5):
                parse = statement == b"\0" or turn == 0
                check(run(pg, statement, read, b"5", parse) == [["6", "after"]], f"nested read {statement!r}, turn {turn}")
        pg.ok("CREATE TRIGGER wire_nest_t BEFORE UPDATE ON wire_nest FOR EACH ROW EXECUTE FUNCTION wire_logged()")
        for turn in range(1, 6):
            check(run(pg, b"\0", b"UPDATE wire_nest SET a = a + 0 WHERE a < wire_nested(1) + $1 RETURNING a, 'kept'", b"2")
                  == [["0", "kept"], ["1", "kept"], ["2", "kept"]], f"nested update, turn {turn}")
            pg.ok("SELECT count(*), min(seen), max(a) FROM wire_nest_log", [[str(3 * turn), "20", "2"]])
        pg.ok("DROP TABLE wire_nest, wire_nest_log")
        pg.ok("DROP FUNCTION wire_nested(INTEGER), wire_logged()")


def test_temporal_read_routing(binary):
    facts = json.loads(subprocess.check_output([str(binary), "--capabilities"]))
    workers = "2" if facts["native_workers_available"] else "1"
    with TemporaryDirectory() as zone_directory:
        # TZif v2 with one fixed UTC+02 type and no transitions.
        block = struct.pack("!4sc15x6I", b"TZif", b"2", 0, 0, 0, 0, 1, 4)
        block += struct.pack("!iBB", 7200, 0, 0) + b"TST\0"
        zone = Path(zone_directory, "Wire", "Plus2")
        zone.parent.mkdir()
        zone.write_bytes(block * 2 + b"\nTST-2\n")
        with Server(binary, extra_arguments=("--workers", workers, "--timezone-dir", zone_directory)) as server:
            with connection(server) as pg:
                pg.ok("CREATE TABLE zone_input (id INT PRIMARY KEY, v VARCHAR, a TEXT[], r TEXT, t TIMESTAMP)")
                pg.ok(
                    "INSERT INTO zone_input VALUES (1, '2000-01-15 12:00:00 Wire/Plus2', "
                    "ARRAY['2000-01-15 12:00:00 Wire/Plus2'::text], "
                    "'[\"2000-01-15 12:00:00 Wire/Plus2\",\"2000-01-15 13:00:00 Wire/Plus2\")', "
                    "'2000-01-15 12:00:00')"
                )
                for statement in (
                    "SELECT v::timestamptz FROM zone_input",
                    "SELECT (a::timestamptz[])[1] FROM zone_input",
                    "SELECT lower(r::tstzrange) FROM zone_input",
                    "SELECT v FROM JSON_TABLE('\"2000-01-15 12:00:00 Wire/Plus2\"', '$' "
                    "COLUMNS(v TIMESTAMPTZ PATH '$')) AS jt",
                ):
                    pg.ok(statement, [["2000-01-15 10:00:00+00"]])
                pg.ok("SELECT v::timetz FROM zone_input", [["12:00:00+02"]])
                pg.ok("SELECT t::timestamptz FROM zone_input", [["2000-01-15 12:00:00+00"]])


def test_detached_relation_locks(server, *, warm_cache=False):
    import select

    query = ("SELECT id,SUM(id) FROM wire_lock GROUP BY id ORDER BY id" if warm_cache
             else "SELECT id FROM wire_lock ORDER BY id")
    expected = [["7", "7"]] if warm_cache else [["7"]]

    def queue(pg, sql):
        pg.sock.sendall(query_packet(sql))
        check(not select.select([pg.sock], [], [], 0.15)[0], f"{sql!r} bypassed a table lock")

    with connection(server) as holder, connection(server) as ddl, connection(server) as reader:
        holder.ok("CREATE TABLE wire_lock (id BIGINT PRIMARY KEY)")
        holder.ok("INSERT INTO wire_lock VALUES (7)")
        if warm_cache:
            for _ in range(4):
                reader.ok(query, expected)
        holder.ok("BEGIN", status=b"T")
        holder.ok(query, expected, status=b"T")
        ddl.ok("BEGIN", status=b"T")
        queue(ddl, "DROP TABLE wire_lock")
        queue(reader, query)
        holder.ok("COMMIT")
        dropped = ddl.ready()
        check(not errors(dropped) and dropped[-1] == (b"Z", b"T"))
        check(not select.select([reader.sock], [], [], 0.15)[0], "reader passed an uncommitted DROP")
        ddl.ok("ROLLBACK")
        restored = reader.ready()
        check(not errors(restored) and rows(restored) == expected)

        statement = b"read_locked\0"
        source = b"SELECT id FROM wire_lock WHERE id=$1\0"
        reader.sock.sendall(packet(b"P", statement + source + struct.pack("!HI", 1, 20)) + packet(b"S"))
        check([tag for tag, _ in reader.ready()] == [b"1", b"Z"])
        ddl.ok("BEGIN", status=b"T")
        ddl.ok("DROP TABLE wire_lock", status=b"T")
        bind = packet(b"B", b"\0" + statement + struct.pack("!HHI", 0, 1, 1) + b"7\0\0")
        reader.sock.sendall(bind + packet(b"E", b"\0" + U32.pack(0)) + packet(b"S"))
        check(reader.message()[0] == b"2", "bind did not complete")
        check(not reader.buffer and not select.select([reader.sock], [], [], 0.15)[0], "prepared read bypassed DROP")
        ddl.ok("COMMIT")
        expect_error(reader.ready(), "42P01")
        reader.ok("SELECT 1", [["1"]])


def live_probe(server, timeout=3):
    """Allow asynchronous disconnect processing, with a hard recovery deadline."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with connection(server) as pg:
                pg.ok("SELECT 1", [["1"]])
            return
        except (EOFError, ConnectionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def test_crud_shared(server):
    with connection(server) as first, connection(server) as second:
        first.ok("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, active BOOLEAN)")
        first.ok("INSERT INTO items VALUES (1, 'café שלום 🌍', true)")
        second.ok("SELECT * FROM items", [["1", "café שלום 🌍", "t"]])
        second.ok("INSERT INTO items VALUES (2, 'other', NULL)")
        first.ok("SELECT id, active FROM items ORDER BY id", [["1", "t"], ["2", None]])
        expect_error(first.query("INSERT INTO items VALUES (1, 'duplicate', false)"), "23505")
        expect_error(first.query("INSERT INTO items VALUES (3, NULL, false)"), "23502")
        expect_error(first.query("SELECT * FROM absent"), "42P01")
        first.ok("UPDATE items SET name = 'updated' WHERE id = 2")
        second.ok("SELECT name FROM items WHERE id = 2", [["updated"]])
        second.ok("DELETE FROM items WHERE id = 2")
        first.ok("SELECT id FROM items", [["1"]])
        first.ok("DROP TABLE items")


def test_fragmented_and_coalesced(server):
    pg = PG(server.raw())
    try:
        pg.startup(chunks=(1,))
        pg.fragments(query_packet("SELECT 1"), chunks=(1, 3, 2))
        check(rows(pg.ready()) == [["1"]], "fragmented query response differs")
        pg.sock.sendall(query_packet("SELECT 1") * 64)
        for _ in range(64):
            check(rows(pg.ready()) == [["1"]], "coalesced query lost or reordered")
    finally:
        pg.close()
    pg = PG(server.raw())
    try:
        pg.sock.sendall(startup_packet() + query_packet("SELECT 1") + query_packet("SELECT 1"))
        check((b"R", b"\0\0\0\0") in pg.ready(), "coalesced startup failed")
        check(rows(pg.ready()) == [["1"]], "first query following coalesced startup lost")
        check(rows(pg.ready()) == [["1"]], "second query following coalesced startup lost")
    finally:
        pg.close()


def test_ssl_negotiation(server):
    for code in (80877103, 80877104):  # SSLRequest and GSSENCRequest
        pg = PG(server.raw())
        try:
            pg.sock.sendall(U32.pack(8) + U32.pack(code) + startup_packet() + query_packet("SELECT 1"))
            check(pg.exact(1) == b"N", "unsupported transport negotiation must reply N")
            check((b"R", b"\0\0\0\0") in pg.ready(), "startup after transport negotiation failed")
            check(rows(pg.ready()) == [["1"]], "query after transport negotiation failed")
        finally:
            pg.close()


def test_half_close_and_partial_reads(server):
    pg = PG(server.raw(), read_chunk=1)
    try:
        pg.startup()
        pg.ok("SELECT 1", [["1"]])
    finally:
        pg.close()
    pg = PG(server.raw())
    try:
        pg.sock.sendall(startup_packet() + query_packet("SELECT 1") * 3)
        pg.sock.shutdown(socket.SHUT_WR)
        check((b"R", b"\0\0\0\0") in pg.ready(), "half-close discarded startup")
        for _ in range(3):
            check(rows(pg.ready()) == [["1"]], "half-close discarded buffered request/response")
        expect_closed(pg)
    finally:
        pg.close(False)


def test_protocol_errors(server):
    with connection(server) as pg:
        for body in (b"SELECT 1", b"SELECT 1\0unexpected", b"\0\0"):
            pg.sock.sendall(packet(b"Q", body))
            expect_error(pg.ready(), "08P01")
            pg.ok("SELECT 1", [["1"]])
        # Extended protocol errors discard messages through Sync. A queued
        # query preceding Sync must not execute or produce another Ready.
        pg.sock.sendall(packet(b"?") + query_packet("SELECT 1") + packet(b"S"))
        expect_error(pg.ready(), "0A000")
        pg.ok("SELECT 1", [["1"]])
        for body in (b"", b"x", b"\0", b"\0\0", b"\0\0\0"):
            pg.sock.sendall(packet(b"P", body) + packet(b"S"))
            expect_error(pg.ready(), "08P01")
        pg.ok("SELECT 1", [["1"]])


def expect_closed(pg):
    try:
        check(pg.exact(1) == b"", "unexpected byte after fatal protocol error")
    except (EOFError, ConnectionResetError, ConnectionAbortedError):
        return
    raise AssertionError("expected server to close the connection")


def expect_fatal(pg, state, text):
    """One FATAL ErrorResponse and nothing else, then the end of the connection."""
    found = errors([pg.message()])
    check(len(found) == 1 and found[0]["S"] == "FATAL" and (found[0]["C"], found[0]["M"]) == (state, text),
          f"expected FATAL {state} {text!r}, got {found!r}")
    expect_closed(pg)


IDLE_ENDED = ("57P05", "terminating connection due to idle-session timeout")
LOGIN_ENDED = ("57014", "canceling authentication due to timeout")


def test_fatal_frames(server):
    for length in (0, 1, 2, 3, 65536, 0x7FFFFFFF, 0xFFFFFFFF):
        for logged_in in (False, True):
            if logged_in and length == 65536:
                # Oversized authenticated SQL is drained before a recoverable
                # 54000 response; a header alone is an incomplete frame.
                continue
            pg = PG(server.raw())
            try:
                if logged_in:
                    pg.startup()
                pg.sock.sendall((b"Q" if logged_in else b"") + U32.pack(length))
                tag, body = pg.message()
                check(tag == b"E", "invalid packet length must yield an error")
                expect_error([(tag, body)], "08P01")
                expect_closed(pg)
            finally:
                pg.close(False)
    for payload in (U32.pack(123456), U32.pack(196608) + b"user\0", U32.pack(196608) + b"\0"):
        pg = PG(server.raw())
        try:
            pg.sock.sendall(U32.pack(len(payload) + 4) + payload)
            tag, body = pg.message()
            check(tag == b"E" and bool(errors([(tag, body)])), "malformed startup accepted")
            expect_closed(pg)
        finally:
            pg.close(False)
    live_probe(server)


def test_truncated_disconnect(server):
    source = startup_packet()
    for length in (1, 2, 3, 4, 5, 7, 8, len(source) - 1):
        sock = server.raw()
        sock.sendall(source[:length])
        sock.close()
    live_probe(server)
    for _ in range(32):
        pg = PG(server.raw())
        try:
            pg.startup()
            pg.sock.sendall(query_packet("SELECT 1")[:7])
        finally:
            pg.close(False)
        # The next handshake proves the abandoned partial frame did not leave
        # a permanently occupied slot or contaminate a newly reused session.
    live_probe(server)


def test_transactions_and_disconnect(server):
    with connection(server) as first, connection(server) as second:
        first.ok("CREATE TABLE txn (id INTEGER PRIMARY KEY)")
        first.ok("INSERT INTO txn VALUES (1)")
        first.ok("BEGIN", status=b"T")
        first.ok("INSERT INTO txn VALUES (2)", status=b"T")
        second.ok("SELECT * FROM txn", [["1"]])
        expect_error(first.query("INSERT INTO txn VALUES (1)"), "23505")
        expect_error(first.query("SELECT * FROM txn"), "25P02")
        first.ok("ROLLBACK")
        second.ok("SELECT * FROM txn", [["1"]])
        first.ok("BEGIN", status=b"T")
        first.ok("INSERT INTO txn VALUES (3)", status=b"T")
        first.ok("COMMIT")
        second.ok("SELECT * FROM txn ORDER BY id", [["1"], ["3"]])
        first.ok("BEGIN", status=b"T")
        first.ok("SET LOCAL default_transaction_isolation = 'repeatable read'", status=b"T")
        first.ok("LISTEN commit_owner", status=b"T")
        second.ok("SHOW default_transaction_isolation", [["read committed"]])
        first.ok("COMMIT")
        first.ok("SHOW default_transaction_isolation", [["read committed"]])
        second.ok("NOTIFY commit_owner, 'finished'")
        reply = first.ok("SELECT 1", [["1"]])
        delivered = [body[4:].split(b"\0") for tag, body in reply if tag == b"A"]
        check(delivered == [[b"commit_owner", b"finished", b""]], "COMMIT lost the owning client's LISTEN registration")
    abandoned = PG(server.raw())
    try:
        abandoned.startup()
        abandoned.ok("BEGIN", status=b"T")
        abandoned.ok("INSERT INTO txn VALUES (4)", status=b"T")
    finally:
        abandoned.close(False)
    with connection(server) as observer:
        deadline = time.monotonic() + 3
        while True:
            messages = observer.query("SELECT * FROM txn ORDER BY id")
            failures = errors(messages)
            if not failures:
                check(rows(messages) == [["1"], ["3"]], "disconnect did not roll back transaction")
                break
            check(failures[0]["C"] == "55P03" and time.monotonic() < deadline, "disconnected transaction lock was not released")
            time.sleep(0.01)
        observer.ok("DROP TABLE txn")


def test_slow_reader_fairness(server):
    payload = "x" * 120
    with connection(server) as setup:
        setup.ok("CREATE TABLE bulk (id INTEGER PRIMARY KEY, payload TEXT)")
        for number in range(128):
            setup.ok(f"INSERT INTO bulk VALUES ({number}, '{payload}')")
    slow = PG(server.raw(recv_buffer=1024))
    try:
        slow.startup()
        # Roughly 9 MiB of responses into a deliberately tiny peer receive
        # window. The server must retain partial output and stop reading this
        # client's pipeline while other clients remain responsive.
        slow.sock.sendall(query_packet("SELECT * FROM bulk") * 512)
        time.sleep(0.15)
        with connection(server) as fast:
            began = time.monotonic()
            for _ in range(16):
                fast.ok("SELECT 1", [["1"]])
            check(time.monotonic() - began < 3, "slow reader starved another connection")
    finally:
        slow.close(False)
    live_probe(server)
    with connection(server) as cleanup:
        cleanup.ok("DROP TABLE bulk")


def test_pool_exhaustion(server):
    clients = []
    try:
        for _ in range(server.max_clients):
            pg = PG(server.raw())
            clients.append(pg)
            pg.startup()
        # A bounded server must reject overflow without corrupting existing
        # sessions or accepting a connection it cannot service.
        overflow = PG(server.raw())
        try:
            ssl = struct.pack("!II", 8, 80877103)
            gss = struct.pack("!II", 8, 80877104)
            overflow.sock.sendall(ssl[:5])
            overflow.sock.sendall(ssl[5:] + gss + startup_packet())
            check(overflow.exact(2) == b"NN", "pool overflow must refuse SSL and GSS before reading startup")
            tag, body = overflow.message()
            check(tag == b"E", "pool overflow must return a PostgreSQL error")
            expect_error([(tag,body)], "53300")
            expect_closed(overflow)
        finally:
            overflow.close(False)
        clients[0].ok("SELECT 1", [["1"]])
        clients.pop().close()
        live_probe(server)
        clients[0].ok("SELECT 1", [["1"]])
    finally:
        for pg in clients:
            pg.close()
    live_probe(server)


def test_idle_expiry(binary):
    with Server(binary, idle_ms=250) as server:
        pg = PG(server.raw())
        try:
            pg.startup()
            time.sleep(0.65)
            expect_fatal(pg, *IDLE_ENDED)
        finally:
            pg.close(False)
        live_probe(server)
        # Incomplete startups are subject to the same timeout and cannot hold
        # the entire fixed connection pool indefinitely.
        truncated = server.raw()
        try:
            truncated.sendall(b"\0\0")
            time.sleep(0.65)
            expect_fatal(PG(truncated), *LOGIN_ENDED)
        finally:
            truncated.close()
        # A client that does not read does not hold up the others, and what
        # the timeout has to say goes nowhere.
        deaf = PG(server.raw(recv_buffer=4096))
        try:
            deaf.startup()
            deaf.sock.sendall(query_packet("SELECT repeat('x', 200) FROM generate_series(1, 200)") * 64)
            time.sleep(0.4)
            live_probe(server)
            time.sleep(0.4)
            live_probe(server)
        finally:
            deaf.close(False)
        live_probe(server)


# Substantial CPU work with bounded intermediate storage that returns no
# rows, slow by construction: a join with no equality key is a nested loop,
# and the predicate reads a row of every table, so it is judged for each of
# the 256^3 combinations (about a second) and never holds. Do not use
# correlated subqueries here: the engine runs a correlated block once per
# distinct outer value, which turned the former statement (nested
# correlated COUNTs) into a few milliseconds of work.
SLOW_CONTROL_QUERY = ("SELECT a.id FROM running_work a, running_work b, running_work c "
                      "WHERE a.value + b.value + c.value < 0")


def seed_control_query(pg):
    pg.ok("CREATE TABLE running_work (id INT PRIMARY KEY, value INT)")
    for start in range(0, 256, 64):
        values = ",".join(f"({i},{i})" for i in range(start, start + 64))
        pg.ok("INSERT INTO running_work VALUES " + values)


def test_idle_after_held_reactor(binary):
    # A UNIQUE-checked bulk insert holds the store, and with it the reactor
    # (--workers 1), for over 2 s. Clients that connect meanwhile have their
    # startup unread until the reactor resumes: that time is not theirs, so
    # they log in and are answered instead of being closed as idle. Once the
    # reactor runs again, a silent client is still closed after --idle-ms.
    with Server(binary, idle_ms=1000, max_clients=8, workers=1, extra_arguments=("--table-rows", "65536")) as server:
        holder = PG(server.raw())
        waiters = []
        try:
            holder.sock.settimeout(300)
            holder.startup()
            # The unique check scans the versions per inserted row (quadratic
            # once past fixed costs): double a timed insert until it takes
            # 0.5 s, then size the held insert for about 6 s
            # (machines vary: at least 2.5 s is what the check needs).
            probe = 1000
            while True:
                holder.ok("CREATE TABLE held_probe (a INT UNIQUE, b INT)")
                started = time.monotonic()
                holder.ok(f"INSERT INTO held_probe SELECT i, i FROM generate_series(1, {probe}) i")
                base = time.monotonic() - started
                holder.ok("DROP TABLE held_probe")
                if base >= 0.5 or probe >= 32000:
                    break
                probe *= 2
            size = min(60000, math.ceil(probe * math.sqrt(6.0 / max(base, 0.001))))
            holder.ok("CREATE TABLE held_work (a INT UNIQUE, b INT)")
            held = time.monotonic()
            holder.sock.sendall(query_packet(f"INSERT INTO held_work SELECT i, i FROM generate_series(1, {size}) i"))
            time.sleep(0.2)
            for _ in range(4):
                waiter = PG(server.raw())
                waiter.sock.settimeout(300)
                waiter.sock.sendall(startup_packet())
                waiters.append(waiter)
            messages = holder.ready()
            check(not errors(messages), f"held statement failed: {errors(messages)!r}")
            held = time.monotonic() - held
            check(held > 2.5, f"the statement held its reactor for only {held:.2f} s ({size} rows)")
            for index, waiter in enumerate(waiters):
                try:
                    messages = waiter.ready()
                    check(not errors(messages), f"waiter {index} login: {errors(messages)!r}")
                    waiter.ok("SELECT 42", [["42"]])
                except (EOFError, ConnectionResetError, ConnectionAbortedError):
                    raise AssertionError(f"waiter {index}: a connection made while the reactor was held "
                                         f"{held:.1f} s was closed as idle")
            time.sleep(2.5)
            for waiter in waiters:
                expect_fatal(waiter, *IDLE_ENDED)
        finally:
            for waiter in waiters:
                waiter.close(False)
            holder.close(False)
        live_probe(server)


def test_running_query_controls(binary):
    slow = SLOW_CONTROL_QUERY
    with Server(binary, max_clients=1) as server:
        pg = PG(server.raw())
        try:
            startup = pg.startup()
            keys = [struct.unpack("!II", body) for tag, body in startup if tag == b"K"]
            check(len(keys) == 1, "missing cancellation key")
            seed_control_query(pg)
            pg.ok("SET statement_timeout = 5")
            started = time.monotonic()
            expect_error(pg.query(slow), "57014")
            check(time.monotonic() - started < 2, "CPU statement deadline was not enforced")
            pg.ok("SET statement_timeout = 0")
            pg.ok("SELECT COUNT(*) FROM running_work", [["256"]])

            # All SQL slots are occupied: cancellation uses the separate,
            # header-only pool and still accepts a fragmented CancelRequest.
            pg.sock.sendall(query_packet(slow))
            time.sleep(0.01)
            with server.raw() as invalid:
                invalid.sendall(struct.pack("!IIII", 16, 80877102, keys[0][0], keys[0][1] ^ 1))
                expect_closed(PG(invalid))
            pg.sock.settimeout(0.01)
            try:
                unexpected = pg.sock.recv(1)
                raise AssertionError(f"invalid key interrupted active CPU work: {unexpected!r}")
            except socket.timeout:
                pass
            finally:
                pg.sock.settimeout(3)
            with server.raw() as cancel:
                data = struct.pack("!IIII", 16, 80877102, *keys[0])
                cancel.sendall(data[:5])
                time.sleep(0.005)
                cancel.sendall(data[5:])
                expect_closed(PG(cancel))
            expect_error(pg.ready(), "57014")
            pg.ok("SELECT COUNT(*) FROM running_work", [["256"]])
            pg.ok("BEGIN", status=b"T")
            pg.ok("SET LOCAL statement_timeout = 5", status=b"T")
            messages = pg.query(slow)
            expect_error(messages, "57014")
            check(messages[-1] == (b"Z", b"E"), "interrupted transaction must enter failed state")
            pg.ok("ROLLBACK")
            pg.ok("SELECT COUNT(*) FROM running_work", [["256"]])
        finally:
            pg.close()

    # A normal startup accepted by the interrupt hook must retain its bytes
    # and resume in the outer reactor after the active statement is canceled.
    with Server(binary, max_clients=2) as server:
        with connection(server) as pg:
            seed_control_query(pg)
            # Deadline ends the CPU query; no SQL from the new socket may run
            # recursively while its workspace belongs to this statement.
            pg.ok("SET statement_timeout = 5")
            pg.sock.sendall(query_packet(slow))
            with server.raw() as sock:
                pending = PG(sock)
                data = startup_packet()
                sock.sendall(data[:11])
                time.sleep(0.001)
                sock.sendall(data[11:])
                expect_error(pg.ready(), "57014")
                ready = pending.ready()
                check((b"R", b"\0\0\0\0") in ready and ready[-1] == (b"Z", b"I"),
                      "ordinary startup was lost during interrupt polling")
                pending.ok("SELECT 1", [["1"]])

    with Server(binary, max_query_work=100) as server:
        with connection(server) as pg:
            pg.ok("CREATE TABLE budgeted (id INT PRIMARY KEY, value INT)")
            for i in range(32):
                pg.ok(f"INSERT INTO budgeted VALUES ({i},{i})")
            expect_error(pg.query("UPDATE budgeted SET value = value + 1"), "54000")
            pg.ok("SELECT value FROM budgeted WHERE id = 0", [["0"]])
            pg.ok("SELECT value FROM budgeted WHERE id = 31", [["31"]])
            pg.ok("BEGIN", status=b"T")
            expect_error(pg.query("DELETE FROM budgeted WHERE value + 1 > 0"), "54000")
            expect_error(pg.query("SELECT 1"), "25P02")
            pg.ok("ROLLBACK")
            pg.ok("SELECT value FROM budgeted WHERE id = 0", [["0"]])


def test_statement_endings(binary):
    """A statement ended by its timer or by a cancel request says which, the same on every lane.

    The slow statement runs three ways: in autocommit (on a read worker when
    the server has them), inside a block that has written (the exclusive
    lane), and inside a block that has only read (a lazy block: a read
    worker at the block's snapshot). On each, statement_timeout ends it
    with 57014 "canceling statement due to statement timeout" and a
    CancelRequest with 57014 "canceling statement due to user request", as
    PostgreSQL words them. The read lane used to answer a timeout with the
    cancel request's text. Standalone PostgreSQL uses the prepared-read
    reactor with one worker as well as with several.
    """
    slow = SLOW_CONTROL_QUERY
    told = {"timeout": "canceling statement due to statement timeout", "cancel": "canceling statement due to user request"}
    lanes = (
        ("autocommit", (), b"I"),
        ("block that has written", ("BEGIN", "INSERT INTO ending_marks VALUES (1)"), b"E"),
        ("block that has only read", ("BEGIN", "SELECT COUNT(*) FROM running_work"), b"E"),
    )
    with Server(binary, max_clients=4) as server:
        pg = PG(server.raw())
        try:
            startup = pg.startup()
            keys = [struct.unpack("!II", body) for tag, body in startup if tag == b"K"]
            check(len(keys) == 1, "missing cancellation key")
            seed_control_query(pg)
            pg.ok("CREATE TABLE ending_marks (id INT PRIMARY KEY)")
            seen = {}
            for lane, opening, status in lanes:
                for cause in ("timeout", "cancel"):
                    if cause == "timeout":
                        pg.ok("SET statement_timeout = 50")
                    for step in opening:
                        pg.ok(step, status=b"T")
                    pg.sock.sendall(query_packet(slow))
                    if cause == "cancel":
                        # The statement is running (it takes a second or more).
                        time.sleep(0.1)
                        with server.raw() as sock:
                            sock.sendall(struct.pack("!IIII", 16, 80877102, *keys[0]))
                            expect_closed(PG(sock))
                    messages = pg.ready()
                    found = errors(messages)
                    check(len(found) == 1, f"{lane}, {cause}: {messages!r}")
                    seen[lane, cause] = (found[0]["C"], found[0]["M"])
                    check(seen[lane, cause] == ("57014", told[cause]), f"{lane}, {cause}: told {seen[lane, cause]!r}")
                    check(messages[-1] == (b"Z", status), f"{lane}, {cause}: transaction status {messages[-1]!r}")
                    if opening:
                        pg.ok("ROLLBACK")
                    if cause == "timeout":
                        pg.ok("SET statement_timeout = 0")
                    pg.ok("SELECT COUNT(*) FROM running_work", [["256"]])
            for cause in ("timeout", "cancel"):
                check(len({seen[lane, cause] for lane, _, _ in lanes}) == 1, f"{cause}: the lanes differ: {seen!r}")
            pg.ok("SELECT COUNT(*) FROM ending_marks", [["0"]])
        finally:
            pg.close()


def test_read_cache(binary, read_cache_bytes=8388608):
    with Server(binary, extra_arguments=("--read-cache-bytes", str(read_cache_bytes))) as server:
        test_detached_relation_locks(server, warm_cache=True)
        with server.raw() as reader_socket, connection(server) as writer:
            reader = PG(reader_socket)
            startup = reader.startup()
            keys = [struct.unpack("!II", body) for tag, body in startup if tag == b"K"]
            check(len(keys) == 1, "missing cache-test cancellation key")
            seed_control_query(writer)
            writer.ok("CREATE TABLE cached_sales(id INT PRIMARY KEY, category TEXT, amount BIGINT)")
            writer.ok("INSERT INTO cached_sales VALUES (1,'a',3),(2,'a',4),(3,'b',20)")
            query = "SELECT category,SUM(amount) FROM cached_sales GROUP BY category ORDER BY category"
            original = [["a", "7"], ["b", "20"]]
            for _ in range(4):
                reader.ok(query, original)

            reader.ok("SET statement_timeout = 5")
            expect_error(reader.query(SLOW_CONTROL_QUERY), "57014")
            reader.ok("SET statement_timeout = 0")
            reader.sock.sendall(query_packet(SLOW_CONTROL_QUERY))
            time.sleep(0.01)
            with server.raw() as cancel:
                cancel.sendall(struct.pack("!IIII", 16, 80877102, *keys[0]))
                expect_closed(PG(cancel))
            expect_error(reader.ready(), "57014")
            reader.ok(query, original)

            writer.ok("BEGIN", status=b"T")
            writer.ok("UPDATE cached_sales SET amount=30 WHERE id=1", status=b"T")
            reader.ok(query, original)
            writer.ok("COMMIT")
            reader.ok(query, [["a", "34"], ["b", "20"]])
            reader.ok(query, [["a", "34"], ["b", "20"]])
            moved = "UPDATE cached_sales SET id=9, category='b' WHERE id=1"
            writer.ok("BEGIN", status=b"T")
            writer.ok(moved, status=b"T")
            reader.ok(query, [["a", "34"], ["b", "20"]])
            writer.ok("ROLLBACK")
            reader.ok(query, [["a", "34"], ["b", "20"]])
            writer.ok(moved)
            reader.ok(query, [["a", "4"], ["b", "50"]])
            writer.ok("DELETE FROM cached_sales WHERE id=3")
            reader.ok(query, [["a", "4"], ["b", "30"]])
            writer.ok("DROP TABLE cached_sales")
            expect_error(reader.query(query), "42P01")
            writer.ok("CREATE TABLE cached_sales(id INT PRIMARY KEY, category TEXT, amount BIGINT)")
            writer.ok("INSERT INTO cached_sales VALUES (1,'other',-5)")
            reader.ok(query, [["other", "-5"]])


def test_integral_version_banks(binary):
    inspected = subprocess.run([str(binary), "--capabilities"], check=True, capture_output=True, timeout=15)
    capabilities = json.loads(inspected.stdout)
    slots = capabilities["tables"]
    check(capabilities["integral_version_banks"] and slots >= 4, "requires an integral-bank build with at least four slots")
    options = (
        "--table-integral-words", ",".join(["6"] + ["0"] * (slots - 1)),
        "--table-rows", ",".join(["1"] + ["4"] * (slots - 1)),
        "--table-versions", ",".join(["3"] + ["8"] * (slots - 1)),
    )
    with Server(binary, extra_arguments=options) as server:
        with connection(server) as first, connection(server) as second:
            first.ok("CREATE TABLE labels (id INT PRIMARY KEY, label TEXT)")
            first.ok("INSERT INTO labels VALUES (1,'blue'), (2,'green')")
            first.ok("CREATE TABLE facts (id INT PRIMARY KEY, day DATE, qty SMALLINT, amount BIGINT)")
            first.ok("INSERT INTO facts VALUES (1,DATE '2024-02-29',NULL,9223372036854775807)")
            expect_error(first.query("INSERT INTO facts VALUES (2,NULL,-3,1)"), "54000")
            second.ok("SELECT day,qty,amount FROM facts", [["2024-02-29",None,"9223372036854775807"]])
            first.ok("UPDATE facts SET qty=-32768, day=NULL WHERE id=1")
            second.ok("SELECT day,qty,amount FROM facts", [[None,"-32768","9223372036854775807"]])
            expect_error(first.query("ALTER TABLE facts ADD COLUMN extra INT"), "0A000")
            first.ok("BEGIN", status=b"T")
            first.ok("CREATE TABLE pending (id INT)", status=b"T")
            expect_error(second.query("CREATE TABLE concurrent (id INT)"), "40001")
            first.ok("ROLLBACK")
            second.ok("CREATE TABLE concurrent (id INT)")
            second.ok("SELECT COUNT(*) FROM labels", [["2"]])


def mixed_version_options(caps):
    slots = caps["tables"]
    text_bytes = caps["text_bytes"]
    words = (1 + 3 * 4 + 8 + text_bytes + 7) // 8
    return (
        "--mixed-version-banks", "--table-integral-words", ",".join([str(words)] + ["0"] * (slots - 1)),
        "--table-rows", ",".join(["4"] * slots), "--table-versions", ",".join(["8"] * slots),
        "--value-heap-bytes", str(max(65536, text_bytes * 4)),
        "--value-scratch-bytes", str(max(8192, text_bytes * 2)),
        "--max-value-bytes", str(text_bytes + 128),
    )


def test_mixed_version_banks(binary):
    inspected = subprocess.run([str(binary), "--capabilities"], check=True, capture_output=True, timeout=15)
    caps = json.loads(inspected.stdout)
    options = mixed_version_options(caps)
    planned = subprocess.run([str(binary), "--capabilities", *options], check=True, capture_output=True, timeout=15)
    check(json.loads(planned.stdout)["mixed_version_banks"], "mixed bank plan was not selected")
    body = "x" * (caps["text_bytes"] + 17)
    with Server(binary, extra_arguments=options) as server, connection(server) as pg:
        pg.ok("CREATE TABLE mixed (id INT PRIMARY KEY, grp INT, value INT, body TEXT)")
        pg.ok(f"INSERT INTO mixed VALUES (1,10,20,'{body}'), (2,NULL,21,NULL)")
        pg.ok("SELECT body,grp FROM mixed ORDER BY id", [[body, "10"], [None, None]])
        pg.ok("BEGIN", status=b"T")
        pg.ok("UPDATE mixed SET body='changed' WHERE id=1", status=b"T")
        pg.ok("ROLLBACK")
        pg.ok("SELECT body FROM mixed WHERE id=1", [[body]])


def startup_key(messages):
    keys = [struct.unpack("!II", body) for tag, body in messages if tag == b"K"]
    check(len(keys) == 1, "missing BackendKeyData")
    return keys[0]


def notices(messages):
    return [body for tag, body in messages if tag == b"N"]


def expect_terminated(pg):
    """FATAL 57P01 as PostgreSQL's pg_terminate_backend sends it, then EOF."""
    messages = []
    try:
        while True:
            messages.append(pg.message())
    except (EOFError, ConnectionResetError, ConnectionAbortedError):
        pass
    found = errors(messages)
    check(len(found) == 1 and found[0]["C"] == "57P01" and found[0]["S"] == "FATAL" and
          found[0]["M"] == "terminating connection due to administrator command", f"expected FATAL 57P01, got {messages!r}")
    check(not rows(messages) and all(tag != b"Z" for tag, _ in messages), f"terminated session replied: {messages!r}")


def wait_rows(pg, sql, expected, status=b"I", timeout=3):
    deadline = time.monotonic() + timeout
    while True:
        observed = rows(pg.ok(sql, status=status))
        if observed == expected or time.monotonic() >= deadline:
            check(observed == expected, f"{sql!r}: got {observed!r}, expected {expected!r}")
            return
        time.sleep(0.02)


def test_activity_and_signals(binary):
    """pg_stat_activity, pg_cancel_backend and pg_terminate_backend through the
    server's activity registry (ZPM B12 wave 7), as PostgreSQL 18.7 does them."""
    with Server(binary, max_clients=6) as server:
        clients = []
        try:
            def open_client(name):
                pg = PG(server.raw())
                clients.append(pg)
                pid = startup_key(pg.startup())[0]
                pg.ok(f"SET application_name = '{name}'")
                return pg, pid, pg.sock.getsockname()[1]

            a, a_pid, a_port = open_client("activity-a")
            b, b_pid, b_port = open_client("activity-b")
            a.ok("SELECT pg_backend_pid()", [[str(a_pid)]])
            listing = ("SELECT pid, datname, usename, application_name, client_addr::text, client_port, "
                       "backend_start <= now(), state, backend_type FROM pg_stat_activity ORDER BY pid")
            expected = sorted([[str(a_pid), "ramsql", "ramsql", "activity-a", "127.0.0.1/32", str(a_port), "t", "active", "client backend"],
                               [str(b_pid), "ramsql", "ramsql", "activity-b", "127.0.0.1/32", str(b_port), "t", "idle", "client backend"]],
                              key=lambda row: int(row[0]))
            a.ok(listing, expected)
            # Statements of a transaction block are recorded on either lane
            # (autocommit parallel reads are not; OPERATIONS.md).
            b.ok("BEGIN", status=b"T")
            b.ok("SELECT 41 + 1", [["42"]], status=b"T")
            a.ok(f"SELECT query, state, xact_start IS NOT NULL FROM pg_stat_activity WHERE pid = {b_pid}",
                 [["SELECT 41 + 1", "idle in transaction", "t"]])
            own = "SELECT query FROM pg_stat_activity WHERE pid = pg_backend_pid()"
            a.ok(own, [[own]])
            # A statement longer than -Dtext-bytes does not break the view.
            long_statement = "SELECT '" + "q" * 300 + "' IS NOT NULL"
            b.ok(long_statement, [["t"]], status=b"T")
            shown = rows(a.ok(f"SELECT query FROM pg_stat_activity WHERE pid = {b_pid}"))
            check(len(shown) == 1 and long_statement.startswith(shown[0][0]) and len(shown[0][0]) >= 100, shown)
            b.ok("COMMIT")
            a.ok(f"SELECT state, xact_start IS NULL FROM pg_stat_activity WHERE pid = {b_pid}", [["idle", "t"]])

            # Unknown pid: false with PostgreSQL's WARNING; own statement: 57014.
            messages = a.ok("SELECT pg_terminate_backend(999999)", [["f"]])
            check(any(b"PID 999999 is not a PostgreSQL backend process" in body for body in notices(messages)), "missing WARNING")
            expect_error(a.query("SELECT pg_cancel_backend(pg_backend_pid())"), "57014")

            # A statement parked on a lock: cancel (57014), then terminate.
            a.ok("CREATE TABLE activity_locks (id INT PRIMARY KEY)")
            a.ok("BEGIN", status=b"T")
            a.ok("LOCK TABLE activity_locks IN ACCESS EXCLUSIVE MODE", status=b"T")
            b.sock.sendall(query_packet("SELECT * FROM activity_locks"))
            waiting = f"SELECT state, wait_event_type, wait_event FROM pg_stat_activity WHERE pid = {b_pid}"
            wait_rows(a, waiting, [["active", "Lock", "relation"]], status=b"T")
            a.ok(f"SELECT pg_cancel_backend({b_pid})", [["t"]], status=b"T")
            expect_error(b.ready(), "57014")
            b.ok("SELECT 1", [["1"]])
            b.sock.sendall(query_packet("SELECT * FROM activity_locks"))
            wait_rows(a, waiting, [["active", "Lock", "relation"]], status=b"T")
            a.ok(f"SELECT pg_terminate_backend({b_pid})", [["t"]], status=b"T")
            expect_terminated(b)
            a.ok("ROLLBACK")

            # Idle in transaction holding locks: rolled back, locks released.
            c, c_pid, _ = open_client("activity-c")
            c.ok("BEGIN", status=b"T")
            c.ok("INSERT INTO activity_locks VALUES (1)", status=b"T")
            c.ok("LOCK TABLE activity_locks IN ACCESS EXCLUSIVE MODE", status=b"T")
            a.ok(f"SELECT state FROM pg_stat_activity WHERE pid = {c_pid}", [["idle in transaction"]])
            a.ok(f"SELECT pg_terminate_backend({c_pid})", [["t"]])
            expect_terminated(c)
            wait_rows(a, "SELECT count(*) FROM pg_stat_activity", [["1"]])
            a.ok("BEGIN", status=b"T")
            a.ok("SET LOCAL lock_timeout = 2000", status=b"T")
            a.ok("LOCK TABLE activity_locks IN ACCESS EXCLUSIVE MODE", status=b"T")
            a.ok("SELECT count(*) FROM activity_locks", [["0"]], status=b"T")
            a.ok("ROLLBACK")

            # Its own session: FATAL 57P01 replaces the statement's reply.
            d, _, _ = open_client("activity-d")
            d.sock.sendall(query_packet("SELECT pg_terminate_backend(pg_backend_pid())"))
            expect_terminated(d)
            wait_rows(a, "SELECT count(*) FROM pg_stat_activity", [["1"]])
            a.ok("SELECT 1", [["1"]])
            check(server.process.poll() is None, f"server exited: {list(server.errors)!r}")
        finally:
            for pg in clients:
                pg.close()


def test_random_and_sleep(server):
    """Store.entropy and Store.sleep (ZPM functions lane)."""
    pg = PG(server.raw())
    try:
        key = startup_key(pg.startup())
        pg.ok("SELECT gen_random_uuid() <> gen_random_uuid(), uuid_extract_version(gen_random_uuid()), "
              "uuid_extract_version(uuidv7()), random() >= 0", [["t", "4", "7", "t"]])
        pg.ok("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        pg.ok("SELECT length(encode(gen_random_bytes(16), 'hex')), gen_salt('bf') LIKE '$2a$06$%'", [["32", "t"]])
        for delay, query in [(0.02, "SELECT pg_sleep(0.02)"),
                             (0.2, "SELECT pg_sleep(0.2)"),
                             (0.05, "SELECT pg_sleep_for('50 ms')")] * 3:
            # Python <=3.12 on Windows can use GetTickCount64 (15.6 ms
            # resolution) for monotonic(), coarser than our 1 ms tolerance.
            # perf_counter is monotonic QPC there. Keep the actual bound.
            started = time.perf_counter()
            pg.ok(query, [[""]])
            elapsed = time.perf_counter() - started
            check(delay - 0.001 <= elapsed < 3,
                  f"{query} took {elapsed:.6f} s; requested {delay} s")
        pg.ok("SET statement_timeout = 100")
        started = time.perf_counter()
        expect_error(pg.query("SELECT pg_sleep(10)"), "57014")
        elapsed = time.perf_counter() - started
        check(elapsed < 1, f"statement_timeout stopped pg_sleep after {elapsed:.3f} s")
        pg.ok("SET statement_timeout = 0")
        # A CancelRequest interrupts a sleeping statement within a step.
        pg.sock.sendall(query_packet("SELECT pg_sleep(10)"))
        time.sleep(0.1)
        started = time.perf_counter()
        with server.raw() as cancel:
            cancel.sendall(struct.pack("!IIII", 16, 80877102, *key))
            expect_closed(PG(cancel))
        expect_error(pg.ready(), "57014")
        elapsed = time.perf_counter() - started
        check(elapsed < 1, f"CancelRequest stopped pg_sleep after {elapsed:.3f} s")
        pg.ok("SELECT 1", [["1"]])
    finally:
        pg.close()


def test_out_of_line_values(binary):
    """Values longer than -Dtext-bytes in the value heap (ZPM B12 wave 7), on
    the exclusive lane and, with --workers, on the parallel read lane."""
    caps = json.loads(subprocess.check_output([str(binary), "--capabilities"]))
    mib = 1024 * 1024
    check(caps["value_heap_bytes"] == 64 * mib and caps["max_value_bytes"] == mib and
          caps["value_scratch_bytes"] == 16 * mib and caps["result_value_bytes_per_client"] == mib, caps)
    check(caps["runtime_transaction_bytes"] >= 2 * caps["max_value_bytes"], caps)
    off = json.loads(subprocess.check_output([str(binary), "--capabilities", "--value-heap-bytes", "0"]))
    check(off["value_heap_bytes"] == off["max_value_bytes"] == off["result_value_bytes_per_client"] == 0, off)
    check(0 <= caps["backing_bytes"] - off["backing_bytes"] - 80 * mib < 16, (off["backing_bytes"], caps["backing_bytes"]))
    for bad in (("--max-value-bytes", "1"), ("--value-heap-bytes", "1048576", "--max-value-bytes", "2097152"),
                ("--value-heap-bytes", "0", "--max-value-bytes", "4096"),
                ("--max-value-bytes", "1048576", "--value-scratch-bytes", "4096"),
                ("--transaction-bytes", "1048576", "--max-value-bytes", "2097152")):
        refused = subprocess.run([str(binary), "--capabilities", *bad], capture_output=True, text=True)
        check(refused.returncode != 0 and "InvalidServerOptions" in refused.stderr, f"{bad}: {refused.stderr!r}")
    # Defaults follow an explicit change-record buffer: two values fit it.
    small = json.loads(subprocess.check_output([str(binary), "--capabilities", "--transaction-bytes", str(mib)]))
    check(small["max_value_bytes"] == (mib - 65536) // 2 and small["runtime_transaction_bytes"] == mib, small)
    larger = json.loads(subprocess.check_output([str(binary), "--capabilities", "--max-value-bytes", str(8 * mib),
                                                 "--value-heap-bytes", str(32 * mib)]))
    check(larger["value_scratch_bytes"] == 128 * mib and larger["runtime_transaction_bytes"] >= 16 * mib + 65536, larger)

    text = "y" * 100000
    document = '{"k": "' + "x" * 1000000 + '"}'
    with Server(binary) as server:
        with connection(server) as pg:
            pg.ok("CREATE TABLE wide_values (id INT PRIMARY KEY, j JSONB, t TEXT, b BYTEA)")
            pg.ok("INSERT INTO wide_values VALUES (1, ('{\"k\": \"' || repeat('x', 1000000) || '\"}')::jsonb, "
                  "repeat('y', 100000), ('\\x' || repeat('ab', 50000))::bytea)")
            pg.ok("INSERT INTO wide_values VALUES (2, '{\"k\": \"small\"}', 'short', '\\x01')")
            pg.ok("SELECT id, length(j ->> 'k'), length(t), md5(t) FROM wide_values ORDER BY id",
                  [["1", "1000000", "100000", hashlib.md5(text.encode()).hexdigest()],
                   ["2", "5", "5", hashlib.md5(b"short").hexdigest()]])
            pg.ok("SELECT j, t FROM wide_values WHERE id = 1", [[document, text]])
            pg.ok("SELECT b FROM wide_values WHERE id = 1", [["\\x" + "ab" * 50000]])
            # An UPDATE of another column shares the value; changing it
            # stores a new one.
            pg.ok("UPDATE wide_values SET t = t || 'z' WHERE id = 1")
            pg.ok("UPDATE wide_values SET b = NULL WHERE id = 1")
            pg.ok("SELECT length(t), right(t, 2), length(j ->> 'k') FROM wide_values WHERE id = 1", [["100001", "yz", "1000000"]])
            pg.ok("SELECT length(repeat('z', 1000000)), length(repeat('z', 1000000) || 'q')", [["1000000", "1000001"]])
            expect_error(pg.query("SELECT repeat('z', 2000000)"), "54000")
            # Rewriting a value many times reclaims the 64 MiB heap.
            for round_number in range(80):
                pg.ok(f"UPDATE wide_values SET t = repeat('{chr(97 + round_number % 26)}', 1000000) WHERE id = 1")
            pg.ok("SELECT length(t), left(t, 1) FROM wide_values WHERE id = 1", [["1000000", chr(97 + 79 % 26)]])
            pg.ok("DELETE FROM wide_values WHERE id = 1")
            pg.ok("SELECT count(*) FROM wide_values", [["1"]])
    with Server(binary, extra_arguments=("--value-heap-bytes", "0")) as server:
        with connection(server) as pg:
            expect_error(pg.query("SELECT repeat('z', 1000)"), "54000")


def main():
    global cases
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(__file__).resolve().parents[1] / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql")
    parser.add_argument("--binary", type=Path, default=default)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--integral-version-banks", action="store_true")
    args = parser.parse_args()
    Server.test_workers = args.workers
    binary = args.binary.resolve(strict=True)
    started = time.monotonic()
    with Server(binary) as server:
        for test in (test_crud_shared, test_parameterized_primary_key, test_read_error_reports, test_catalog_read_routing,
                     test_routine_queries_extended,
                     test_detached_relation_locks,
                     test_fragmented_and_coalesced, test_ssl_negotiation,
                     test_half_close_and_partial_reads,
                     test_protocol_errors, test_fatal_frames, test_truncated_disconnect,
                     test_transactions_and_disconnect, test_slow_reader_fairness, test_random_and_sleep):
            test(server)
            check(server.process.poll() is None, f"server exited after {test.__name__}: {list(server.errors)!r}")
            cases += 1
    # Exercise all connection slots independently of the machine's transient
    # memory headroom. test_machine_capacity checks the budget rejection path.
    with Server(binary, extra_arguments=("--result-rows", "128")) as pool_server:
        test_pool_exhaustion(pool_server)
        check(pool_server.process.poll() is None, f"pool server exited: {list(pool_server.errors)!r}")
        cases += 1
    # Only a server with several workers parses ahead of its writer section.
    if args.workers == 1:
        with Server(binary, extra_arguments=("--workers", "4")) as worker_server:
            test_routine_queries_extended(worker_server)
            check(worker_server.process.poll() is None, f"worker server exited: {list(worker_server.errors)!r}")
            cases += 1
    test_idle_expiry(binary)
    cases += 1
    test_idle_after_held_reactor(binary)
    cases += 1
    test_temporal_read_routing(binary)
    cases += 1
    test_running_query_controls(binary)
    cases += 1
    test_statement_endings(binary)
    cases += 1
    test_activity_and_signals(binary)
    cases += 1
    if args.workers > 1:
        test_read_cache(binary)
        cases += 1
    banked = json.loads(subprocess.run([str(binary), "--capabilities"], check=True, capture_output=True,
                                       timeout=15).stdout).get("table_banks", False)
    # Table banks refuse the fixed-slot --table-integral-words layouts these
    # cases exercise; tools/test_wide_schema.py covers banked storage.
    if args.integral_version_banks and not banked:
        test_integral_version_banks(binary)
        test_mixed_version_banks(binary)
        cases += 1
    test_out_of_line_values(binary)
    cases += 1
    print(json.dumps({"suite": "server", "pass": True, "cases": cases,
                      "assertions": assertions, "seconds": round(time.monotonic() - started, 3)}))


if __name__ == "__main__":
    main()
