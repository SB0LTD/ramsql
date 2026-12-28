"""Stock PostgreSQL clients, TLS enforcement, SCRAM and WAL reopen."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes as C
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import struct
import subprocess
import sys
from threading import Event
import time

import psycopg
from test_auth import challenge, finish, frame, make_verifier, proof_keys, raw_final, receive
from test_persistence import DurableServer

SSL_REQUEST = bytes.fromhex("0000000804d2162f")
GSS_REQUEST = bytes.fromhex("0000000804d21630")
STARTUP_BODY = struct.pack("!I", 196608) + b"user\0ramsql\0database\0ramsql\0\0"
STARTUP = struct.pack("!I", 4 + len(STARTUP_BODY)) + STARTUP_BODY


def identity(w):
    def openssl(*args):
        return subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=20).stdout
    ca, ca_key, leaf, leaf_key, csr = (w / name for name in ("ca.pem", "ca.key", "leaf.pem", "leaf.key", "leaf.csr"))
    cert, key, ext = (w / name for name in ("leaf.der", "leaf.scalar", "extensions"))
    curve = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes")
    openssl("req", "-x509", *curve, "-days", "1", "-subj", "/CN=RAMSQL TLS CA", "-keyout", ca_key,
            "-out", ca, "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-new", *curve, "-subj", "/CN=localhost", "-keyout", leaf_key, "-out", csr)
    ext.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                   "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n")
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-set_serial", "1",
            "-days", "1", "-extfile", ext, "-out", leaf)
    openssl("x509", "-in", leaf, "-outform", "DER", "-out", cert)
    encoded = openssl("ec", "-in", leaf_key, "-noout", "-text")
    raw = bytes.fromhex(re.search(rb"priv:\s*([0-9a-f:\s]+?)\s*pub:", encoded, re.I)[1].decode().replace(":", " "))
    assert len(raw) == 32
    key.write_bytes(raw)
    key.chmod(0o600)
    return ca, cert, key


class TlsServer(DurableServer):
    def __init__(self, *args, listen_port=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.listen_port = listen_port

    def command(self):
        args = super().command()
        args.remove("--insecure-local")
        if self.listen_port is not None:
            args[args.index("--port") + 1] = str(self.listen_port)
        return args


def expect_close(port, request):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        try:
            response = client.recv(1)
        except (ConnectionResetError, ConnectionAbortedError):
            response = b""
        assert response == b"", response


def fragmented_ssl_request(port, ca, gss_first=False):
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        if gss_first:
            raw.sendall(GSS_REQUEST)
            assert raw.recv(1) == b"N"
        raw.sendall(SSL_REQUEST[:3])
        raw.settimeout(0.1)
        try:
            early = raw.recv(1)
        except TimeoutError:
            pass
        else:
            raise AssertionError(f"premature SSL response: {early!r}")
        finally:
            raw.settimeout(5)
        raw.sendall(SSL_REQUEST[3:])
        assert raw.recv(1) == b"S"
        with context.wrap_socket(raw, server_hostname="localhost") as encrypted:
            encrypted.sendall(STARTUP)
            tag, payload = receive(encrypted)
            assert tag == b"R" and struct.unpack("!I", payload[:4]) == (10,)
            assert payload[4:] == b"SCRAM-SHA-256-PLUS\0SCRAM-SHA-256\0\0", payload


def tls_context(ca, alpn=None):
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    if alpn is not None:
        context.set_alpn_protocols(alpn)
    return context


def expect_no_plaintext(port, request):
    """The server may answer a TLS alert record, never a PostgreSQL byte."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        response = b""
        try:
            while chunk := client.recv(64):
                response += chunk
        except (ConnectionResetError, ConnectionAbortedError):
            pass
        assert response == b"" or response[:1] == b"\x15", response


def tls_refused(port, ca, alpn, ssl_request):
    """A handshake the server must refuse (ALPN policy): no startup is read."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        if ssl_request:
            raw.sendall(SSL_REQUEST)
            assert raw.recv(1) == b"S"
        try:
            with tls_context(ca, alpn).wrap_socket(raw, server_hostname="localhost") as encrypted:
                encrypted.sendall(STARTUP)
                observed = encrypted.recv(1)
        except (ssl.SSLError, ConnectionResetError, ConnectionAbortedError):
            return
        raise AssertionError(f"TLS completed without the required ALPN policy: {observed!r}")


def direct_startup(port, ca):
    """PostgreSQL 17+ direct TLS: ClientHello first, ALPN "postgresql"."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        with tls_context(ca, ["postgresql"]).wrap_socket(raw, server_hostname="localhost") as encrypted:
            assert encrypted.version() == "TLSv1.3"
            assert encrypted.selected_alpn_protocol() == "postgresql"
            encrypted.sendall(STARTUP)
            tag, payload = receive(encrypted)
            assert tag == b"R" and struct.unpack("!I", payload[:4]) == (10,)
            assert payload[4:] == b"SCRAM-SHA-256-PLUS\0SCRAM-SHA-256\0\0", payload


