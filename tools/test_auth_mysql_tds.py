"""Live MySQL and TDS password logins over TLS against SCRAM-SHA-256 verifiers.

RAMSQL verifies MySQL caching_sha2_password and TDS LOGIN7 passwords against
the PostgreSQL credential sources (--auth-verifier-file, --auth-credentials-
file) and, with role binding, SQL-set role passwords (pg_authid.rolpassword)
on all three protocols. Clients: PyMySQL and mysql-connector (pure Python) with TLS 1.3,
python-tds over TLS carried in PRELOGIN packets, a TDS 8 strict connection
(TLS first, ALPN tds/8.0), Microsoft's ODBC Driver 18 through pyodbc when it
is installed (--require-odbc makes it mandatory) and independent raw-socket
protocol checks.
python-tds pins TLS 1.2 (pytds.tls.create_context); RAMSQL speaks only TLS
1.3, so this suite gives python-tds a TLS 1.3 context with the same checks.
"""

import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_auth import make_verifier  # noqa: E402

assertions = 0
clients_used = set()


def check(ok, message="MySQL/TDS authentication contract failed"):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(message)


def refused(action, *errors, message="invalid login was accepted"):
    try:
        connection = action()
    except errors:
        check(True)
        return
    try:
        connection.close()
    finally:
        raise AssertionError(message)


