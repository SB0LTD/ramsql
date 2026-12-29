"""Network deployment contracts: --listen-addresses and the login deadline.

RAMSQL listens on 127.0.0.1 by default. --listen-addresses takes a
PostgreSQL-style list (literal IPv4/IPv6 addresses, localhost, * for every
IPv4 and IPv6 address; a lone :: is dual-stack) for the PostgreSQL, MySQL and
TDS listeners. This suite starts the server on a non-loopback address of this
host and on IPv6 (::1, ::) where the host has IPv6, and logs in with psycopg,
PyMySQL and python-tds there. It checks the startup refusals (no
--insecure-local and no unauthenticated server beyond loopback, invalid
lists), the warning for non-loopback listeners without TLS, the reported
listener and peer addresses, that a second server cannot bind a live
listener's port (Windows: SO_EXCLUSIVEADDRUSE, also against a SO_REUSEADDR
intruder), and the authentication deadline for connections that stall
before their login completes: each protocol's own error, before and after TLS,
and then the end of the connection.
"""

import argparse
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_auth import make_verifier, startup as pg_startup, receive as pg_receive  # noqa: E402

assertions = 0
covered = set()


def check(ok, message="listen contract failed"):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(message)


def host_ipv4():
    """A non-loopback IPv4 address of this host (the primary route's source)."""
    candidates = []
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1; UDP connect sends nothing
        candidates.append(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    try:
        candidates += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    for address in candidates:
        if address.startswith("127.") or address == "0.0.0.0":
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind((address, 0))
            return address
        except OSError:
            continue
    return None


def ipv6_available():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


class Server:
    """A running RAMSQL; `listeners` maps each startup line to (protocol, host, port)."""

    def __init__(self, binary, arguments, expected):
        self.process = subprocess.Popen([str(binary), "--serve", *([] if "--workers" in arguments else ["--workers", "1"]), *arguments],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.errors = []
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in self.process.stdout], daemon=True).start()
        threading.Thread(target=lambda: [self.errors.append(line) for line in self.process.stderr], daemon=True).start()
        self.listeners = []
        deadline = time.monotonic() + 30
        while len(self.listeners) < expected:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                self.close()
                raise RuntimeError("RAMSQL did not start: " + "".join(self.errors))
            match = re.fullmatch(r"RAMSQL (\w+) (?:\[([0-9a-f:.%]+)\]|([0-9.]+)):(\d+)\s*", line)
            check(match is not None, f"unexpected startup line {line!r}")
            self.listeners.append((match[1], match[2] or match[3], int(match[4])))
        time.sleep(0.2)  # let any startup warning reach stderr

    def port(self, protocol="postgres"):
        ports = {port for kind, _, port in self.listeners if kind == protocol}
        check(len(ports) == 1, "one protocol's addresses should share one port")
        return ports.pop()

    def hosts(self, protocol="postgres"):
        return [host for kind, host, _ in self.listeners if kind == protocol]

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        alive = self.process.poll() is None
        self.close()
        if exc[0] is None:
            check(alive, "server crashed during the suite")


def refused_startup(binary, arguments, wanted, code=None):
    result = subprocess.run([str(binary), "--serve", "--memory", "--port", "0", "--workers", "1", *arguments],
                            capture_output=True, timeout=30)
    check(result.returncode != 0 and not result.stdout and wanted.encode() in result.stderr,
          f"{arguments} should fail with {wanted}: {result.returncode} {result.stdout!r} {result.stderr!r}")
    if code is not None:
        check(result.returncode == code, f"{arguments}: exit {result.returncode}, wanted {code}")


def connection_refused(host, port):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        try:
            sock.connect((host, port))
        except OSError:
            return True
    return False


def pg(host, port, password, **extra):
    import psycopg
    covered.add("psycopg")
    return psycopg.connect(host=host, port=port, user="app", password=password, dbname="ramsql", connect_timeout=5,
                           autocommit=True, **extra)