def libssl():
    """The OpenSSL library a ctypes client can drive (KeyUpdate), or None."""
    if sys.platform == "win32":
        candidates = sorted(Path(sys.base_prefix, "DLLs").glob("libssl-3*.dll"))
    elif sys.platform == "darwin":
        candidates = [Path(prefix, "opt/openssl@3/lib/libssl.3.dylib") for prefix in ("/opt/homebrew", "/usr/local")]
    else:
        found = ctypes.util.find_library("ssl")
        candidates = [Path(found)] if found else []
    for candidate in candidates:
        try:
            return C.CDLL(str(candidate))
        except OSError:
            continue
    return None


def socket_timeout(raw, seconds):
    if sys.platform == "win32":
        value = struct.pack("<I", seconds * 1000)
    else:
        value = struct.pack("@ll", seconds, 0)
    for option in (socket.SO_RCVTIMEO, socket.SO_SNDTIMEO):
        raw.setsockopt(socket.SOL_SOCKET, option, value)


def key_update_query(port, ca, password, salt):
    """Exercise a real OpenSSL client KeyUpdate on an authenticated worker socket."""
    lib = libssl()
    if lib is None:
        return False
    ptr, int32, string = C.c_void_p, C.c_int, C.c_char_p
    signatures = {
        "TLS_client_method": (ptr,),
        "SSL_CTX_new": (ptr, ptr),
        "SSL_CTX_free": (None, ptr),
        "SSL_CTX_load_verify_locations": (int32, ptr, string, string),
        "SSL_CTX_set_verify": (None, ptr, int32, ptr),
        "SSL_new": (ptr, ptr),
        "SSL_free": (None, ptr),
        "SSL_set_fd": (int32, ptr, int32),
        "SSL_set1_host": (int32, ptr, string),
        "SSL_connect": (int32, ptr),
        "SSL_get_verify_result": (C.c_long, ptr),
        "SSL_read": (int32, ptr, ptr, int32),
        "SSL_write": (int32, ptr, string, int32),
        "SSL_key_update": (int32, ptr, int32),
        "SSL_do_handshake": (int32, ptr),
    }
    for name, (result, *parameters) in signatures.items():
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = parameters

    class Encrypted:
        def sendall(self, data):
            assert lib.SSL_write(client, data, len(data)) == len(data)
        def recv(self, size):
            buffer = C.create_string_buffer(size)
            received = lib.SSL_read(client, buffer, size)
            assert received > 0, (size, received)
            return buffer.raw[:received]

    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(SSL_REQUEST)
        assert raw.recv(1) == b"S"
        raw.setblocking(True)
        socket_timeout(raw, 5)
        context = lib.SSL_CTX_new(lib.TLS_client_method())
        assert context
        try:
            assert lib.SSL_CTX_load_verify_locations(context, os.fsencode(ca), None) == 1
            lib.SSL_CTX_set_verify(context, 1, None)
            client = lib.SSL_new(context)
            assert client
            try:
                assert lib.SSL_set_fd(client, raw.fileno()) == 1
                assert lib.SSL_set1_host(client, b"localhost") == 1
                assert lib.SSL_connect(client) == 1 and lib.SSL_get_verify_result(client) == 0
                encrypted = Encrypted()
                encrypted.sendall(STARTUP)
                tag, mechanisms = receive(encrypted)
                assert tag == b"R" and b"SCRAM-SHA-256-PLUS" in mechanisms
                bare, server_first, fields, _ = challenge(encrypted)
                keys = proof_keys(password.encode(), salt, 4096)
                final, wanted_signature = raw_final(bare, server_first, fields, keys)
                finish(encrypted, final, wanted_signature)
                assert lib.SSL_key_update(client, 1) == 1
                assert lib.SSL_do_handshake(client) == 1
                encrypted.sendall(frame(b"Q", b"SELECT 27\0"))
                assert receive(encrypted)[0] == b"T"
                assert receive(encrypted) == (b"D", struct.pack("!HI", 1, 2) + b"27")
                assert receive(encrypted) == (b"C", b"SELECT 1\0")
                assert receive(encrypted) == (b"Z", b"I")
                encrypted.sendall(frame(b"X"))
            finally:
                lib.SSL_free(client)
        finally:
            lib.SSL_CTX_free(context)
    return True