def identity(directory):
    """A P-256 CA and leaf (DNS:localhost, IP:127.0.0.1): DER leaf + raw scalar."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "RAMSQL test CA")])
    ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
          .serial_number(1).not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
            .issuer_name(ca_name).public_key(key.public_key()).serial_number(2)
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    ca_path, cert_path, key_path = directory / "ca.pem", directory / "leaf.der", directory / "leaf.scalar"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(leaf.public_bytes(serialization.Encoding.DER))
    key_path.write_bytes(key.private_numbers().private_value.to_bytes(32, "big"))
    key_path.chmod(0o600)
    return ca_path, cert_path, key_path


class Server:
    def __init__(self, binary, arguments):
        self.process = subprocess.Popen([str(binary), "--serve", "--port", "0", "--mysql-port", "0", "--mssql-port", "0",
                                         "--workers", "1", *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.errors = []
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in self.process.stdout], daemon=True).start()
        threading.Thread(target=lambda: [self.errors.append(line) for line in self.process.stderr], daemon=True).start()
        self.ports = {}
        deadline = time.monotonic() + 30
        while len(self.ports) < 3:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                self.close()
                raise RuntimeError("RAMSQL did not start: " + "".join(self.errors))
            match = re.fullmatch(r"RAMSQL (\w+) 127\.0\.0\.1:(\d+)\s*", line)
            check(match is not None, f"unexpected startup line {line!r}")
            self.ports[match[1]] = int(match[2])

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
            # Durable startup reports the opened WAL on stderr, and structured
            # events below ERROR (monitor.sig) are expected; nothing else.
            unexpected = [line for line in self.errors if line.strip() and not line.startswith("ramsql: data file ")
                          and not re.match(r"^\S+ (?:INFO|DEBUG|WARNING) [a-z_]+(?: |$)", line)
                          and not re.match(r"^ramsql: (?:ready to accept connections|shutdown requested |shutdown complete)", line)]
            check(not unexpected, "server logged errors: " + "".join(unexpected))


# ---------------------------------------------------------------- MySQL

def pymysql_connect(port, user, password, ca=None, **extra):
    import pymysql
    clients_used.add("PyMySQL")
    options = dict(host="127.0.0.1", port=port, user=user, password=password, database="ramsql", connect_timeout=5, autocommit=True)
    if ca is not None:
        options["ssl"] = {"ca": str(ca)}
    else:
        # PyMySQL otherwise upgrades to unverified TLS when CLIENT_SSL is offered.
        options["ssl_disabled"] = True
    return pymysql.connect(**options, **extra)


def mysql_refused(port, user, password, ca, wanted=None, code=1045):
    import pymysql
    try:
        connection = pymysql_connect(port, user, password, ca)
    except pymysql.err.OperationalError as error:
        check(error.args[0] == code, f"unexpected MySQL refusal {error.args}")
        if wanted is not None:
            check(wanted in str(error.args[1]), f"unexpected MySQL refusal text {error.args}")
        return
    connection.close()
    raise AssertionError("MySQL accepted an invalid login")


def mysql_raw_full_auth(port, ca, user, password):
    """An independent caching_sha2_password client: the server asks every
    cache miss (wrong password, unknown user) for full authentication."""
    import hashlib

    def packet(sock):
        header = exact(sock, 4)
        return header[3], exact(sock, int.from_bytes(header[:3], "little"))

    def send(sock, sequence, payload):
        sock.sendall(len(payload).to_bytes(3, "little") + bytes([sequence]) + payload)

    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        _, greeting = packet(raw)
        check(greeting[0] == 10 and greeting.endswith(b"caching_sha2_password\0"))
        fixed = greeting[greeting.index(b"\0") + 1:]  # after the version text
        nonce = fixed[4:12] + fixed[31:43]
        flags = int.from_bytes(fixed[13:15], "little") | int.from_bytes(fixed[18:20], "little") << 16
        check(flags & 0x800 != 0, "CLIENT_SSL was not advertised")
        client = 0x200 | 0x8000 | 0x80000 | 8 | 0x800
        send(raw, 1, struct.pack("<IIB23x", client, 1 << 24, 45))
        context = ssl.create_default_context(cafile=str(ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        with context.wrap_socket(raw, server_hostname="127.0.0.1") as sock:
            stage1 = hashlib.sha256(password).digest()
            mask = hashlib.sha256(hashlib.sha256(stage1).digest() + nonce).digest()
            scramble = bytes(a ^ b for a, b in zip(stage1, mask))
            send(sock, 2, struct.pack("<IIB23x", client, 1 << 24, 45) + user + b"\0" + bytes([32]) + scramble +
                 b"ramsql\0caching_sha2_password\0")
            sequence, reply = packet(sock)
            if reply == b"\x01\x03":
                sequence, reply = packet(sock)
                return "fast", reply[0]
            check(sequence == 3 and reply == b"\x01\x04", f"no full-authentication request: {reply!r}")
            send(sock, 4, password + b"\0")
            sequence, reply = packet(sock)
            check(sequence == 5)
            return "full", reply[0]


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        check(bool(chunk), "connection closed early")
        data += chunk
    return bytes(data)


def mysql_contracts(port, ca, user, password):
    import pymysql

    # Nothing cached yet: a plain-TCP login is refused before any cleartext.
    mysql_refused(port, user, password, None, "requires TLS")
    # Full authentication over TLS 1.3.
    with pymysql_connect(port, user, password, ca) as db:
        cipher = db._sock.version()
        check(cipher == "TLSv1.3", f"MySQL session is not TLS 1.3: {cipher}")
        with db.cursor() as cursor:
            cursor.execute("CREATE TABLE my_auth (id INT PRIMARY KEY, label TEXT)")
            cursor.execute("INSERT INTO my_auth VALUES (%s, %s)", (1, "mysql"))
            cursor.execute("SELECT id, label FROM my_auth")
            check(cursor.fetchall() == ((1, "mysql"),))
    # Fast authentication: the cached digest admits the scramble alone,
    # over TLS and over plain TCP (no cleartext is ever sent there).
    with pymysql_connect(port, user, password, ca) as db, db.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM my_auth")
        check(cursor.fetchone() == (1,))
    with pymysql_connect(port, user, password, None) as db, db.cursor() as cursor:
        cursor.execute("SELECT label FROM my_auth")
        check(cursor.fetchone() == ("mysql",))
    check(mysql_raw_full_auth(port, ca, user.encode(), password.encode()) == ("fast", 0))
    # Wrong passwords and unknown users: TLS full authentication, refused.
    mysql_refused(port, user, "wrong-password", ca)
    mysql_refused(port, "no_such_user", password, ca)
    mysql_refused(port, user, "", ca)
    mysql_refused(port, user, "wrong-password", None, "requires TLS")
    check(mysql_raw_full_auth(port, ca, user.encode(), b"wrong-password") == ("full", 0xff))
    check(mysql_raw_full_auth(port, ca, b"no_such_user", password.encode()) == ("full", 0xff))
    # Still accepted after the refusals (nothing was evicted).
    with pymysql_connect(port, user, password, None) as db:
        check(db.open)
    # mysql-connector (pure Python): AuthSwitch from mysql_native_password.
    try:
        import mysql.connector
    except ImportError:
        return
    clients_used.add("mysql-connector-python")
    options = dict(host="127.0.0.1", port=port, user=user, password=password, database="ramsql", use_pure=True,
                   ssl_ca=str(ca), ssl_verify_cert=True, connection_timeout=5)
    for plugin in ("caching_sha2_password", "mysql_native_password"):
        connection = mysql.connector.connect(auth_plugin=plugin, **options)
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT label FROM my_auth WHERE id = 1")
            check(cursor.fetchall() == [("mysql",)])
            cursor.close()
        finally:
            connection.close()
    # COM_CHANGE_USER logs in again over the open connection, with a nonce of
    # its own; a wrong password ends the connection, as MySQL does.
    connection = mysql.connector.connect(**options)
    try:
        cursor = connection.cursor()
        cursor.execute("CREATE TEMPORARY TABLE before_change (id INT)")
        cursor.close()
        connection.cmd_change_user(user, password, "ramsql")
        cursor = connection.cursor()
        cursor.execute("SELECT label FROM my_auth WHERE id = 1")
        check(cursor.fetchall() == [("mysql",)], "no session after COM_CHANGE_USER")
        try:
            cursor.execute("SELECT id FROM before_change")
        except mysql.connector.Error as error:
            check(error.errno == 1146, f"unexpected error {error}")
        else:
            check(False, "a temporary table outlived COM_CHANGE_USER")
        cursor.close()
        try:
            connection.cmd_change_user(user, "wrong-password", "ramsql")
        except mysql.connector.Error:
            check(True)
        else:
            check(False, "COM_CHANGE_USER accepted a wrong password")
        try:
            connection.cmd_query("SELECT 1")
        except (mysql.connector.Error, OSError):
            check(True)
        else:
            check(False, "the connection survived a refused COM_CHANGE_USER")
    finally:
        try:
            connection.close()
        except (mysql.connector.Error, OSError):
            pass
    refused(lambda: mysql.connector.connect(**(options | {"password": "wrong-password"})), mysql.connector.Error)
    refused(lambda: mysql.connector.connect(**(options | {"user": "no_such_user"})), mysql.connector.Error)


# ---------------------------------------------------------------- TDS

def tls13_pytds():
    """python-tds pins TLS 1.2; give it a TLS 1.3 context with the same checks."""
    import OpenSSL.SSL
    import pytds.tls

    def create_context(cafile):
        context = OpenSSL.SSL.Context(OpenSSL.SSL.TLS_METHOD)
        context.set_min_proto_version(OpenSSL.SSL.TLS1_3_VERSION)
        context.set_verify(OpenSSL.SSL.VERIFY_PEER, pytds.tls.verify_cb)
        context.load_verify_locations(cafile=cafile)
        return context

    pytds.tls.create_context = create_context


def pytds_connect(port, user, password, ca=None, **extra):
    import pytds
    clients_used.add("python-tds")
    options = dict(server="127.0.0.1", port=port, user=user, password=password, database="ramsql", login_timeout=5, timeout=10,
                   autocommit=True)
    if ca is not None:
        # Chain verification stays on; pytds' own host check reads DNS SANs only.
        options |= dict(cafile=str(ca), validate_host=False)
    return pytds.connect(**options, **extra)


def tds_refused(action):
    import pytds
    refused(action, pytds.Error, OSError, message="TDS accepted an invalid login")


def strict_socket(port, ca, curve=None):
    context = ssl.create_default_context(cafile=str(ca))
    if curve is not None:
        context.set_ecdh_curve(curve)  # offer (and share) this group only
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.set_alpn_protocols(["tds/8.0"])
    raw = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock = context.wrap_socket(raw, server_hostname="localhost")
    check(sock.version() == "TLSv1.3" and sock.selected_alpn_protocol() == "tds/8.0", "TDS 8 strict did not negotiate ALPN tds/8.0")
    return sock


def tds_contracts(port, ca, user, password):
    tls13_pytds()
    with pytds_connect(port, user, password, ca) as db, db.cursor() as cursor:
        cursor.execute("CREATE TABLE tds_auth (id INT PRIMARY KEY, label TEXT)")
        cursor.execute("INSERT INTO tds_auth VALUES (%s, %s)", (1, "tds"))
        cursor.execute("SELECT id, label FROM tds_auth")
        check(cursor.fetchall() == [(1, "tds")])
    # ENCRYPT_OFF ("login only") still gets a fully encrypted session.
    with pytds_connect(port, user, password, ca, enc_login_only=True) as db, db.cursor() as cursor:
        cursor.execute("SELECT label FROM tds_auth WHERE id = 1")
        check(cursor.fetchone() == ("tds",))
        # A long value in both directions, across packets and TLS records.
        long_text = "0123456789\u00e9" * 3000
        cursor.execute("SELECT %s", (long_text,))
        check(cursor.fetchone()[0] == long_text, "TDS long value over TLS")
        # Attention over TLS: the rest of a result is dropped, the session goes on.
        cursor.execute("SELECT id FROM tds_auth; SELECT label FROM tds_auth")
        cursor.cancel()
        cursor.execute("SELECT id FROM tds_auth")
        check(cursor.fetchall() == [(1,)], "TDS session after Attention")
    # Transaction manager requests on an encrypted session.
    with pytds_connect(port, user, password, ca) as db, db.cursor() as cursor:
        db.autocommit = False
        cursor.execute("UPDATE tds_auth SET label = 'undone' WHERE id = 1")
        db.rollback()
        cursor.execute("SELECT label FROM tds_auth WHERE id = 1")
        check(cursor.fetchone() == ("tds",), "TDS rollback over TLS")
        db.rollback()
    tds_refused(lambda: pytds_connect(port, user, "wrong-password", ca))
    tds_refused(lambda: pytds_connect(port, "no_such_user", password, ca))
    tds_refused(lambda: pytds_connect(port, user, "", ca))
    # Without TLS the client is refused before it sends the password.
    tds_refused(lambda: pytds_connect(port, user, password))
    # TDS 8 strict: TLS first, then PRELOGIN and LOGIN7 inside it.
    with pytds_connect(port, user, password, sock=strict_socket(port, ca)) as db, db.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM tds_auth")
        check(cursor.fetchone() == (1,))
    clients_used.add("TDS 8 strict (Python ssl + python-tds)")
    tds_refused(lambda: pytds_connect(port, user, "wrong-password", sock=strict_socket(port, ca)))


ODBC_DRIVER = "ODBC Driver 18 for SQL Server"


def odbc_driver():
    """pyodbc with Microsoft's ODBC Driver 18, or None when either is missing."""
    try:
        import pyodbc
    except ImportError:
        return None
    return pyodbc if ODBC_DRIVER in pyodbc.drivers() else None