def pg_query(host, port, password, **extra):
    with pg(host, port, password, **extra) as db:
        check(db.execute("SELECT 41 + 1").fetchone() == (42,))
        row = db.execute("SELECT client_addr, client_port FROM pg_stat_activity WHERE pid = pg_backend_pid()").fetchone()
        return str(row[0]) if row and row[0] is not None else None


def refusal_contracts(binary, verifier, host):
    auth = ["--auth-user", "app", "--auth-verifier-file", str(verifier)]
    targets = ["*", "0.0.0.0", "::"] + ([host] if host else [])
    for target in targets:
        # Trust without a password never leaves loopback.
        refused_startup(binary, ["--listen-addresses", target, "--insecure-local"], "InsecureListenAddresses", 2)
        # Without credentials nothing listens anywhere.
        refused_startup(binary, ["--listen-addresses", target], "AuthenticationRequired")
    refused_startup(binary, ["--listen-addresses", "localhost,10.255.255.1", "--insecure-local"], "InsecureListenAddresses", 2)
    for bad in ("", " ", "1.2.3", "256.1.1.1", "*,127.0.0.1", "0.0.0.0,127.0.0.1", "::,::1", "127.0.0.1,127.0.0.1",
                "localhost,127.0.0.1", "db.example.com", "127.0.0.1,", ",127.0.0.1", "[127.0.0.1]",
                "1.1.1.1,2.2.2.2,3.3.3.3,4.4.4.4,5.5.5.5,6.6.6.6,7.7.7.7,8.8.8.8,9.9.9.9"):
        refused_startup(binary, ["--listen-addresses", bad, *auth], "InvalidServerOptions", 2)
    refused_startup(binary, ["--authentication-timeout-ms", "0", "--insecure-local"], "InvalidServerOptions", 2)
    # A literal address the host does not have fails startup (no silent skip).
    refused_startup(binary, ["--listen-addresses", "192.0.2.123", *auth], "AddressUnavailable")


def capability_contracts(binary):
    def capabilities(*arguments):
        result = subprocess.run([str(binary), "--capabilities", "--workers", "1", *arguments], capture_output=True, timeout=30)
        check(result.returncode == 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout)

    default = capabilities()
    check(default["bind"] == "127.0.0.1" and default["listen_addresses"] == ["127.0.0.1"])
    check(default["authentication_timeout_ms"] == 10000)
    every = capabilities("--listen-addresses", " * ", "--authentication-timeout-ms", "2500")
    check(every["bind"] == "0.0.0.0" and every["listen_addresses"] == ["0.0.0.0", "::"], every["listen_addresses"])
    check(every["authentication_timeout_ms"] == 2500)
    listed = capabilities("--listen-addresses", "localhost,[2001:DB8:0:0::7],10.0.0.1")
    check(listed["listen_addresses"] == ["127.0.0.1", "::1", "2001:db8::7", "10.0.0.1"], listed["listen_addresses"])
    result = subprocess.run([str(binary), "--help"], capture_output=True, timeout=30)
    check(b"--listen-addresses" in result.stdout and b"--authentication-timeout-ms" in result.stdout)


