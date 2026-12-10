"""Independent live SCRAM authentication and fail-closed startup contracts.

Python derives PostgreSQL verifiers and SCRAM proofs independently of Sig.
psycopg verifies real libpq interoperability. This suite deliberately requests
unencrypted loopback connections; TLS remains a separate production gate.
"""

import argparse
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
test_workers = 1
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
U32 = struct.Struct("!I")
assertions = 0


def check(ok, message="authentication contract failed"):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(message)


def frame(tag, payload=b""):
    return tag + U32.pack(len(payload) + 4) + payload


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        received = sock.recv(size - len(data))
        check(bool(received), "connection ended before the complete frame")
        data += received
    return bytes(data)


def receive(sock):
    header = exact(sock, 5)
    length = U32.unpack(header[1:])[0]
    check(4 <= length <= 65536, "invalid authentication frame length")
    return header[:1], exact(sock, length - 4)


def startup(user="postgres"):
    payload = U32.pack(196608) + b"user\0" + user.encode() + b"\0database\0postgres\0client_encoding\0UTF8\0\0"
    return U32.pack(len(payload) + 4) + payload


def proof_keys(password, salt, rounds):
    salted = hashlib.pbkdf2_hmac("sha256", password, salt, rounds)
    client_key = hmac.digest(salted, b"Client Key", "sha256")
    return client_key, hashlib.sha256(client_key).digest(), hmac.digest(salted, b"Server Key", "sha256")


def make_verifier(password, salt, rounds=4096):
    _, stored_key, server_key = proof_keys(password, salt, rounds)
    b64 = base64.b64encode
    return b"SCRAM-SHA-256$" + str(rounds).encode() + b":" + b64(salt) + b"$" + b64(stored_key) + b":" + b64(server_key)