odbc_tds7 = {}


def odbc_contracts(port, certificate, user, password):
    """Microsoft's own driver: LOGIN7 with fExtension (UTF-8 and session
    features) and packet-size negotiation. TDS 8 strict (TLS 1.3, the only
    mode Microsoft documents for TLS 1.3) is required; TDS 7.x encryption
    (Encrypt=yes/optional/no) is measured and reported, because whether the
    driver offers TLS 1.3 there depends on the platform's TLS stack."""
    import pyodbc
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    pem = certificate.with_suffix(".pem")
    pem.write_bytes(x509.load_der_x509_certificate(certificate.read_bytes()).public_bytes(serialization.Encoding.PEM))
    base = f"Driver={{{ODBC_DRIVER}}};Server=127.0.0.1,{port};Database=ramsql;LoginTimeout=8;"
    strict = f"Encrypt=strict;ServerCertificate={pem}"

    def connect(extra, login=user, secret=password):
        return pyodbc.connect(base + f"UID={login};PWD={{{secret}}};" + extra, timeout=8, autocommit=True)

    def read(extra):
        with connect(extra) as db:
            check(db.cursor().execute("SELECT label FROM tds_auth WHERE id = 1").fetchone()[0] == "tds", f"ODBC {extra} read failed")
            check(db.getinfo(pyodbc.SQL_DBMS_NAME) == "RAMSQL")

    # Strict pins the exact server certificate (the test CA is not in the OS store).
    for extra in (strict, strict + ";Packet Size=32767", strict + ";Packet Size=512"):
        read(extra)
    with connect(strict) as db:
        cursor = db.cursor()
        cursor.execute("CREATE TABLE odbc_auth (id INT PRIMARY KEY, label TEXT)")
        cursor.execute("INSERT INTO odbc_auth VALUES (1, 'x' + REPLICATE(CAST('y' AS VARCHAR(MAX)), 9000))")
        check(len(cursor.execute("SELECT label FROM odbc_auth").fetchone()[0]) == 9001, "ODBC large value across packets")
        # sp_prepexec, then sp_execute for the same text.
        for number in (2, 3, 4):
            cursor.execute("INSERT INTO odbc_auth VALUES (?, ?)", number, f"label {number}")
        rows = [tuple(row) for row in cursor.execute("SELECT id, label FROM odbc_auth WHERE id > ? ORDER BY id", 1).fetchall()]
        check(rows == [(n, f"label {n}") for n in (2, 3, 4)], f"ODBC prepared statements: {rows}")
        db.autocommit = False
        cursor.execute("DELETE FROM odbc_auth WHERE id = ?", 2)
        db.rollback()
        db.autocommit = True
        check(cursor.execute("SELECT count(*) FROM odbc_auth").fetchone()[0] == 4, "ODBC rollback")
        cursor.execute("DROP TABLE odbc_auth")
    # TDS 7.x encryption trusts the certificate; the session is still all TLS.
    for mode in ("yes", "optional", "no"):
        try:
            read(f"Encrypt={mode};TrustServerCertificate=yes")
            odbc_tds7[mode] = "works"
        except pyodbc.Error as error:
            # RAMSQL speaks TLS 1.3 only; a client that offers TLS 1.2 alone is reset.
            check("10054" in str(error) or "SSL Provider" in str(error), f"ODBC Encrypt={mode} failed past TLS: {error}")
            odbc_tds7[mode] = "client offered no TLS 1.3"

    def odbc_refused(action, wanted):
        try:
            action()
        except pyodbc.Error as error:
            check(any(text in str(error) for text in wanted), f"ODBC refusal said {error}")
        else:
            check(False, "ODBC accepted an invalid login")

    odbc_refused(lambda: connect(strict, secret="wrong-password"), ("18456",))
    odbc_refused(lambda: connect(strict, login="no_such_user"), ("18456",))
    odbc_refused(lambda: connect(strict, secret=""), ("18456",))
    # Integrated logins: refused by RAMSQL, or by the client when it has no
    # Kerberos/SSPI credentials to send (Linux runners).
    odbc_refused(lambda: pyodbc.connect(base + "Trusted_Connection=yes;" + strict, timeout=8),
                 ("integrated and federated", "SSPI Provider", "Kerberos"))
    clients_used.add(f"Microsoft {ODBC_DRIVER} (pyodbc)")