def remote_contracts(binary, verifier, password, host, ipv6, identity):
    auth = ["--memory", "--auth-user", "app", "--auth-verifier-file", str(verifier)]
    warning = "listening on non-loopback addresses without TLS"
    if host:
        with Server(binary, ["--listen-addresses", host, "--port", "0", *auth], 1) as server:
            check(server.hosts() == [host], server.listeners)
            port = server.port()
            check(pg_query(host, port, password) == host, "pg_stat_activity should show the client's address")
            # Only the listed address listens: loopback is closed.
            check(connection_refused("127.0.0.1", port), "a non-loopback listener also accepted loopback")
            check(any(warning in line for line in server.errors), "no plaintext warning for a non-loopback listener")
            covered.add(f"non-loopback IPv4 ({host})")

    expected = 2 if ipv6 else 1
    with Server(binary, ["--listen-addresses", "*", "--port", "0", *auth], expected) as server:
        check(server.hosts()[0] == "0.0.0.0" and server.hosts()[1:] == (["::"] if ipv6 else []), server.listeners)
        port = server.port()
        check(pg_query("127.0.0.1", port, password) == "127.0.0.1")
        if host:
            check(pg_query(host, port, password) == host)
        if ipv6:
            check(pg_query("::1", port, password) == "::1", "IPv6 client address")
            covered.add("* (0.0.0.0 and ::)")
        if not ipv6:
            check(any("is not available on this host" in line for line in server.errors), "skipped :: was not reported")

    if ipv6:
        # A lone :: is dual-stack: IPv4 clients arrive IPv4-mapped and show as IPv4.
        with Server(binary, ["--listen-addresses", "::", "--port", "0", *auth], 1) as server:
            check(server.hosts() == ["::"], server.listeners)
            port = server.port()
            check(pg_query("127.0.0.1", port, password) == "127.0.0.1", "dual-stack IPv4 peer")
            check(pg_query("::1", port, password) == "::1")
            covered.add(":: dual-stack")
        # Loopback IPv6 needs no authentication change: --insecure-local stays allowed.
        with Server(binary, ["--listen-addresses", "localhost", "--port", "0", "--memory", "--insecure-local"], 2) as server:
            check(server.hosts() == ["127.0.0.1", "::1"], server.listeners)
            check(not any(warning in line for line in server.errors), "loopback listener warned about TLS")
            import psycopg
            with psycopg.connect(host="::1", port=server.port(), user="postgres", dbname="ramsql", connect_timeout=5) as db:
                check(db.execute("SELECT 1").fetchone() == (1,))
            covered.add("localhost (127.0.0.1 and ::1)")

    # TLS: PostgreSQL, MySQL and TDS listeners on every address, no warning.
    ca, certificate, key = identity
    tls = ["--tls-cert-der", str(certificate), "--tls-key-raw", str(key)]
    target = "*"
    with Server(binary, ["--listen-addresses", target, "--port", "0", "--mysql-port", "0", "--mssql-port", "0", *auth, *tls],
                3 * expected) as server:
        check(not any(warning in line for line in server.errors), "TLS listener warned about plaintext")
        check(sorted({kind for kind, _, _ in server.listeners}) == ["mssql", "mysql", "postgres"])
        remote = host or "127.0.0.1"
        clients = [remote] + (["::1"] if ipv6 else [])
        for client_host in clients:
            check(pg_query(client_host, server.port(), password, sslmode="verify-ca", sslrootcert=str(ca)) is not None)
            import pymysql
            with pymysql.connect(host=client_host, port=server.port("mysql"), user="app", password=password, database="ramsql",
                                 connect_timeout=5, ssl={"ca": str(ca), "check_hostname": False}) as db, db.cursor() as cursor:
                cursor.execute("SELECT 7")
                check(cursor.fetchone() == (7,))
            covered.add("PyMySQL")
            from test_auth_mysql_tds import tls13_pytds
            import pytds
            tls13_pytds()
            with pytds.connect(server=client_host, port=server.port("mssql"), user="app", password=password, database="ramsql",
                               login_timeout=5, timeout=10, autocommit=True, cafile=str(ca), validate_host=False) as db, \
                    db.cursor() as cursor:
                cursor.execute("SELECT 8")
                check(cursor.fetchone() == (8,))
            covered.add("python-tds")


def bind_contracts(binary, verifier, ipv6):
    with Server(binary, ["--listen-addresses", "127.0.0.1", "--port", "0", "--memory", "--insecure-local"], 1) as server:
        port = server.port()
        # A second server cannot take a live listener's port.
        refused_startup(binary, ["--listen-addresses", "127.0.0.1", "--port", str(port), "--insecure-local"], "BindFailed")
        # Nor can a SO_REUSEADDR socket bind the exact address (Windows would
        # allow it without SO_EXCLUSIVEADDRUSE and split the connections).
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as intruder:
            intruder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                intruder.bind(("127.0.0.1", port))
                stolen = True
            except OSError:
                stolen = False
            check(not stolen, "a SO_REUSEADDR socket bound a live listener's address")
        check(pg_query_trust("127.0.0.1", port), "listener stopped serving after the bind attempts")
    if sys.platform == "darwin":
        return  # BSD SO_REUSEADDR lets a specific address bind beside a wildcard.
    auth = ["--memory", "--auth-user", "app", "--auth-verifier-file", str(verifier)]
    with Server(binary, ["--listen-addresses", "0.0.0.0", "--port", "0", *auth], 1) as server:
        port = server.port()
        refused_startup(binary, ["--listen-addresses", "127.0.0.1", "--port", str(port), "--insecure-local"], "BindFailed")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as intruder:
            intruder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                intruder.bind(("127.0.0.1", port))
                stolen = True
            except OSError:
                stolen = False
            check(not stolen, "a specific SO_REUSEADDR bind took a port of the wildcard listener")
    covered.add("second bind refused")