def locality_handoffs(server, connect, workers):
    """Linux: one TLS session follows its receive CPU across reactors."""
    original = os.sched_getaffinity(0)
    cpus = sorted(original)[:workers]
    with connect() as client:
        client.execute("CREATE TABLE IF NOT EXISTS locality_tls(id INT PRIMARY KEY, v INT)")
        client.execute("INSERT INTO locality_tls VALUES (1, 37) ON CONFLICT DO NOTHING")
        backend = client.info.backend_pid
        deadline = time.monotonic() + 5
        while True:
            try:
                for cpu in reversed(cpus):
                    os.sched_setaffinity(0, {cpu})
                    until = time.monotonic() + 0.2
                    while time.monotonic() < until:
                        assert client.execute("SELECT v FROM locality_tls WHERE id = %s", (1,), prepare=True).fetchone() == (37,)
            finally:
                os.sched_setaffinity(0, original)
            assert client.info.backend_pid == backend
            reports = [json.loads(line)["reactor_stats"] for line in list(server.errors) if line.startswith('{"reactor_stats"')]
            handoffs = sum(report["locality_handoffs"] for report in reports)
            if handoffs >= 1:
                return handoffs
            if time.monotonic() >= deadline:
                raise AssertionError(f"no TLS locality handoff: {reports}")
            time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "scratch", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=[2, 4], required=True)
    parser.add_argument("--port", type=int, help="fixed listener port for transport qualification")
    parser.add_argument("--require-direct", action="store_true",
                        help="fail unless libpq 17+ direct TLS (sslnegotiation=direct) is exercised")
    parser.add_argument("--require-key-update", action="store_true",
                        help="fail unless an OpenSSL client KeyUpdate is exercised")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    binary = args.binary.resolve(strict=True)
    work = args.scratch.resolve()
    work.mkdir(mode=0o700)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    ca, cert, key = identity(work)
    password = secrets.token_urlsafe(24)
    verifier = work / "ramsql.verifier"
    salt = secrets.token_bytes(32)
    verifier.write_bytes(make_verifier(password.encode(), salt) + b"\n")
    verifier.chmod(0o600)
    options = dict(cwd=work, listen_port=args.port,
                   storage_options=("--workers", str(args.workers), "--max-clients", "4", "--auth-user", "ramsql",
                   "--auth-verifier-file", str(verifier), "--tls-cert-der", str(cert), "--tls-key-raw", str(key)))
    wal = work / "database.wal"
    evidence = dict(source=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                    binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                    psql=subprocess.check_output(["psql", "--version"], text=True).strip(), platform=sys.platform,
                    libpq=psycopg.pq.version(), workers=args.workers, checks=[],
                    observed_slot_retirement_retries=0)
    def record(check):
        evidence["checks"].append(check)
        args.report.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")

    def settings(port, **overrides):
        return dict(host="localhost", hostaddr="127.0.0.1", port=port, user="ramsql", dbname="ramsql",
                    sslmode="verify-full", sslrootcert=str(ca), gssencmode="disable",
                    channel_binding="require", connect_timeout=5) | overrides

    def connect_after_retirement(server, *, autocommit=False):
        # PQfinish() closes the client side before the worker has necessarily
        # retired its slot. Under temporary saturation the server deliberately
        # closes a new TLS request without an error frame. Observe that exact
        # transition with a short deadline, retaining diagnostics for failures.
        deadline = time.monotonic() + 0.5
        while True:
            try:
                return psycopg.connect(password=password, autocommit=autocommit, **settings(server.port))
            except psycopg.OperationalError as exc:
                if (server.process.poll() is not None or time.monotonic() >= deadline or
                    "server closed the connection unexpectedly" not in str(exc)):
                    raise AssertionError(f"TLS slot did not become available; server errors: {list(server.errors)}") from exc
                evidence["observed_slot_retirement_retries"] += 1
                time.sleep(0.01)

    # The server closes a TLS request without an error frame while a slot it
    # just served is still retiring (connect_after_retirement); stock psql
    # reports that close in the platform's words.
    retiring = ("server closed the connection unexpectedly", "could not receive data from server",
                "Connection reset by peer", "Software caused connection abort")

    def psql(port, source, **overrides):
        command = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-w", "-qAt", "--dbname",
                   psycopg.conninfo.make_conninfo(**settings(port, **overrides))]
        deadline = time.monotonic() + 0.5
        while True:
            result = subprocess.run(command, input=source, text=True, capture_output=True, timeout=20,
                                    env=dict(os.environ, PGPASSWORD=password))
            if (result.returncode == 0 or result.stdout or time.monotonic() >= deadline or
                    not any(text in result.stderr for text in retiring)):
                break
            evidence["observed_slot_retirement_retries"] += 1
            time.sleep(0.01)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def rejected(port, passphrase, message, **overrides):
        try:
            with psycopg.connect(password=passphrase, **settings(port, **overrides)):
                pass
        except psycopg.OperationalError as exc:
            assert message in str(exc).lower(), str(exc)
        else:
            raise AssertionError("unexpected authentication")

    with TlsServer(binary, wal, create=True, **options) as server:
        port = server.port
        expect_close(port, STARTUP)
        expect_close(port, bytes.fromhex("0000001004d2162e0000000100000000"))
        # A truncated direct ClientHello gets at most a TLS alert.
        expect_no_plaintext(port, bytes.fromhex("1603010003010000"))
        fragmented_ssl_request(port, ca)
        fragmented_ssl_request(port, ca, gss_first=True)
        for forbidden in (STARTUP, GSS_REQUEST):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                raw.sendall(GSS_REQUEST)
                assert raw.recv(1) == b"N"
                raw.sendall(forbidden)
                try:
                    observed = raw.recv(1)
                except (ConnectionResetError, ConnectionAbortedError):
                    observed = b""
                assert observed == b"", observed
        record("ssl_request_required_and_fragmented")
        record("gss_refusal_requires_ssl_and_cannot_repeat")
        direct_startup(port, ca)
        tls_refused(port, ca, None, ssl_request=False)
        tls_refused(port, ca, ["http/1.1"], ssl_request=False)
        tls_refused(port, ca, ["http/1.1"], ssl_request=True)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            raw.sendall(GSS_REQUEST)
            assert raw.recv(1) == b"N"
            # Direct TLS is no longer allowed here. The client meant TLS, so
            # not even the login deadline's error reaches it in plaintext.
            raw.sendall(bytes.fromhex("16030100"))
            try:
                observed = raw.recv(1)
            except (ConnectionResetError, ConnectionAbortedError):
                observed = b""
            assert observed == b"", observed
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            raw.sendall(GSS_REQUEST)
            assert raw.recv(1) == b"N"
            # Half an SSLRequest is still the plaintext protocol: at the
            # deadline the client is told, then the connection closes.
            raw.sendall(SSL_REQUEST[:4])
            assert receive(raw) == (b"E", b"SFATAL\0VFATAL\0C57014\0Mcanceling authentication due to timeout\0\0")
            assert raw.recv(1) == b""
        record("direct_tls_requires_alpn_postgresql_and_ssl_request_refuses_other_alpn")
        libpq_major = psycopg.pq.version() // 10000
        psql_major = int(re.search(r"\(PostgreSQL\)\s+(\d+)", evidence["psql"])[1])
        if libpq_major >= 17:
            with psycopg.connect(password=password, sslnegotiation="direct", **settings(port)) as direct:
                assert direct.execute("SELECT 'direct'").fetchone() == ("direct",)
                assert direct.pgconn.ssl_in_use
            if psql_major >= 17:
                assert psql(port, "SELECT 11;\n", sslnegotiation="direct") == "11\n"
            record("libpq_direct_tls_scram_plus")
        elif args.require_direct:
            raise AssertionError(f"libpq {psycopg.pq.version()} cannot negotiate direct TLS")
        rejected(port, password, "certificate", host="wrong.example")
        rejected(port, "wrong", "auth")
        assert psql(port, "SELECT 9;\n", channel_binding="disable") == "9\n"
        record("verify_full_hostname_scram_plus_required_and_scram_compatible")

        result = psql(port, "\\conninfo\nCREATE TABLE secure_data(id int PRIMARY KEY, v text);\n"
                           "COPY secure_data FROM STDIN;\n1\tfirst\n2\tsecond\n\\.\n"
                           "COPY (SELECT id,v FROM secure_data ORDER BY id) TO STDOUT;\n")
        assert "TLSv1.3" in result and result.endswith("1\tfirst\n2\tsecond\n"), result
        record("stock_psql_tls13_copy_both_directions")
        if key_update_query(port, ca, password, salt):
            record("worker_tls_key_update_with_authenticated_sql")
        elif args.require_key_update:
            raise AssertionError("no OpenSSL library for the KeyUpdate client")

        with psycopg.connect(password=password, autocommit=True, **settings(port)) as session:
            for identifier, row in ((2, "second"), (1, "first")):
                assert session.execute("SELECT v FROM secure_data WHERE id = %s", (identifier,),
                                       prepare=True).fetchone() == (row,)
            with psycopg.connect(password=password, autocommit=True, **settings(port)) as blocker:
                blocker.execute("BEGIN")
                blocker.execute("UPDATE secure_data SET v = 'held' WHERE id = 1")
                with ThreadPoolExecutor(max_workers=1) as executor:
                    parked = executor.submit(session.execute, "UPDATE secure_data SET v = 'canceled' WHERE id = 1")
                    try:
                        time.sleep(0.5)
                        assert not parked.done(), "the competing UPDATE did not wait"
                        session.cancel_safe(timeout=6)
                        try:
                            parked.result(timeout=8)
                        except psycopg.errors.QueryCanceled:
                            pass
                        else:
                            raise AssertionError("encrypted libpq cancellation did not cancel the blocked UPDATE")
                    finally:
                        blocker.execute("ROLLBACK")
            assert session.execute("SELECT 7").fetchone() == (7,)
        record("extended_prepared_sql_and_encrypted_libpq_cancel")

        # Same bounded-memory CPU query used by the ordinary listener's
        # interrupt contract. In the two-worker case the only free slot maps
        # to the executing worker, so a handshake handed to that worker
        # would be unable to cancel its running query.
        # (tools/test_server.py SLOW_CONTROL_QUERY: a nested-loop join whose
        # predicate reads every joined row and never holds; correlated
        # subqueries are no longer slow.)
        slow = ("SELECT a.id FROM running_work a, running_work b, running_work c "
                "WHERE a.value + b.value + c.value < 0")
        with ExitStack() as stack:
            sessions = [stack.enter_context(connect_after_retirement(server, autocommit=True)) for _ in range(3)]
            idle_pid, = set(range(1, 5)) - {client.info.backend_pid for client in sessions}
            same_worker = [client for client in sessions
                           if (client.info.backend_pid - idle_pid) % args.workers == 0]
            if args.workers == 2:
                assert same_worker
            victim = same_worker[0] if same_worker else sessions[0]
            victim.execute("CREATE TABLE running_work (id INT PRIMARY KEY, value INT)")
            for start in range(0, 256, 64):
                values = ",".join(f"({index},{index})" for index in range(start, start + 64))
                victim.execute("INSERT INTO running_work VALUES " + values)

            submitted = Event()
            def execute_slow():
                submitted.set()
                return victim.execute(slow).fetchall()
            with ThreadPoolExecutor(max_workers=1) as executor:
                running = executor.submit(execute_slow)
                assert submitted.wait(1)
                time.sleep(0.035)
                assert not running.done(), "the CPU cancellation query finished before the control handshake"
                victim.cancel_safe(timeout=3)
                try:
                    running.result(timeout=5)
                except psycopg.errors.QueryCanceled:
                    pass
                else:
                    raise AssertionError("encrypted libpq cancellation did not interrupt CPU work")
            assert victim.execute("SELECT COUNT(*) FROM running_work").fetchone() == (256,)
        record("acceptor_encrypted_cancel_with_cpu_owner_busy")

        with socket.create_connection(("127.0.0.1", port), timeout=3) as incomplete:
            incomplete.sendall(SSL_REQUEST)
            assert incomplete.recv(1) == b"S"
            assert incomplete.recv(1) == b""
        record("unfinished_tls_admission_retires")

        with ExitStack() as stack:
            sessions = [stack.enter_context(connect_after_retirement(server)) for _ in range(4)]
            pids = [session.info.backend_pid for session in sessions]
            assert len(set(pids)) == 4 and len({(pid - 1) % args.workers for pid in pids}) == args.workers, pids
            def query(session):
                return session.execute("SELECT id,v FROM secure_data ORDER BY id", prepare=True).fetchall()
            with ThreadPoolExecutor(max_workers=4) as executor:
                queries = [executor.submit(query, session) for session in sessions]
                assert all(task.result(timeout=5) == [(1, "first"), (2, "second")] for task in queries)
            record("simultaneous_prepared_round_trips_on_every_worker")
            expect_close(port, SSL_REQUEST)
        record("overload_closes_without_plaintext_response")

        with ExitStack() as stack:
            for _ in range(3):
                stack.enter_context(connect_after_retirement(server))
            context = ssl.create_default_context(cafile=str(ca))
            context.minimum_version = ssl.TLSVersion.TLSv1_3
            keys = proof_keys(password.encode(), salt, 4096)
            # Occupy the last slot repeatedly. Wait for actual EOF before
            # replacing it and let any admission failure reach the client.
            for _ in range(16):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    raw.sendall(SSL_REQUEST)
                    assert raw.recv(1) == b"S"
                    with context.wrap_socket(raw, server_hostname="localhost") as encrypted:
                        encrypted.sendall(STARTUP)
                        assert receive(encrypted)[0] == b"R"
                        bare, server_first, fields, _ = challenge(encrypted)
                        final, signature = raw_final(bare, server_first, fields, keys)
                        finish(encrypted, final, signature)
                        encrypted.sendall(frame(b"X"))
                        # The TLS close alert already completed. TCP can reset
                        # (Windows: abort) if the server closes before our
                        # alert is read, during unwrap or the drain.
                        try:
                            with encrypted.unwrap() as drained:
                                assert drained.recv(1) == b""
                        except (ConnectionResetError, ConnectionAbortedError):
                            pass
            with psycopg.connect(password=password, **settings(port)) as replacement:
                assert replacement.execute("SELECT 1").fetchone() == (1,)
        record("replace_retired_tls_slot_without_retry")

    evidence["wal_bytes"] = wal.stat().st_size
    assert evidence["wal_bytes"] > 0
    with TlsServer(binary, wal, **options) as reopened:
        assert psql(reopened.port, "SELECT id,v FROM secure_data ORDER BY id;\n") == "1|first\n2|second\n"
    record("durable_process_reopen")

    # Automatic worker selection, the shared read cache and (Linux) reactor
    # CPU locality are available with TLS like on the plaintext listener.
    configured = options["storage_options"]
    without_workers = tuple(item for index, item in enumerate(configured)
                            if item != "--workers" and (index == 0 or configured[index - 1] != "--workers"))
    automatic = json.loads(subprocess.check_output([str(binary), "--capabilities", *without_workers], cwd=work))
    assert automatic["tls"] is True
    if (os.cpu_count() or 1) >= 2:
        assert automatic["sql_execution_workers"] > 1, automatic
    evidence["automatic_workers"] = automatic["sql_execution_workers"]
    cached = dict(options, storage_options=(*configured, "--read-cache-bytes", "8MiB"))
    with TlsServer(binary, wal, **cached) as cache_server:
        with psycopg.connect(password=password, autocommit=True, **settings(cache_server.port)) as cache_client:
            for _ in range(3):
                assert cache_client.execute("SELECT id, v FROM secure_data ORDER BY id").fetchall() == [(1, "first"), (2, "second")]
    record("shared_read_cache_with_tls")
    if sys.platform == "linux" and len(os.sched_getaffinity(0)) >= args.workers:
        original = os.sched_getaffinity(0)
        os.sched_setaffinity(0, sorted(original)[:args.workers])
        try:
            located = dict(options, storage_options=(*configured, "--reactor-cpu-locality", "--reactor-stats"))
            local_server = TlsServer(binary, wal, **located).__enter__()
        finally:
            os.sched_setaffinity(0, original)
        try:
            evidence["locality_handoffs"] = locality_handoffs(
                local_server, lambda: psycopg.connect(password=password, autocommit=True, **settings(local_server.port)), args.workers)
        finally:
            local_server.__exit__(None, None, None)
        record("reactor_cpu_locality_with_tls")
    with DurableServer(binary, work / "plain.wal", create=True, cwd=work,
                       storage_options=("--workers", "1")) as plain:
        assert psql(plain.port, "SELECT 17;\n", sslmode="disable", channel_binding="disable") == "17\n"
    record("existing_plaintext_listener_when_unconfigured")
    evidence["passed"] = True
    args.report.write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence))


if __name__ == "__main__":
    main()