def curve_contracts(ports, ca, user, password):
    """Key exchange: X25519 is preferred; a client that offers only P-256
    (Windows Server 2025 Schannel, FIPS-configured stacks) gets P-256 ECDHE;
    a client with no common group is refused before any password is sent."""
    import pytds

    def postgres_tls(curve):
        context = ssl.create_default_context(cafile=str(ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.set_ecdh_curve(curve)
        raw = socket.create_connection(("127.0.0.1", ports["postgres"]), timeout=5)
        raw.sendall(struct.pack(">II", 8, 80877103))
        check(raw.recv(1) == b"S", "PostgreSQL refused SSLRequest")
        return context.wrap_socket(raw, server_hostname="localhost")

    with postgres_tls("prime256v1") as sock:
        check(sock.version() == "TLSv1.3", "PostgreSQL P-256 handshake")
    with pytds_connect(ports["mssql"], user, password, sock=strict_socket(ports["mssql"], ca, "prime256v1")) as db, db.cursor() as cursor:
        cursor.execute("SELECT label FROM tds_auth WHERE id = 1")
        check(cursor.fetchone() == ("tds",), "TDS 8 strict over P-256 ECDHE")
    for connect in (lambda: postgres_tls("secp384r1"), lambda: strict_socket(ports["mssql"], ca, "secp384r1")):
        refused(connect, ssl.SSLError, OSError, message="a handshake without a common group succeeded")
    clients_used.add("Python ssl limited to P-256")
    hello_retry_contracts(ports, ca)


def hello_retry_contracts(ports, ca):
    """HelloRetryRequest (RFC 8446 4.1.4): OpenSSL shares a key only for its
    first configured group, so -groups P-384:P-256 and P-384:X25519 need a
    retry for the group RAMSQL supports; P-384 alone is refused. Skipped
    when no openssl binary is on PATH."""
    openssl = shutil.which("openssl")
    if openssl is None:
        print("hello_retry_contracts: openssl not on PATH, skipped", file=sys.stderr)
        return

    def s_client(groups):
        command = [openssl, "s_client", "-connect", f"127.0.0.1:{ports['postgres']}", "-starttls", "postgres",
                   "-tls1_3", "-groups", groups, "-servername", "localhost", "-CAfile", str(ca),
                   "-verify_return_error", "-msg"]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        return result.returncode, result.stdout + result.stderr

    for groups, name in (("P-384:P-256", ("prime256v1", "P-256", "secp256r1")), ("P-384:X25519", ("X25519",))):
        code, output = s_client(groups)
        hellos = re.findall(r"^<<< [^\n]*ServerHello", output, re.M)
        negotiated = re.search(r"(?:(?:Server|Peer) Temp Key: (?:ECDH, )?|Negotiated TLS1\.3 group: )([\w-]+)", output)
        check(code == 0 and len(hellos) == 2 and negotiated is not None and negotiated[1] in name
              and "TLSv1.3" in output, f"openssl -groups {groups}: no HelloRetryRequest handshake ({code})")
    code, output = s_client("P-384")
    check(code != 0 and re.search(r"^<<< [^\n]*ServerHello", output, re.M) is None,
          "openssl -groups P-384 completed a handshake without a common group")
    clients_used.add("OpenSSL s_client HelloRetryRequest")


# ---------------------------------------------------------------- roles

def role_contracts(binary, directory, ca, certificate, key):
    import psycopg
    import pymysql
    import pytds
    from test_postgres_compat import running_ramsql

    def credential(name):
        password = secrets.token_urlsafe(24)
        path = directory / f"{name}.verifier"
        path.write_bytes(make_verifier(password.encode(), secrets.token_bytes(32)) + b"\n")
        path.chmod(0o600)
        return path, password

    wal = directory / "roles.wal"
    admin_verifier, admin_password = credential("postgres")
    with running_ramsql(binary, data_path=wal, create_data=True, auth=("postgres", admin_verifier, admin_password)) as options:
        with psycopg.connect(**options) as db:
            for statement in (
                "CREATE ROLE app_reader LOGIN", "CREATE ROLE app_writer LOGIN", "CREATE ROLE app_admin LOGIN SUPERUSER",
                "CREATE TABLE role_data(id INT PRIMARY KEY, value TEXT)", "INSERT INTO role_data VALUES (1,'hidden'),(2,'visible')",
                "GRANT SELECT ON role_data TO app_reader", "GRANT INSERT ON role_data TO app_writer",
                "ALTER TABLE role_data ENABLE ROW LEVEL SECURITY", "CREATE POLICY visible_rows ON role_data USING (id > 1)",
            ):
                db.execute(statement)
    passwords = {}
    command = [sys.executable, str(ROOT / "tools/create_verifier.py"), "--output", str(directory / "roles.credentials")]
    for name in ("app_reader", "app_writer", "app_admin"):
        path, passwords[name] = credential(name)
        command += ["--credential", name, str(path)]
    check(subprocess.run(command, capture_output=True, timeout=10).returncode == 0, "could not provision credentials")
    tls = ["--tls-cert-der", str(certificate), "--tls-key-raw", str(key)]
    with Server(binary, ["--data", str(wal), "--auth-credentials-file", str(directory / "roles.credentials"), *tls]) as server:
        my, ms = server.ports["mysql"], server.ports["mssql"]
        with pymysql_connect(my, "app_reader", passwords["app_reader"], ca) as db, db.cursor() as cursor:
            cursor.execute("SELECT SUBSTRING_INDEX(CURRENT_USER, '@', 1)")
            check(cursor.fetchone() == ("app_reader",), "MySQL session did not bind the catalog role")
            cursor.execute("SELECT id, value FROM role_data ORDER BY id")
            check(cursor.fetchall() == ((2, "visible"),), "row security was not applied to the MySQL role")
            try:
                cursor.execute("INSERT INTO role_data VALUES (3, 'denied')")
            except pymysql.err.MySQLError:
                check(True)
            else:
                raise AssertionError("MySQL reader inserted without the INSERT grant")
        with pymysql_connect(my, "app_writer", passwords["app_writer"], ca) as db, db.cursor() as cursor:
            cursor.execute("INSERT INTO role_data VALUES (3, 'writer')")
            try:
                cursor.execute("SELECT id FROM role_data")
            except pymysql.err.MySQLError:
                check(True)
            else:
                raise AssertionError("MySQL writer read without the SELECT grant")
        with pytds_connect(ms, "app_reader", passwords["app_reader"], ca) as db, db.cursor() as cursor:
            cursor.execute("SELECT current_user")
            check(cursor.fetchone() == ("app_reader",), "TDS session did not bind the catalog role")
            cursor.execute("SELECT id FROM role_data ORDER BY id")
            check(cursor.fetchall() == [(2,), (3,)])
            try:
                cursor.execute("INSERT INTO role_data VALUES (4, 'denied')")
            except pytds.Error:
                check(True)
            else:
                raise AssertionError("TDS reader inserted without the INSERT grant")
        with pytds_connect(ms, "app_writer", passwords["app_writer"], ca) as db, db.cursor() as cursor:
            try:
                cursor.execute("SELECT id FROM role_data")
            except pytds.Error:
                check(True)
            else:
                raise AssertionError("TDS writer read without the SELECT grant")
        # The reader is cached (fast authentication over plain TCP works) ...
        with pymysql_connect(my, "app_reader", passwords["app_reader"], None) as db:
            check(db.open)
        # ... until a role changes: the role generation makes the entry stale,
        # and a full login of the NOLOGIN role is refused as a locked account.
        with psycopg.connect(host="127.0.0.1", port=server.ports["postgres"], user="app_admin", password=passwords["app_admin"],
                             dbname="ramsql", connect_timeout=5, sslmode="verify-ca", sslrootcert=str(ca)) as db:
            db.execute("ALTER ROLE app_reader NOLOGIN")
        mysql_refused(my, "app_reader", passwords["app_reader"], None, "requires TLS")
        mysql_refused(my, "app_reader", passwords["app_reader"], ca, "Account is locked", code=3118)
        tds_refused(lambda: pytds_connect(ms, "app_reader", passwords["app_reader"], ca))
        with psycopg.connect(host="127.0.0.1", port=server.ports["postgres"], user="app_admin", password=passwords["app_admin"],
                             dbname="ramsql", connect_timeout=5, sslmode="verify-ca", sslrootcert=str(ca)) as db:
            db.execute("ALTER ROLE app_reader LOGIN")
        # The entry was dropped: plain TCP needs a new TLS login first.
        mysql_refused(my, "app_reader", passwords["app_reader"], None, "requires TLS")
        with pymysql_connect(my, "app_reader", passwords["app_reader"], ca) as db:
            check(db.open)
        with pymysql_connect(my, "app_reader", passwords["app_reader"], None) as db:
            check(db.open)


# ---------------------------------------------------------------- catalog passwords

def mysql_error(port, user, password, ca):
    """The MySQL error (code, text) of a refused login, None for a login."""
    import pymysql
    try:
        connection = pymysql_connect(port, user, password, ca)
    except pymysql.err.OperationalError as error:
        return error.args[0], str(error.args[1])
    connection.close()
    return None


def postgres_error(port, ca, user, password):
    """The text of a refused PostgreSQL login, None for a login."""
    import psycopg
    try:
        connection = psycopg.connect(host="127.0.0.1", port=port, user=user, password=password, dbname="ramsql",
                                     connect_timeout=5, sslmode="verify-ca", sslrootcert=str(ca))
    except psycopg.OperationalError as error:
        return str(error)
    connection.close()
    return None


def tds_error(port, ca, user, password):
    import pytds
    try:
        connection = pytds_connect(port, user, password, ca)
    except (pytds.Error, OSError) as error:
        # python-tds retries logins refused with numbers other than 18456 and
        # 18486-18488 until login_timeout, then raises TimeoutError from the
        # last refusal.
        if isinstance(error, TimeoutError) and error.__cause__ is not None:
            error = error.__cause__
        # The server's ERROR token: its number and text (pytds keeps them as attributes).
        return f"{type(error).__name__} {getattr(error, 'msg_no', '')} {getattr(error, 'text', '')} {error}"
    connection.close()
    return None


def catalog_password_contracts(binary, directory, ca, certificate, key):
    """SQL-set role passwords (CREATE/ALTER ROLE ... PASSWORD) log in over
    PostgreSQL (SCRAM), MySQL (full and fast caching_sha2_password) and TDS;
    the credentials file stays the bootstrap; ALTER ROLE PASSWORD
    invalidates MySQL fast authentication; NOLOGIN, VALID UNTIL and
    CONNECTION LIMIT are enforced; ALTER ROLE SET applies; passwords
    survive a durable restart."""
    import psycopg
    from test_postgres_compat import running_ramsql

    wal = directory / "catalog.wal"
    bootstrap_password = secrets.token_urlsafe(24)
    bootstrap_verifier = directory / "catalog-bootstrap.verifier"
    bootstrap_verifier.write_bytes(make_verifier(bootstrap_password.encode(), secrets.token_bytes(32)) + b"\n")
    bootstrap_verifier.chmod(0o600)
    with running_ramsql(binary, data_path=wal, create_data=True, auth=("postgres", bootstrap_verifier, bootstrap_password)) as options:
        with psycopg.connect(**options) as db:
            db.execute("CREATE ROLE cat_admin LOGIN SUPERUSER")
            db.execute("CREATE TABLE cat_rows(id INT PRIMARY KEY)")
            db.execute("INSERT INTO cat_rows VALUES (1)")
    admin_password = secrets.token_urlsafe(24)
    admin_verifier = directory / "cat_admin.verifier"
    admin_verifier.write_bytes(make_verifier(admin_password.encode(), secrets.token_bytes(32)) + b"\n")
    admin_verifier.chmod(0o600)
    credentials = directory / "catalog.credentials"
    command = [sys.executable, str(ROOT / "tools/create_verifier.py"), "--output", str(credentials),
               "--credential", "cat_admin", str(admin_verifier)]
    check(subprocess.run(command, capture_output=True, timeout=10).returncode == 0, "could not provision credentials")
    arguments = ["--data", str(wal), "--auth-credentials-file", str(credentials),
                 "--tls-cert-der", str(certificate), "--tls-key-raw", str(key)]
    user_password, changed_password = secrets.token_urlsafe(18), secrets.token_urlsafe(18)

    def admin(port, *statements):
        with psycopg.connect(host="127.0.0.1", port=port, user="cat_admin", password=admin_password, dbname="ramsql",
                             connect_timeout=5, sslmode="verify-ca", sslrootcert=str(ca), autocommit=True) as db:
            for statement in statements:
                db.execute(statement)

    def logs_in_everywhere(server, user, password):
        pg, my, ms = server.ports["postgres"], server.ports["mysql"], server.ports["mssql"]
        with psycopg.connect(host="127.0.0.1", port=pg, user=user, password=password, dbname="ramsql", connect_timeout=5,
                             sslmode="verify-ca", sslrootcert=str(ca), channel_binding="require") as db:
            check(db.execute("SELECT session_user").fetchone() == (user,), "PostgreSQL did not bind the SQL-set role")
            settings = db.execute("SHOW search_path").fetchone()[0]
        with pymysql_connect(my, user, password, ca) as db, db.cursor() as cursor:
            cursor.execute("SELECT SUBSTRING_INDEX(CURRENT_USER, '@', 1)")
            check(cursor.fetchone() == (user,), "MySQL did not bind the SQL-set role")
            cursor.execute("SELECT current_setting('search_path')")
            check(cursor.fetchone()[0] == settings, "ALTER ROLE SET differs over MySQL")
        with pytds_connect(ms, user, password, ca) as db, db.cursor() as cursor:
            cursor.execute("SELECT current_user")
            check(cursor.fetchone() == (user,), "TDS did not bind the SQL-set role")
            cursor.execute("SELECT current_setting('search_path')")
            check(cursor.fetchone()[0] == settings, "ALTER ROLE SET differs over TDS")
        return settings

    def refused_everywhere(server, user, password, postgres_text, mysql_code, tds_text):
        pg, my, ms = server.ports["postgres"], server.ports["mysql"], server.ports["mssql"]
        text = postgres_error(pg, ca, user, password)
        check(text is not None and postgres_text in text, f"PostgreSQL refusal for {user}: {text!r}")
        error = mysql_error(my, user, password, ca)
        check(error is not None and error[0] == mysql_code, f"MySQL refusal for {user}: {error!r}")
        text = tds_error(ms, ca, user, password)
        check(text is not None and tds_text in text, f"TDS refusal for {user}: {text!r}")

    with Server(binary, arguments) as server:
        pg, my = server.ports["postgres"], server.ports["mysql"]
        admin(pg, f"CREATE ROLE cat_user LOGIN PASSWORD '{user_password}'",
              "ALTER ROLE cat_user SET search_path = 'cat_path'",
              "GRANT SELECT ON cat_rows TO cat_user")
        # The SQL-set password logs in on every protocol, with the role's settings.
        check(logs_in_everywhere(server, "cat_user", user_password) == "cat_path", "ALTER ROLE SET was not applied")
        refused_everywhere(server, "cat_user", "wrong-password", "password authentication failed", 1045, "Login failed")
        # The bootstrap credentials still work (no catalog password for cat_admin).
        logs_in_everywhere(server, "cat_admin", admin_password)
        # caching_sha2_password: the TLS login above filled the cache; fast
        # authentication now works over plain TCP.
        check(mysql_error(my, "cat_user", user_password, None) is None, "fast authentication failed")
        # ALTER ROLE PASSWORD invalidates the cached entry: the old password
        # and the new one both need a new full (TLS) login.
        admin(pg, f"ALTER ROLE cat_user PASSWORD '{changed_password}'")
        error = mysql_error(my, "cat_user", user_password, None)
        check(error is not None and error[0] == 1045 and "requires TLS" in error[1], f"stale fast authentication: {error!r}")
        error = mysql_error(my, "cat_user", changed_password, None)
        check(error is not None and "requires TLS" in error[1], f"new password fast-authenticated before a TLS login: {error!r}")
        refused_everywhere(server, "cat_user", user_password, "password authentication failed", 1045, "Login failed")
        logs_in_everywhere(server, "cat_user", changed_password)
        check(mysql_error(my, "cat_user", changed_password, None) is None, "fast authentication after the change failed")
        # NOLOGIN: PostgreSQL 28000, MySQL 3118 (account locked), TDS 18470 (disabled).
        admin(pg, "ALTER ROLE cat_user NOLOGIN")
        refused_everywhere(server, "cat_user", changed_password, 'role "cat_user" is not permitted to log in', 3118, "disabled")
        admin(pg, "ALTER ROLE cat_user LOGIN")
        # VALID UNTIL in the past fails like a wrong password; 'infinity' does not.
        admin(pg, "ALTER ROLE cat_user VALID UNTIL '2001-01-01 00:00:00+00'")
        refused_everywhere(server, "cat_user", changed_password, "password authentication failed", 1045, "Login failed")
        admin(pg, "ALTER ROLE cat_user VALID UNTIL 'infinity'")
        logs_in_everywhere(server, "cat_user", changed_password)
        # CONNECTION LIMIT counts live sessions of the role on every protocol.
        admin(pg, "ALTER ROLE cat_user CONNECTION LIMIT 1")
        with pymysql_connect(my, "cat_user", changed_password, ca) as held:
            refused_everywhere(server, "cat_user", changed_password, 'too many connections for role "cat_user"', 1203,
                               "too many connections")
            check(held.open)
        # The held session has closed: one login is admitted again.
        deadline = time.monotonic() + 10
        while postgres_error(pg, ca, "cat_user", changed_password) is not None:
            check(time.monotonic() < deadline, "the closed session still counted against CONNECTION LIMIT")
            time.sleep(0.1)
        admin(pg, "ALTER ROLE cat_user CONNECTION LIMIT 0")
        refused_everywhere(server, "cat_user", changed_password, 'too many connections for role "cat_user"', 1203,
                           "too many connections")
        admin(pg, "ALTER ROLE cat_user CONNECTION LIMIT -1")
        # Superusers are exempt.
        admin(pg, "ALTER ROLE cat_admin CONNECTION LIMIT 0")
        logs_in_everywhere(server, "cat_admin", admin_password)
        # A SQL-set password replaces the credentials file's for that role.
        new_admin = secrets.token_urlsafe(18)
        admin(pg, f"ALTER ROLE cat_admin PASSWORD '{new_admin}'")
        refused_everywhere(server, "cat_admin", admin_password, "password authentication failed", 1045, "Login failed")
        logs_in_everywhere(server, "cat_admin", new_admin)
    # Durable restart: the SQL-set passwords and settings are kept; the
    # fast-authentication cache starts empty.
    with Server(binary, arguments) as server:
        error = mysql_error(server.ports["mysql"], "cat_user", changed_password, None)
        check(error is not None and "requires TLS" in error[1], "fast authentication survived a restart")
        check(logs_in_everywhere(server, "cat_user", changed_password) == "cat_path", "role settings lost on restart")
        refused_everywhere(server, "cat_user", user_password, "password authentication failed", 1045, "Login failed")
        logs_in_everywhere(server, "cat_admin", new_admin)
        refused_everywhere(server, "cat_admin", admin_password, "password authentication failed", 1045, "Login failed")


def postgres_contracts(port, ca, user, password):
    """The TLS-required PostgreSQL listener is unchanged beside MySQL/TDS."""
    import psycopg
    clients_used.add("psycopg")
    options = dict(host="127.0.0.1", port=port, user=user, password=password, dbname="ramsql", connect_timeout=5)
    with psycopg.connect(**options, sslmode="verify-ca", sslrootcert=str(ca), channel_binding="require") as db:
        check(db.pgconn.ssl_in_use and db.execute("SELECT count(*) FROM my_auth").fetchone() == (1,))
    refused(lambda: psycopg.connect(**options, sslmode="disable"), psycopg.OperationalError)


def capability_contracts(binary, verifier, certificate, key):
    def capabilities(*arguments):
        result = subprocess.run([str(binary), "--capabilities", *arguments], capture_output=True, timeout=20)
        check(result.returncode == 0, result.stderr.decode(errors="replace"))
        return json.loads(result.stdout)

    check(capabilities()["mysql_tds_authentication"] is False)
    tls = ["--tls-cert-der", str(certificate), "--tls-key-raw", str(key)]
    check(capabilities("--auth-verifier-file", str(verifier), "--mysql-port", "0", *tls)["mysql_tds_authentication"] is True)


def startup_contracts(binary, verifier, certificate, key):
    def fails(arguments, wanted):
        result = subprocess.run([str(binary), "--serve", "--memory", "--port", "0", *arguments], capture_output=True, timeout=20)
        check(result.returncode != 0 and not result.stdout and wanted in result.stderr, f"unsafe startup accepted: {arguments}")

    # Passwords never cross plain TCP: authenticated MySQL/TDS require TLS.
    fails(["--auth-verifier-file", str(verifier), "--mysql-port", "0"], b"AuthenticationRequiresTls")
    fails(["--auth-verifier-file", str(verifier), "--mssql-port", "0"], b"AuthenticationRequiresTls")
    fails(["--auth-verifier-file", str(verifier), "--protocol", "mysql"], b"AuthenticationRequiresTls")
    fails(["--insecure-local", "--mysql-port", "0", "--tls-cert-der", str(certificate), "--tls-key-raw", str(key)], b"InvalidServerOptions")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--require-odbc", action="store_true", help=f"fail unless pyodbc and {ODBC_DRIVER} are installed")
    args = parser.parse_args()
    binary = args.binary.resolve()
    odbc = odbc_driver()
    check(odbc is not None or not args.require_odbc, f"--require-odbc: pyodbc with {ODBC_DRIVER} is not installed")
    with tempfile.TemporaryDirectory(prefix="ramsql-auth-mysql-tds-") as temporary:
        directory = Path(temporary)
        ca, certificate, key = identity(directory)
        password = secrets.token_urlsafe(24)
        verifier = directory / "app.verifier"
        verifier.write_bytes(make_verifier(password.encode(), secrets.token_bytes(32)) + b"\n")
        verifier.chmod(0o600)
        startup_contracts(binary, verifier, certificate, key)
        capability_contracts(binary, verifier, certificate, key)
        arguments = ["--memory", "--auth-user", "app", "--auth-verifier-file", str(verifier),
                     "--tls-cert-der", str(certificate), "--tls-key-raw", str(key)]
        with Server(binary, arguments) as server:
            mysql_contracts(server.ports["mysql"], ca, "app", password)
            tds_contracts(server.ports["mssql"], ca, "app", password)
            curve_contracts(server.ports, ca, "app", password)
            if odbc is not None:
                odbc_contracts(server.ports["mssql"], certificate, "app", password)
            postgres_contracts(server.ports["postgres"], ca, "app", password)
        # --protocol mysql / mssql as the primary listener.
        for protocol, run in (("mysql", mysql_contracts), ("mssql", tds_contracts)):
            command = [str(binary), "--serve", "--protocol", protocol, "--port", "0", "--workers", "1", *arguments]
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                line = process.stdout.readline()
                match = re.fullmatch(rf"RAMSQL {protocol} 127\.0\.0\.1:(\d+)\s*", line)
                check(match is not None, f"--protocol {protocol} did not start: {line!r}")
                run(int(match[1]), ca, "app", password)
            finally:
                process.terminate()
                process.wait(timeout=10)
                process.stdout.close()
                process.stderr.close()
        role_contracts(binary, directory, ca, certificate, key)
        catalog_password_contracts(binary, directory, ca, certificate, key)
    print(json.dumps({"suite": "auth-mysql-tds-live", "pass": True, "assertions": assertions, "clients": sorted(clients_used),
                      "tls": "TLS 1.3 (P-256 ECDSA; X25519 or P-256 ECDHE)", "password_change_invalidation": "tested",
                      "microsoft_odbc": ODBC_DRIVER if odbc is not None else "not installed",
                      "microsoft_odbc_tds7_encryption": odbc_tds7 or None}))


if __name__ == "__main__":
    main()