def pg_query_trust(host, port):
    import psycopg
    with psycopg.connect(host=host, port=port, user="postgres", dbname="ramsql", connect_timeout=5) as db:
        return db.execute("SELECT 1").fetchone() == (1,)


def last_words(sock, seconds):
    """Everything the server sends until it closes, or None if it does not close in time."""
    sock.settimeout(seconds)
    received = b""
    try:
        while data := sock.recv(4096):
            received += data
    except (ConnectionResetError, ConnectionAbortedError):
        pass
    except socket.timeout:
        return None
    return received


PG_LOGIN_TIMEOUT = b"SFATAL\0VFATAL\0C57014\0Mcanceling authentication due to timeout\0\0"
PG_LOGIN_TIMEOUT = b"E" + (len(PG_LOGIN_TIMEOUT) + 4).to_bytes(4, "big") + PG_LOGIN_TIMEOUT
MYSQL_LOGIN_TIMEOUT = b"\xff\x13\x04#08S01Bad handshake"


def tls_deadline_contracts(binary, verifier, identity):
    """The same words over TLS, and before it while the client has not finished asking for it."""
    ca, certificate, key = identity
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname = False
    ssl_request = bytes.fromhex("0000000804d2162f")
    # --workers 2: TLS is negotiated by the acceptor, then by a reactor. 1: by the one loop.
    for workers in ("1", "2"):
        with Server(binary, ["--port", "0", "--authentication-timeout-ms", "1000", "--memory", "--workers", workers,
                             "--auth-user", "app", "--auth-verifier-file", str(verifier), "--tls-cert-der", str(certificate),
                             "--tls-key-raw", str(key)], 1) as server:
            port = server.port()
            for label, sent, wanted in (("nothing", b"", b""), ("half an SSLRequest", ssl_request[:5], PG_LOGIN_TIMEOUT)):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as stalled:
                    stalled.sendall(sent)
                    said = last_words(stalled, 8)
                    check(said == wanted, f"--workers {workers}, {label}: {said!r}")
            # The handshake begun and left: no keys, so no words, only the end.
            with socket.create_connection(("127.0.0.1", port), timeout=5) as stalled:
                stalled.sendall(ssl_request)
                check(stalled.recv(1) == b"S", "no TLS")
                said = last_words(stalled, 8)
                check(said == b"", f"--workers {workers}, plaintext during a TLS handshake: {said!r}")
            for label, sent, offered in (("half a startup packet", pg_startup("app")[:9], False), ("no SASL answer", pg_startup("app"), True)):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    raw.sendall(ssl_request)
                    check(raw.recv(1) == b"S", "no TLS")
                    with context.wrap_socket(raw, server_hostname="localhost", suppress_ragged_eofs=False) as stalled:
                        stalled.sendall(sent)
                        if offered:
                            tag, _ = pg_receive(stalled)
                            check(tag == b"R", "server did not offer SASL")
                        # A clean end: close_notify, not a cut stream.
                        said = last_words(stalled, 8)
                        check(said == PG_LOGIN_TIMEOUT, f"--workers {workers}, {label} over TLS: {said!r}")
    covered.add("login deadline message before and after TLS")