@contextmanager
def running_server(binary, verifier):
    process = subprocess.Popen(
        [str(binary), "--memory", "--auth-user", "postgres", "--auth-verifier-file", str(verifier), "--port", "0", "--workers", str(test_workers)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
    errors = []

    def collect_errors():
        for line in process.stderr:
            errors.append(line)

    error_reader = threading.Thread(target=collect_errors, daemon=True)
    error_reader.start()
    try:
        line = lines.get(timeout=15)
        match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
        check(match is not None, "authenticated server did not start")
        yield int(match.group(1))
        check(process.poll() is None, "authenticated server crashed")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        process.stdout.close()
        error_reader.join(timeout=2)
        process.stderr.close()
        # Structured events below ERROR (startup, ready, auth_success,
        # auth_failure; monitor.sig) and the lifecycle lines are expected; anything else is not.
        unexpected = [line for line in errors if not re.match(r"^\S+ (?:INFO|DEBUG|WARNING) [a-z_]+(?: |$)", line)
                  and not re.match(r"^ramsql: (?:ready to accept connections|shutdown requested |shutdown complete)", line)]
        check(not unexpected, "server logged an unexpected error during authentication: " + "".join(unexpected))


def connect_raw(port, username="postgres"):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.settimeout(5)
    sock.sendall(startup(username))
    tag, body = receive(sock)
    check(tag == b"R" and body == U32.pack(10) + b"SCRAM-SHA-256\0\0", "server did not require SCRAM-SHA-256")
    return sock


def challenge(sock):
    # Reusing the exact same client nonce reveals server nonce reuse.
    client_nonce = b"fixed-client-nonce-for-uniqueness-test"
    bare = b"n=ignored-by-postgres,r=" + client_nonce
    first = b"n,," + bare
    sock.sendall(frame(b"p", b"SCRAM-SHA-256\0" + U32.pack(len(first)) + first))
    tag, body = receive(sock)
    check(tag == b"R" and body[:4] == U32.pack(11), "missing SCRAM server-first challenge")
    server_first = body[4:]
    fields = dict(part.split(b"=", 1) for part in server_first.split(b","))
    check(set(fields) == {b"r", b"s", b"i"})
    check(fields[b"r"].startswith(client_nonce))
    server_nonce = fields[b"r"][len(client_nonce):]
    check(len(base64.b64decode(server_nonce, validate=True)) >= 18, "insufficient server nonce size")
    return bare, server_first, fields, server_nonce


def raw_final(bare, server_first, fields, keys):
    client_key, stored_key, server_key = keys
    final_without_proof = b"c=biws,r=" + fields[b"r"]
    auth_message = bare + b"," + server_first + b"," + final_without_proof
    client_signature = hmac.digest(stored_key, auth_message, "sha256")
    proof = bytes(a ^ b for a, b in zip(client_key, client_signature))
    return final_without_proof + b",p=" + base64.b64encode(proof), b"v=" + base64.b64encode(hmac.digest(server_key, auth_message, "sha256"))


def finish(sock, final, wanted_signature):
    sock.sendall(frame(b"p", final))
    check(receive(sock) == (b"R", U32.pack(12) + wanted_signature), "SCRAM server signature mismatch")
    check(receive(sock) == (b"R", U32.pack(0)), "missing AuthenticationOk after proof verification")
    while True:
        tag, body = receive(sock)
        check(tag in (b"S", b"K", b"Z"), "unexpected post-authentication frame")
        if tag == b"Z":
            check(body == b"I")
            break


def rejected(sock):
    tag, body = receive(sock)
    check(tag == b"E" and b"C28P01\0" in body and b"SFATAL\0" in body, "authentication did not fail with FATAL 28P01")
    check(sock.recv(1) == b"", "failed authentication left the connection open")


def raw_contracts(port, password, salt):
    keys = proof_keys(password, salt, 4096)
    nonces = set()
    for _ in range(128):
        with connect_raw(port) as sock:
            bare, first, fields, nonce = challenge(sock)
            check(base64.b64decode(fields[b"s"], validate=True) == salt and int(fields[b"i"]) == 4096)
            check(nonce not in nonces, "server reused a SCRAM nonce across connections")
            nonces.add(nonce)
            final, wanted_signature = raw_final(bare, first, fields, keys)
            finish(sock, final, wanted_signature)
            sock.sendall(frame(b"X"))
    # A captured, valid proof must fail against the next connection's challenge.
    with connect_raw(port) as sock:
        _, _, _, fresh_nonce = challenge(sock)
        check(fresh_nonce not in nonces)
        sock.sendall(frame(b"p", final))
        rejected(sock)
    # SQL never reaches execution while the authentication state is incomplete.
    with connect_raw(port) as sock:
        sock.sendall(frame(b"Q", b"DROP TABLE auth_contract\0"))
        rejected(sock)
    with connect_raw(port) as sock:
        sock.sendall(frame(b"p", b"PLAIN\0" + U32.pack(0)))
        rejected(sock)


def psycopg_contracts(port, password):
    import psycopg

    options = dict(host="127.0.0.1", port=port, user="postgres", dbname="postgres", password=password.decode(), sslmode="disable", connect_timeout=5, autocommit=True)
    with psycopg.connect(**options) as connection:
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE auth_contract (id INTEGER PRIMARY KEY, label TEXT)")
            cursor.execute("INSERT INTO auth_contract VALUES (%s, %s)", (7, "verified"))
            for _ in range(8):
                cursor.execute("SELECT id, label FROM auth_contract WHERE id = %s", (7,), prepare=True)
                check(cursor.fetchone() == (7, "verified"))
    for changed in ({"password": "wrong-password"}, {"user": "unknown-user"}, {"password": ""}):
        try:
            connection = psycopg.connect(**(options | changed))
        except psycopg.OperationalError:
            check(True)
        else:
            connection.close()
            raise AssertionError("psycopg accepted invalid credentials")
    # This explicitly exposes the missing TLS gate instead of advertising it.
    try:
        connection = psycopg.connect(**(options | {"sslmode": "require"}))
    except psycopg.OperationalError:
        check(True)
    else:
        connection.close()
        raise AssertionError("TLS-required client unexpectedly connected")


def catalog_role_contracts(binary, directory, admin_verifier, admin_password):
    import psycopg

    from test_postgres_compat import running_ramsql

    wal = directory / "catalog-role.wal"
    admin = ("postgres", admin_verifier, admin_password.decode())
    password = secrets.token_urlsafe(32).encode()
    verifier = directory / "reader.verifier"
    verifier.write_bytes(make_verifier(password, secrets.token_bytes(32)) + b"\n")
    verifier.chmod(0o600)
    reader = ("test_reader", verifier, password.decode())

    with running_ramsql(binary, data_path=wal, create_data=True, auth=admin) as options:
        with psycopg.connect(**options) as db:
            db.execute("CREATE ROLE test_reader LOGIN")
            db.execute("CREATE ROLE test_writer LOGIN")
            db.execute("ALTER ROLE test_reader SET quote_all_identifiers = on")
            db.execute("ALTER ROLE test_reader SET check_function_bodies = off")
            db.execute("CREATE TABLE role_data(id INT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO role_data VALUES (1,'hidden'),(2,'visible')")
            db.execute("GRANT SELECT ON role_data TO test_reader")
            db.execute("GRANT INSERT ON role_data TO test_writer")
            db.execute("ALTER TABLE role_data ENABLE ROW LEVEL SECURITY")
            db.execute("CREATE POLICY visible_rows ON role_data USING (id > 1)")

    extra = ("--auth-catalog-role", "--workers", str(test_workers))
    with running_ramsql(binary, data_path=wal, auth=reader, extra_arguments=extra) as options:
        with psycopg.connect(**options) as db:
            check(db.execute("SELECT current_user,session_user").fetchone() == ("test_reader", "test_reader"))
            check(db.execute("SELECT quote_ident('plain'), current_setting('check_function_bodies')").fetchone() ==
                  ('"plain"', "off"), "catalog role defaults were not installed after SCRAM")
            db.execute("SET quote_all_identifiers TO off")
            db.execute("RESET quote_all_identifiers")
            check(db.execute("SELECT quote_ident('plain')").fetchone() == ('"plain"',))
            check(db.execute("SELECT id,value FROM role_data ORDER BY id", prepare=True).fetchall() == [(2, "visible")])
            with db.cursor().copy("COPY role_data TO STDOUT") as copy:
                check(b"".join(copy) == b"2\tvisible\n", "COPY TO bypassed row security")
            try:
                with db.cursor().copy("COPY role_data FROM STDIN") as copy:
                    copy.write_row((3, "denied"))
            except psycopg.errors.InsufficientPrivilege:
                check(True)
            else:
                raise AssertionError("COPY FROM bypassed the INSERT grant")
            for query in ("SET ROLE ramsql", "INSERT INTO role_data VALUES(3,'denied')"):
                try:
                    db.execute(query)
                except psycopg.errors.InsufficientPrivilege:
                    check(True)
                else:
                    raise AssertionError(f"restricted session unexpectedly accepted {query}")
            check(db.execute("SELECT count(*) FROM role_data").fetchone() == (1,))
        with psycopg.connect(**(options | {"options": "-c quote_all_identifiers=off"})) as db:
            check(db.execute("SELECT quote_ident('plain')").fetchone() == ("plain",),
                  "the role default overrode the client startup option")

    writer_password = secrets.token_urlsafe(32).encode()
    writer_verifier = directory / "writer.verifier"
    writer_verifier.write_bytes(make_verifier(writer_password, secrets.token_bytes(32)) + b"\n")
    writer_verifier.chmod(0o600)
    credentials = directory / "roles.credentials"
    provision = [sys.executable, str(ROOT / "tools/create_verifier.py"), "--output", str(credentials),
                 "--credential", "test_reader", str(verifier), "--credential", "test_writer", str(writer_verifier)]
    created = subprocess.run(provision, capture_output=True, timeout=10)
    check(created.returncode == 0, "could not provision catalog credentials")
    check(subprocess.run(provision, capture_output=True, timeout=10).returncode != 0, "credential provisioning overwrote an existing file")
    bad_input = directory / "bad-list-input.verifier"
    bad_output = directory / "bad-list-output.credentials"
    bad_provision = [sys.executable, str(ROOT / "tools/create_verifier.py"), "--output", str(bad_output),
                     "--credential", "test_reader", str(verifier), "--credential", "test_writer", str(bad_input)]
    for invalid in (b"SCRAM-SHA-256$broken\n", make_verifier(writer_password, secrets.token_bytes(16)) + b"\n"):
        bad_input.write_bytes(invalid)
        failed = subprocess.run(bad_provision, capture_output=True, timeout=10)
        check(failed.returncode != 0 and not bad_output.exists(), "helper emitted an invalid credential list")
    auth_list = (credentials, "test_reader", password.decode())
    workers = ("--workers", str(test_workers))

    malformed = directory / "bad.credentials"
    malformed.write_bytes(b"RAMSQL-SCRAM-V1\tbad\n")
    for credential_path, flags, diagnostic in (
        (malformed, (), b"InvalidVerifier"),
        (credentials, ("--auth-user", "test_reader"), b"InvalidServerOptions"),
        (credentials, ("--auth-verifier-file", str(verifier)), b"InvalidServerOptions"),
        (credentials, ("--insecure-local",), b"InvalidServerOptions"),
        (credentials, ("--create-data",), b"InvalidServerOptions"),
    ):
        command = [str(binary), "--data", str(wal), "--port", "0", "--auth-credentials-file", str(credential_path), *flags]
        rejected_startup = subprocess.run(command, capture_output=True, timeout=10)
        check(rejected_startup.returncode != 0 and not rejected_startup.stdout and diagnostic in rejected_startup.stderr,
              "invalid catalog credentials opened a listener")

    def failed_challenge(port, role):
        with connect_raw(port, role) as sock:
            bare, first, fields, nonce = challenge(sock)
            salt = base64.b64decode(fields[b"s"], validate=True)
            rounds = int(fields[b"i"])
            final, _ = raw_final(bare, first, fields, proof_keys(b"wrong-password", salt, rounds))
            sock.sendall(frame(b"p", final))
            rejected(sock)
            return salt, rounds, nonce

    with running_ramsql(binary, data_path=wal, auth_list=auth_list, extra_arguments=workers) as options:
        writer_options = options | {"user": "test_writer", "password": writer_password.decode()}
        with psycopg.connect(**options) as read_db, psycopg.connect(**writer_options) as write_db:
            check(write_db.execute("SELECT session_user").fetchone() == ("test_writer",))
            check(read_db.execute("SELECT current_user").fetchone() == ("test_reader",))
            check(read_db.execute("SHOW quote_all_identifiers").fetchone() == ("on",))
            check(write_db.execute("SHOW quote_all_identifiers").fetchone() == ("off",))
            write_db.execute("INSERT INTO role_data VALUES (3,'writer')")
            check(read_db.execute("SELECT id FROM role_data ORDER BY id", prepare=True).fetchall() == [(2,), (3,)])
            try:
                write_db.execute("SELECT id FROM role_data")
            except psycopg.errors.InsufficientPrivilege:
                check(True)
            else:
                raise AssertionError("writer inherited the reader's privileges")
        bad_salt, bad_rounds, _ = failed_challenge(options["port"], "test_reader")
        mock_salt, mock_rounds, mock_nonce = failed_challenge(options["port"], "unknown_role")
        other_salt, other_rounds, _ = failed_challenge(options["port"], "another_unknown_role")
        check(len(bad_salt) == len(mock_salt) == len(other_salt) == 32)
        check(bad_rounds == mock_rounds == other_rounds == 4096 and mock_salt != other_salt)

    with running_ramsql(binary, data_path=wal, auth_list=auth_list, extra_arguments=workers) as options:
        salt_after_restart, rounds_after_restart, nonce_after_restart = failed_challenge(options["port"], "unknown_role")
        check((salt_after_restart, rounds_after_restart) == (mock_salt, mock_rounds))
        check(nonce_after_restart != mock_nonce)

    with running_ramsql(binary, data_path=wal, auth=admin) as options:
        with psycopg.connect(**options) as db:
            check(db.execute("SELECT id FROM role_data ORDER BY id").fetchall() == [(1,), (2,), (3,)])
            db.execute("ALTER ROLE test_reader NOLOGIN")

    try:
        with running_ramsql(binary, data_path=wal, auth=reader, extra_arguments=extra):
            raise AssertionError("NOLOGIN role opened a listener")
    except RuntimeError as error:
        check("AuthenticationFailed" in str(error), "unexpected NOLOGIN startup failure")
    try:
        with running_ramsql(binary, data_path=wal, auth_list=auth_list, extra_arguments=workers):
            raise AssertionError("credential list with NOLOGIN role opened a listener")
    except RuntimeError as error:
        check("AuthenticationFailed" in str(error), "unexpected credential-list NOLOGIN failure")


def startup_contracts(binary, directory):
    def fails(arguments, wanted):
        result = subprocess.run([str(binary), "--memory", "--port", "0", *arguments], capture_output=True, timeout=10)
        check(result.returncode != 0 and not result.stdout and wanted in result.stderr, "unsafe server startup was accepted")

    fails([], b"AuthenticationRequired")
    fails(["--auth-catalog-role"], b"InvalidServerOptions")
    fails(["--auth-user", "postgres"], b"AuthenticationRequired")
    invalid = directory / "invalid.verifier"
    for content in (b"", b"not-a-postgresql-verifier", b"SCRAM-SHA-256$4096:bad$bad:bad", b"x" * 513):
        invalid.write_bytes(content)
        fails(["--auth-verifier-file", str(invalid)], b"InvalidVerifier")
    invalid.write_bytes(make_verifier(b"test-only-password", b"test-salt-16byte!", 4095))
    fails(["--auth-verifier-file", str(invalid)], b"InvalidVerifier")
    fails(["--insecure-local", "--auth-verifier-file", str(invalid)], b"InvalidServerOptions")


def main():
    global test_workers
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--workers",type=int,default=1)
    args = parser.parse_args()
    test_workers=args.workers
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory(prefix="ramsql-auth-") as temporary:
        directory = Path(temporary)
        password = secrets.token_urlsafe(32).encode()
        salt = secrets.token_bytes(32)
        verifier = directory / "postgres.verifier"
        verifier.write_bytes(make_verifier(password, salt) + b"\n")
        verifier.chmod(0o600)
        startup_contracts(binary, directory)
        with running_server(binary, verifier) as port:
            psycopg_contracts(port, password)
            raw_contracts(port, password, salt)
        catalog_role_contracts(binary, directory, verifier, password)
    print(json.dumps({"suite": "auth-live", "pass": True, "assertions": assertions, "unique_authenticated_nonces": 128, "clients": ["psycopg", "independent Python SCRAM"], "tls_supported": False}))


if __name__ == "__main__":
    main()
