"""PostgreSQL cluster routing, WAL isolation and process restart contract."""

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

from test_persistence import DurableServer, wal_bytes
from test_server import PG, errors
import test_auth as scram


SMALL_PROFILE = ("--database-cluster", "--rows", "32", "--versions", "64",
                 "--work-rows", "64", "--result-rows", "16")


@contextmanager
def connect(server, database, expected=None, user="postgres"):
    with socket.create_connection(("127.0.0.1", server.port), timeout=8) as sock:
        pg = PG(sock)
        parameters = f"user\0{user}\0database\0{database}\0\0".encode()
        pg.fragments(struct.pack("!II", len(parameters) + 8, 196608) + parameters)
        if expected is not None:
            message = pg.message()
            assert errors([message])[0]["C"] == expected, message
            assert sock.recv(1) == b"", "failed admission did not close"
            yield None
        else:
            messages = pg.ready()
            assert not errors(messages)
            assert (b"R", b"\0\0\0\0") in messages
            yield pg
            pg.close()


def error_code(pg, statement):
    found = errors(pg.query(statement))
    return found[0]["C"] if found else None


def command(pg, statement, tag):
    assert (b"C", tag.encode() + b"\0") in pg.ok(statement), statement


def prove(binary, base):
    def server(create=False):
        return DurableServer(binary, base, create=create, storage_options=SMALL_PROFILE)

    with server(create=True) as live, connect(live, "") as primary:
        primary.ok("SELECT current_database()", [["postgres"]])
        primary.ok("SELECT oid, datistemplate, datallowconn FROM pg_database WHERE datname='template0'",
                   [["4", "t", "f"]])
        assert error_code(primary, "DROP DATABASE template0") == "42809"
        assert error_code(primary, "CREATE DATABASE template0") == "42P04"
        with connect(live, "template0", "55000"):
            pass
        command(primary, "CREATE DATABASE ramsql_tdd_child", "CREATE DATABASE")
        primary.ok("SELECT datname FROM pg_database WHERE datname='ramsql_tdd_child'", [["ramsql_tdd_child"]])
        command(primary, "DROP DATABASE ramsql_tdd_child", "DROP DATABASE")
        with connect(live, "ghost", "3D000"):
            pass
        with connect(live, "postgres", "42501", user="unauthorized"):
            pass
        concurrent = subprocess.run(server().command(), capture_output=True, text=True, timeout=20)
        assert concurrent.returncode != 0 and not concurrent.stdout, concurrent
        assert "DataDirectoryBusy" in concurrent.stderr, concurrent.stderr
        target = base.with_suffix(".backup")
        backup = subprocess.run([str(binary), "--database-cluster", "--data", str(base),
                                 "--backup-to", str(target)], capture_output=True, text=True, timeout=15)
        assert backup.returncode != 0 and "InvalidServerOptions" in backup.stderr and not target.exists(), backup
        primary.ok("CREATE TABLE shared (id INT PRIMARY KEY)")
        primary.ok("INSERT INTO shared VALUES (10)")
        primary.ok("BEGIN", status=b"T")
        assert error_code(primary, "CREATE DATABASE forbidden") == "25001"
        primary.ok("ROLLBACK")
        assert error_code(primary, """CREATE DATABASE unsupported_locale WITH TEMPLATE = template0 LOCALE = 'C.UTF-8'""") == "0A000"
        primary.ok("SELECT datname FROM pg_database WHERE datname='unsupported_locale'", [])
        command(primary, """CREATE DATABASE "Isolated DB" WITH TEMPLATE = template0 ENCODING = 'UTF8' LOCALE_PROVIDER = libc LOCALE = 'C'""",
                "CREATE DATABASE")
        assert error_code(primary, 'CREATE DATABASE "Isolated DB"') == "42P04"
        command(primary, 'ALTER DATABASE "Isolated DB" OWNER TO "ramsql"', "ALTER DATABASE")
        # ExecAlterOwnerStmt: an unknown new owner is 42704. The owner is
        # stored, so the role cannot be dropped while it owns the database.
        assert error_code(primary, 'ALTER DATABASE "Isolated DB" OWNER TO another_owner') == "42704"
        primary.ok("CREATE ROLE another_owner")
        command(primary, 'ALTER DATABASE "Isolated DB" OWNER TO another_owner', "ALTER DATABASE")
        primary.ok("SELECT datdba::regrole::text FROM pg_database WHERE datname='Isolated DB'", [["another_owner"]])
        assert error_code(primary, "DROP ROLE another_owner") == "2BP01"
        command(primary, 'ALTER DATABASE "Isolated DB" RENAME TO renamed', "ALTER DATABASE")
        with connect(live, "Isolated DB", "3D000"):
            pass
        with connect(live, "renamed") as secondary:
            secondary.ok("SELECT current_database()", [["renamed"]])
            # Roles belong to the cluster.
            secondary.ok("SELECT rolname FROM pg_roles WHERE rolname='another_owner'", [["another_owner"]])
        command(primary, 'ALTER DATABASE renamed RENAME TO "Isolated DB"', "ALTER DATABASE")
        primary.ok("REASSIGN OWNED BY another_owner TO CURRENT_USER")
        primary.ok("DROP ROLE another_owner")
        with connect(live, "Isolated DB") as secondary:
            secondary.ok("SELECT current_database()", [["Isolated DB"]])
            assert error_code(secondary, "SELECT * FROM shared") == "42P01"
            secondary.ok("CREATE TABLE shared (id INT PRIMARY KEY)")
            secondary.ok("INSERT INTO shared VALUES (20)")
            assert error_code(secondary, 'DROP DATABASE "Isolated DB"') == "55006"
            assert error_code(primary, 'DROP DATABASE "Isolated DB"') == "55006"
            primary.ok("SELECT * FROM shared", [["10"]])
        # DurableServer exits by killing the process.
    assert not base.exists(), "cluster mode reused the single-database path"
    primary_wal = Path(str(base) + ".db-5.wal")
    secondary_wal = Path(str(base) + ".db-7.wal")
    with server() as live, connect(live, "postgres") as primary:
        primary.ok("SELECT * FROM shared", [["10"]])
        with connect(live, "Isolated DB") as secondary:
            secondary.ok("SELECT * FROM shared", [["20"]])
        deadline = time.monotonic() + 8
        while True:
            found = error_code(primary, 'DROP DATABASE "Isolated DB"')
            if found is None:
                break
            assert found == "55006" and time.monotonic() < deadline
            time.sleep(0.02)
        with connect(live, "Isolated DB", "3D000"):
            pass
        primary.ok("SELECT datname FROM pg_catalog.pg_database ORDER BY datname", [["postgres"], ["template0"], ["template1"]])
        command(primary, 'DROP DATABASE IF EXISTS "Isolated DB"', "DROP DATABASE")
        command(primary, 'CREATE DATABASE "Isolated DB"', "CREATE DATABASE")
        with connect(live, "Isolated DB") as secondary:
            assert error_code(secondary, "SELECT * FROM shared") == "42P01"
    assert not secondary_wal.exists()
    with server() as live, connect(live, "postgres") as primary:
        primary.ok("SELECT * FROM shared", [["10"]])
        with connect(live, "Isolated DB") as secondary:
            assert error_code(secondary, "SELECT * FROM shared") == "42P01"

    # A real, parseable database WAL from this cluster is insufficient when
    # it belongs to a different database OID.
    recreated_wal = Path(str(base) + ".db-8.wal")
    recreated_wal.rename(recreated_wal.with_suffix(".original"))
    shutil.copyfile(primary_wal, recreated_wal)
    result = subprocess.run(server().command(), capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and not result.stdout, result
    assert "InvalidDatabaseIdentity" in result.stderr, result.stderr


def prove_legacy_template_name(binary, base, name):
    def server(create=False):
        return DurableServer(binary, base, create=create, storage_options=SMALL_PROFILE)

    with server(create=True) as live, connect(live, "postgres") as primary:
        command(primary, "CREATE DATABASE legacy_db", "CREATE DATABASE")
        with connect(live, "legacy_db") as peer:
            peer.ok("CREATE TABLE existing_data(id integer)")
            peer.ok("INSERT INTO existing_data VALUES (7)")

    # Older journals allow a user database called template0. Its WAL binds
    # to cluster identity and OID. The cluster journal carries the name.
    catalog = Path(str(base) + ".cluster")
    journal = bytearray(catalog.read_bytes())
    trailer_size, payload_size = 16, 18
    payload = len(journal) - trailer_size - payload_size
    trailer = payload + payload_size
    assert journal[payload] == 2 and journal[payload + 9:trailer] == b"legacy_db"
    journal[payload + 9:trailer] = name.encode()
    struct.pack_into("<I", journal, trailer, zlib.crc32(journal[payload:trailer]))
    catalog.write_bytes(journal)

    with server() as live, connect(live, "postgres") as primary:
        primary.ok(f"SELECT oid, datistemplate, datallowconn FROM pg_database WHERE datname='{name}'",
                   [["6", "f", "t"]])
        with connect(live, name) as peer:
            peer.ok("SELECT id FROM existing_data", [["7"]])
        if name == "template0":
            assert error_code(primary, "CREATE DATABASE ambiguous TEMPLATE template0") == "0A000"
            primary.ok("SELECT datname FROM pg_database WHERE datname='ambiguous'", [])
        else:
            command(primary, "CREATE DATABASE other", "CREATE DATABASE")
            with connect(live, "other") as peer:
                assert error_code(peer, "SELECT id FROM existing_data") == "42P01"


def prove_named_template(binary, base):
    def server(create=False):
        return DurableServer(binary, base, create=create, prepared=2, storage_options=SMALL_PROFILE)

    with server(create=True) as live, connect(live, "postgres") as primary:
        assert error_code(primary, "CREATE DATABASE absent_copy TEMPLATE ghost") == "3D000"
        command(primary, 'CREATE DATABASE "Sales Source"', "CREATE DATABASE")
        with connect(live, "Sales Source") as source:
            source.ok("CREATE TABLE sales(id integer PRIMARY KEY)")
            source.ok("CREATE VIEW sale_ids AS SELECT id FROM sales")
            source.ok("INSERT INTO sales VALUES (1)")
            source.ok("BEGIN", status=b"T")
            source.ok("INSERT INTO sales VALUES (2)", status=b"T")
            command(source, "PREPARE TRANSACTION 'template_commit'", "PREPARE TRANSACTION")
            assert error_code(primary, '''CREATE DATABASE "Sales Copy" TEMPLATE "Sales Source"''') == "55006"
        assert error_code(primary, '''CREATE DATABASE "Sales Copy" TEMPLATE "Sales Source"''') == "55006"
        with connect(live, "Sales Source") as source:
            command(source, "COMMIT PREPARED 'template_commit'", "COMMIT PREPARED")
            source.ok("BEGIN", status=b"T")
            source.ok("INSERT INTO sales VALUES (3)", status=b"T")
            command(source, "PREPARE TRANSACTION 'template_abort'", "PREPARE TRANSACTION")
            command(source, "ROLLBACK PREPARED 'template_abort'", "ROLLBACK PREPARED")
            command(source, '''CREATE DATABASE "Sales Copy" TEMPLATE "Sales Source"''', "CREATE DATABASE")
            source.ok("INSERT INTO sales VALUES (4)")
        with connect(live, "Sales Copy") as copied:
            copied.ok("SELECT oid FROM pg_database WHERE datname='Sales Copy'", [["7"]])
            copied.ok("SELECT id FROM sale_ids ORDER BY id", [["1"], ["2"]])
            copied.ok("INSERT INTO sales VALUES (5)")

    with server() as live, connect(live, "Sales Source") as source, connect(live, "Sales Copy") as copied:
        source.ok("SELECT id FROM sale_ids ORDER BY id", [["1"], ["2"], ["4"]])
        copied.ok("SELECT id FROM sale_ids ORDER BY id", [["1"], ["2"], ["5"]])


def prove_writable_template(binary, base):
    def server(create=False):
        return DurableServer(binary, base, create=create, storage_options=SMALL_PROFILE)

    wal = Path(str(base) + ".db-1.wal")
    catalog = Path(str(base) + ".cluster")
    with server(create=True) as live, connect(live, "postgres") as primary:
        primary.ok("SELECT oid, datistemplate, datallowconn FROM pg_database WHERE datname='template1'",
                   [["1", "t", "t"]])
        assert error_code(primary, "DROP DATABASE template1") == "42809"
        assert error_code(primary, "CREATE DATABASE template1") == "42P04"
        assert not wal.exists()
        with connect(live, "template1") as template:
            template.ok("SELECT current_database()", [["template1"]])
    identity = wal_bytes(wal)
    raw = catalog.read_bytes()
    # The writable template identity WAL was linked and flushed, but the
    # tail of the catalog marker did not reach stable storage.
    marker_bytes = 32 + 9 + 16
    assert raw[len(raw) - marker_bytes + 32] == 4 and len(identity) == 68
    catalog.write_bytes(raw[:-2])

    with server() as live, connect(live, "postgres") as primary:
        with connect(live, "template1") as template:
            template.ok("CREATE TABLE seeded(id integer PRIMARY KEY)")
            template.ok("INSERT INTO seeded VALUES (6)")
            assert error_code(primary, "CREATE DATABASE inherited") == "55006"
            command(template, "CREATE DATABASE inherited", "CREATE DATABASE")
            template.ok("INSERT INTO seeded VALUES (7)")
        command(primary, "CREATE DATABASE clean TEMPLATE template0", "CREATE DATABASE")
        with connect(live, "inherited") as inherited, connect(live, "clean") as clean:
            inherited.ok("SELECT id FROM seeded", [["6"]])
            assert error_code(clean, "SELECT id FROM seeded") == "42P01"

    with server() as live, connect(live, "template1") as template, connect(live, "inherited") as inherited:
        template.ok("SELECT id FROM seeded ORDER BY id", [["6"], ["7"]])
        inherited.ok("SELECT id FROM seeded", [["6"]])
    wal.rename(wal.with_suffix(".missing"))
    failed = subprocess.run(server().command(), capture_output=True, text=True, timeout=30)
    assert failed.returncode != 0 and "FileNotFound" in failed.stderr, failed


def prove_interrupted_create(binary, base, clone=False):
    def server(create=False):
        return DurableServer(binary, base, create=create, storage_options=SMALL_PROFILE)

    catalog = Path(str(base) + ".cluster")
    creation = "CREATE DATABASE orphan" + (" TEMPLATE postgres" if clone else "")
    with server(create=True) as live, connect(live, "postgres") as primary:
        if clone:
            primary.ok("CREATE TABLE snapshot_rows(id integer PRIMARY KEY)")
            primary.ok("INSERT INTO snapshot_rows VALUES (1)")
        command(primary, creation, "CREATE DATABASE")
    # Model a power cut just before publication after the reservation and
    # identity WAL have reached stable storage. No acknowledgement survives.
    raw = catalog.read_bytes()
    header_size, trailer_size = 32, 16
    offset = 0
    last = 0
    while offset < len(raw):
        last = offset
        payload_length = struct.unpack_from("<I", raw, offset + 12)[0]
        offset += header_size + payload_length + trailer_size
    assert offset == len(raw)
    assert raw[last + header_size] == 2, "final journal record must be CREATE"
    catalog.write_bytes(raw[:last + header_size + 2])
    assert Path(str(base) + ".db-6.wal").exists()
    with server() as live, connect(live, "postgres") as primary:
        with connect(live, "orphan", "3D000"):
            pass
        if clone:
            primary.ok("INSERT INTO snapshot_rows VALUES (2)")
        command(primary, creation, "CREATE DATABASE")
        primary.ok("SELECT oid FROM pg_database WHERE datname='orphan'", [["7"]])
        if clone:
            with connect(live, "orphan") as copied:
                copied.ok("SELECT id FROM snapshot_rows ORDER BY id", [["1"], ["2"]])
    assert Path(str(base) + ".db-6.wal").exists()
    assert Path(str(base) + ".db-7.wal").exists()


def prove_scram(binary, base):
    verifier = base.with_suffix(".verifier")
    password, salt = b"owned-test-password", b"owned-test-salt!"
    verifier.write_bytes(scram.make_verifier(password, salt))

    class ScramServer(DurableServer):
        def command(self):
            args = super().command()
            args.remove("--insecure-local")
            return args + ["--auth-verifier-file", str(verifier)]

    def login(server, database, supplied, expected=None):
        with socket.create_connection(("127.0.0.1", server.port), timeout=8) as sock:
            body = ("user\0postgres\0database\0" + database + "\0\0").encode()
            sock.sendall(struct.pack("!II", len(body) + 8, 196608) + body)
            assert scram.receive(sock) == (b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256\0\0")
            bare, first, fields, _ = scram.challenge(sock)
            proof, signature = scram.raw_final(bare, first, fields, scram.proof_keys(supplied, salt, 4096))
            if expected is None:
                scram.finish(sock, proof, signature)
                PG(sock).ok("SELECT current_database()", [[database]])
            else:
                sock.sendall(scram.frame(b"p", proof))
                assert errors([scram.receive(sock)])[0]["C"] == expected
                assert sock.recv(1) == b"", "rejected SCRAM route stayed open"

    with ScramServer(binary, base, create=True, storage_options=SMALL_PROFILE) as live:
        login(live, "missing", b"wrong", "28P01")
        login(live, "missing", password, "3D000")
        login(live, "postgres", password)


def prove_prepared_scope(binary, base):
    def server(create=False):
        return DurableServer(binary, base, create=create, prepared=2, storage_options=SMALL_PROFILE)

    def prepare(session, key, gid, expected=None):
        session.ok("BEGIN", status=b"T")
        session.ok(f"INSERT INTO t VALUES ({key})", status=b"T")
        source = f"PREPARE TRANSACTION '{gid}'"
        if expected is None:
            command(session, source, "PREPARE TRANSACTION")
        else:
            messages = session.query(source)
            assert errors(messages)[0]["C"] == expected, messages
            assert (b"Z", b"I") in messages, messages

    with server(create=True) as live, connect(live, "postgres") as primary:
        command(primary, "CREATE DATABASE peer", "CREATE DATABASE")
        with connect(live, "peer") as peer:
            primary.ok("CREATE TABLE t(id INT PRIMARY KEY)")
            peer.ok("CREATE TABLE t(id INT PRIMARY KEY)")
            prepare(primary, 1, "shared_gid")
            prepare(peer, 2, "shared_gid", "42710")
            prepare(peer, 3, "second_gid")
            prepare(primary, 4, "third_gid", "53200")
            assert error_code(peer, "COMMIT PREPARED 'shared_gid'") == "0A000"
            assert error_code(primary, "ROLLBACK PREPARED 'second_gid'") == "0A000"

    too_small = DurableServer(binary, base, prepared=1, storage_options=SMALL_PROFILE)
    denied = subprocess.run(too_small.command(), capture_output=True, text=True, timeout=20)
    assert denied.returncode and not denied.stdout and "TransactionCapacity" in denied.stderr, denied

    with server() as live, connect(live, "postgres") as primary, connect(live, "peer") as peer:
        primary.ok("SELECT id FROM t", [])
        peer.ok("SELECT id FROM t", [])
        assert error_code(peer, "COMMIT PREPARED 'shared_gid'") == "0A000"
        command(primary, "ROLLBACK PREPARED 'shared_gid'", "ROLLBACK PREPARED")
        command(peer, "COMMIT PREPARED 'second_gid'", "COMMIT PREPARED")
        prepare(peer, 5, "shared_gid")
        command(peer, "COMMIT PREPARED 'shared_gid'", "COMMIT PREPARED")
        primary.ok("SELECT id FROM t", [])
        peer.ok("SELECT id FROM t ORDER BY id", [["3"], ["5"]])


role_assertions = 0


def verify(ok, message="cluster role login contract failed"):
    global role_assertions
    role_assertions += 1
    assert ok, message


def role_login(port, user, database, password, extra=()):
    """A raw SCRAM login: ("ok", PG, salt, rounds) or ("refused", SQLSTATE,
    authenticated, salt, rounds); authenticated is AuthenticationOk seen."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=8)
    fields_text = ["user", user, "database", database, *extra]
    body = ("\0".join(fields_text) + "\0\0").encode()
    sock.sendall(struct.pack("!II", len(body) + 8, 196608) + body)
    tag, payload = scram.receive(sock)
    if tag == b"E":
        code = errors([(tag, payload)])[0]["C"]
        sock.close()
        return "refused", code, False, None, None
    verify(tag == b"R" and payload == struct.pack("!I", 10) + b"SCRAM-SHA-256\0\0", "SCRAM was not offered")
    bare, first, fields, _ = scram.challenge(sock)
    salt, rounds = base64.b64decode(fields[b"s"]), int(fields[b"i"])
    proof, signature = scram.raw_final(bare, first, fields, scram.proof_keys(password, salt, rounds))
    sock.sendall(scram.frame(b"p", proof))
    pg = PG(sock)
    authenticated = False
    while True:
        tag, body = pg.message()
        if tag == b"R" and body[:4] == struct.pack("!I", 12):
            verify(body[4:] == signature, "server signature mismatch")
        elif tag == b"R":
            verify(body == struct.pack("!I", 0), "unexpected authentication frame")
            authenticated = True
        elif tag == b"E":
            code = errors([(tag, body)])[0]["C"]
            verify(sock.recv(1) == b"", "refused login stayed open")
            sock.close()
            return "refused", code, authenticated, salt, rounds
        elif tag == b"Z":
            verify(authenticated, "ReadyForQuery before AuthenticationOk")
            return "ok", pg, salt, rounds


def logs_in(port, user, database, password, extra=()):
    result = role_login(port, user, database, password, extra)
    verify(result[0] == "ok", f"{user}@{database} refused: {result!r}")
    pg = result[1]
    pg.ok("SELECT session_user, current_user, current_database()", [[user, user, database]])
    verify(True)
    return pg


def refused(port, user, database, password, code, after_authentication=False):
    result = role_login(port, user, database, password)
    verify(result[0] == "refused" and result[1] == code, f"{user}@{database}: wanted {code}, got {result!r}")
    verify(result[2] == after_authentication, f"{user}@{database}: AuthenticationOk {result[2]}, wanted {after_authentication}")
    return result


def prove_role_logins(binary, base, directory):
    """Role logins in a cluster: --auth-credentials-file and
    --auth-catalog-role. Roles belong to the cluster, as in PostgreSQL: a
    role has one password in every database; NOLOGIN, VALID UNTIL,
    CONNECTION LIMIT, per-database CONNECT, grants and row security apply;
    ALTER ROLE ... PASSWORD run in any database survives a restart; TLS
    works."""
    admin_password, bob_password = secrets.token_urlsafe(18).encode(), secrets.token_urlsafe(18).encode()
    admin_verifier, bob_verifier = directory / "cluster-admin.verifier", directory / "cluster-bob.verifier"
    admin_verifier.write_bytes(scram.make_verifier(admin_password, secrets.token_bytes(32)) + b"\n")
    bob_verifier.write_bytes(scram.make_verifier(bob_password, secrets.token_bytes(32)) + b"\n")
    credentials = directory / "cluster.credentials"
    provision = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "create_verifier.py"), "--output", str(credentials),
                                "--credential", "ramsql", str(admin_verifier), "--credential", "bob", str(bob_verifier)],
                               capture_output=True, timeout=20)
    verify(provision.returncode == 0, provision.stderr)

    class AuthServer(DurableServer):
        def __init__(self, *arguments, auth=(), **options):
            super().__init__(binary, base, *arguments, storage_options=SMALL_PROFILE, **options)
            self.auth = auth

        def command(self):
            args = super().command()
            args.remove("--insecure-local")
            return args + list(self.auth)

    with_file = ("--auth-credentials-file", str(credentials))

    # Startup options: role binding needs existing data and one source.
    for flags, diagnostic in (
        (("--create-data", *with_file), "InvalidServerOptions"),
        (("--auth-catalog-role",), "InvalidServerOptions"),
        ((*with_file, "--auth-user", "bob"), "InvalidServerOptions"),
        ((*with_file, "--auth-verifier-file", str(admin_verifier)), "InvalidServerOptions"),
    ):
        arguments = [str(binary), "--serve", "--data", str(base), "--port", "0", *SMALL_PROFILE, *flags]
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
        verify(result.returncode != 0 and not result.stdout and diagnostic in result.stderr, f"{flags}: {result!r}")

    with DurableServer(binary, base, create=True, storage_options=SMALL_PROFILE) as live:
        with connect(live, "postgres") as primary:
            for statement in (
                "CREATE ROLE alice LOGIN PASSWORD 'alice-primary'",
                "CREATE ROLE bob LOGIN",
                "CREATE ROLE locked NOLOGIN PASSWORD 'locked-pass'",
                "CREATE ROLE limited LOGIN CONNECTION LIMIT 1 PASSWORD 'limited-primary'",
                "CREATE ROLE expired LOGIN PASSWORD 'expired-pass' VALID UNTIL '2001-01-01 00:00:00+00'",
                "CREATE TABLE docs(id INT PRIMARY KEY, owner TEXT)",
                "INSERT INTO docs VALUES (1,'alice'),(2,'bob'),(3,'alice')",
                "GRANT SELECT ON docs TO alice",
                "GRANT SELECT ON docs TO bob",
                "ALTER TABLE docs ENABLE ROW LEVEL SECURITY",
                "CREATE POLICY visible_docs ON docs USING (id > 1)",
            ):
                primary.ok(statement)
            command(primary, "CREATE DATABASE sales", "CREATE DATABASE")
        with connect(live, "sales") as sales:
            for statement in (
                "CREATE ROLE carol LOGIN PASSWORD 'carol-sales'",
                "REVOKE CONNECT ON DATABASE sales FROM PUBLIC",
                "GRANT CONNECT ON DATABASE sales TO alice",
                "GRANT CONNECT ON DATABASE sales TO limited",
                "CREATE TABLE ledger(id INT PRIMARY KEY)",
                "INSERT INTO ledger VALUES (7)",
                "GRANT SELECT ON ledger TO alice",
            ):
                sales.ok(statement)

    with AuthServer(auth=with_file) as live:
        port = live.port
        # An SQL-set password works in every database.
        alice = logs_in(port, "alice", "postgres", b"alice-primary")
        alice.ok("SELECT id FROM docs ORDER BY id", [["2"], ["3"]])
        verify(error_code(alice, "INSERT INTO docs VALUES (4,'alice')") == "42501", "grant bypassed")
        verify(error_code(alice, "CREATE DATABASE refused") == "42501", "a role login created a database")
        verify(error_code(alice, "DROP DATABASE sales") == "42501", "a role login dropped a database it does not own")
        verify(error_code(alice, "ALTER DATABASE sales OWNER TO alice") == "42501", "a role login re-owned a database")
        verify(error_code(alice, "SET ROLE ramsql") == "42501", "SET ROLE escalated")
        verify(error_code(alice, "SET SESSION AUTHORIZATION ramsql") is not None, "SET SESSION AUTHORIZATION escalated")
        alice.close()
        alice_sales = logs_in(port, "alice", "sales", b"alice-primary")
        alice_sales.ok("SELECT id FROM ledger", [["7"]])
        verify(error_code(alice_sales, "SELECT * FROM docs") == "42P01", "databases share tables")
        alice_sales.close()
        refused(port, "alice", "postgres", b"wrong-password", "28P01")
        # A credentials-file role; sales grants CONNECT to others only.
        bob = logs_in(port, "bob", "postgres", bob_password)
        bob.ok("SELECT id FROM docs ORDER BY id", [["2"], ["3"]])
        bob.close()
        bob_sales = refused(port, "bob", "sales", bob_password, "42501", after_authentication=True)
        # Unknown users cost the same work: the stand-in has the file's profile.
        ghost = refused(port, "ghost", "postgres", b"anything", "28P01")
        wrong_bob = refused(port, "bob", "postgres", b"wrong-password", "28P01")
        verify(bob_sales is not None and len(ghost[3]) == len(wrong_bob[3]) == 32 and ghost[4] == wrong_bob[4] == 4096,
               "unknown users get a different SCRAM profile")
        verify(ghost[3] == refused(port, "ghost", "postgres", b"other", "28P01")[3], "stand-in salt is not stable")
        # InitPostgres checks after the password: NOLOGIN, CONNECT, VALID UNTIL.
        refused(port, "locked", "postgres", b"locked-pass", "28000", after_authentication=True)
        refused(port, "carol", "sales", b"carol-sales", "42501", after_authentication=True)
        logs_in(port, "carol", "postgres", b"carol-sales").close()
        refused(port, "expired", "postgres", b"expired-pass", "28P01")
        # CONNECTION LIMIT counts the role's sessions in every database.
        held = logs_in(port, "limited", "postgres", b"limited-primary")
        refused(port, "limited", "postgres", b"limited-primary", "53300", after_authentication=True)
        refused(port, "limited", "sales", b"limited-primary", "53300", after_authentication=True)
        held.close()
        # A startup option cannot change the authenticated identity.
        result = role_login(port, "alice", "postgres", b"alice-primary", ("options", "-c session_authorization=ramsql"))
        if result[0] == "ok":
            result[1].ok("SELECT session_user", [["alice"]])
            result[1].close()
        verify(result[0] == "ok" or result[2], f"session_authorization at startup: {result!r}")
        # The bootstrap superuser (file entry) administers the cluster.
        admin = logs_in(port, "ramsql", "postgres", admin_password)
        command(admin, "CREATE DATABASE extra", "CREATE DATABASE")
        command(admin, "DROP DATABASE extra", "DROP DATABASE")
        admin.close()
        admin_sales = logs_in(port, "ramsql", "sales", admin_password)
        admin_sales.ok("ALTER ROLE alice PASSWORD 'alice-sales-2'")
        admin_sales.close()
        refused(port, "alice", "sales", b"alice-primary", "28P01")
        refused(port, "alice", "postgres", b"alice-primary", "28P01")
        logs_in(port, "alice", "sales", b"alice-sales-2").close()
        logs_in(port, "alice", "postgres", b"alice-sales-2").close()
        # A missing database: 3D000 only after a valid configured password.
        refused(port, "bob", "nowhere", bob_password, "3D000")
        refused(port, "bob", "nowhere", b"wrong-password", "28P01")
        refused(port, "alice", "nowhere", b"alice-primary", "28P01")
        logs_in(port, "ramsql", "template1", admin_password).close()

    # Durable: SQL-set passwords and role attributes survive a restart.
    with AuthServer(auth=with_file) as live:
        logs_in(live.port, "alice", "sales", b"alice-sales-2").close()
        refused(live.port, "alice", "postgres", b"alice-primary", "28P01")
        refused(live.port, "locked", "postgres", b"locked-pass", "28000", after_authentication=True)

    # --auth-catalog-role with one verifier: SQL-set passwords still log in.
    catalog_role = ("--auth-catalog-role", "--auth-user", "ramsql", "--auth-verifier-file", str(admin_verifier))
    with AuthServer(auth=catalog_role) as live:
        logs_in(live.port, "ramsql", "postgres", admin_password).close()
        logs_in(live.port, "alice", "sales", b"alice-sales-2").close()
        refused(live.port, "bob", "postgres", bob_password, "28P01")
        refused(live.port, "carol", "sales", b"carol-sales", "42501", after_authentication=True)

    # TLS: SCRAM-SHA-256-PLUS to a routed database.
    import psycopg
    from test_auth_mysql_tds import identity
    ca, certificate, key = identity(directory)
    tls = (*with_file, "--tls-cert-der", str(certificate), "--tls-key-raw", str(key))
    with AuthServer(auth=tls) as live:
        settings = dict(host="127.0.0.1", port=live.port, connect_timeout=5, sslmode="verify-ca", sslrootcert=str(ca))
        with psycopg.connect(**settings, user="alice", password="alice-sales-2", dbname="sales", channel_binding="require") as db:
            verify(db.execute("SELECT session_user, current_database()").fetchone() == ("alice", "sales"))
            verify(db.execute("SELECT id FROM ledger").fetchall() == [(7,)])
        with psycopg.connect(**settings, user="bob", password=bob_password.decode(), dbname="postgres") as db:
            verify(db.execute("SELECT id FROM docs ORDER BY id").fetchall() == [(2,), (3,)])
        for user, password, database in (("alice", "alice-primary", "sales"), ("carol", "carol-sales", "sales")):
            try:
                psycopg.connect(**settings, user=user, password=password, dbname=database).close()
            except psycopg.OperationalError:
                verify(True)
            else:
                raise AssertionError(f"{user} logged in over TLS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1]
    binary = root / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql")
    parser.add_argument("binary", type=Path, nargs="?", default=binary)
    parser.add_argument("--output", type=Path, default=Path(".scratch/database-cluster"))
    parser.add_argument("--roles-only", action="store_true", help="run only the role login cases")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    case = Path(tempfile.mkdtemp(prefix="restart-", dir=args.output.resolve()))
    if args.roles_only:
        prove_role_logins(args.binary.resolve(), case / "roles.wal", case)
        print(json.dumps({"suite": "database-cluster-role-logins", "pass": True, "assertions": role_assertions}))
        return
    prove(args.binary.resolve(), case / "production.wal")
    prove_legacy_template_name(args.binary.resolve(), case / "legacy-template0.wal", "template0")
    prove_legacy_template_name(args.binary.resolve(), case / "legacy-template1.wal", "template1")
    prove_named_template(args.binary.resolve(), case / "named-template.wal")
    prove_writable_template(args.binary.resolve(), case / "writable-template.wal")
    prove_interrupted_create(args.binary.resolve(), case / "interrupted.wal")
    prove_interrupted_create(args.binary.resolve(), case / "interrupted-clone.wal", clone=True)
    prove_scram(args.binary.resolve(), case / "scram.wal")
    prove_prepared_scope(args.binary.resolve(), case / "prepared.wal")
    prove_role_logins(args.binary.resolve(), case / "roles.wal", case)
    print(json.dumps({"suite": "database-cluster-role-logins", "pass": True, "assertions": role_assertions}))
    print(f"PASS database routing, independent stores, leases, role logins and WAL recovery in {case}")


if __name__ == "__main__":
    main()