def deadline_contracts(binary, verifier, password):
    auth = ["--memory", "--auth-user", "app", "--auth-verifier-file", str(verifier)]
    # idle_ms stays 30 s: only the authentication deadline can close these.
    with Server(binary, ["--port", "0", "--authentication-timeout-ms", "1000", *auth], 1) as server:
        port = server.port()
        with pg("127.0.0.1", port, password) as db:
            # SCRAM: startup sent, SASL offered, the client never answers.
            with socket.create_connection(("127.0.0.1", port), timeout=5) as stalled:
                stalled.sendall(pg_startup("app"))
                tag, body = pg_receive(stalled)
                check(tag == b"R" and body[:4] == b"\0\0\0\x0a", "server did not offer SASL")
                started = time.monotonic()
                said = last_words(stalled, 8)
                waited = time.monotonic() - started
                check(said == PG_LOGIN_TIMEOUT and waited < 6, f"stalled SCRAM login: {said!r} after {waited}")
            # Half a startup packet waits in the pre-startup queue, with its own deadline.
            with socket.create_connection(("127.0.0.1", port), timeout=5) as stalled:
                stalled.sendall(pg_startup("app")[:9])
                said = last_words(stalled, 8)
                check(said == PG_LOGIN_TIMEOUT, f"half a startup packet: {said!r}")
            # A logged-in session outlives the deadline.
            time.sleep(1.5)
            check(db.execute("SELECT 5").fetchone() == (5,), "authenticated session closed by the login deadline")
    # MySQL: the handshake greeting is answered by nothing.
    with Server(binary, ["--protocol", "mysql", "--port", "0", "--authentication-timeout-ms", "1000", "--memory",
                         "--insecure-local"], 1) as server:
        with socket.create_connection(("127.0.0.1", server.port("mysql")), timeout=5) as stalled:
            check(len(stalled.recv(4096)) > 4, "no MySQL greeting")
            said = last_words(stalled, 8)
            wanted = len(MYSQL_LOGIN_TIMEOUT).to_bytes(3, "little") + b"\1" + MYSQL_LOGIN_TIMEOUT
            check(said == wanted, f"stalled MySQL handshake: {said!r}")
    # TDS: a client that connects and never sends PRELOGIN.
    with Server(binary, ["--protocol", "mssql", "--port", "0", "--authentication-timeout-ms", "1000", "--memory",
                         "--insecure-local"], 1) as server:
        with socket.create_connection(("127.0.0.1", server.port("mssql")), timeout=5) as stalled:
            said = last_words(stalled, 8)
            check(said is not None and len(said) > 28 and said[:2] == b"\4\1" and int.from_bytes(said[2:4], "big") == len(said),
                  f"stalled TDS login: {said!r}")
            check(said[8] == 0xAA and int.from_bytes(said[11:15], "little") == 17830, f"stalled TDS login: {said!r}")
    covered.add("authentication deadline (PostgreSQL SCRAM, MySQL, TDS)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--require-remote", action="store_true", help="fail unless a non-loopback IPv4 address is available")
    args = parser.parse_args()
    binary = args.binary.resolve()
    host = host_ipv4()
    check(host is not None or not args.require_remote, "--require-remote: no non-loopback IPv4 address on this host")
    ipv6 = ipv6_available()
    from test_auth_mysql_tds import identity
    with tempfile.TemporaryDirectory(prefix="ramsql-listen-") as temporary:
        directory = Path(temporary)
        password = secrets.token_urlsafe(24)
        verifier = directory / "app.verifier"
        verifier.write_bytes(make_verifier(password.encode(), secrets.token_bytes(32)) + b"\n")
        verifier.chmod(0o600)
        refusal_contracts(binary, verifier, host)
        capability_contracts(binary)
        certificates = identity(directory)
        remote_contracts(binary, verifier, password, host, ipv6, certificates)
        bind_contracts(binary, verifier, ipv6)
        deadline_contracts(binary, verifier, password)
        tls_deadline_contracts(binary, verifier, certificates)
    print(json.dumps({"suite": "listen", "pass": True, "assertions": assertions, "remote_ipv4": host is not None,
                      "ipv6": ipv6, "covered": sorted(covered)}))


if __name__ == "__main__":
    main()
