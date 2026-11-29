"""Differential PostgreSQL drop-in gate against an isolated native PostgreSQL.

This is deliberately broader than RAMSQL's documented SQL subset. A nonzero exit
for compatibility differences is an expected, useful result while gaps remain.
Passing these probes is necessary, but is not a proof of full PostgreSQL parity.
The native reference uses a locally available Docker image, an OS-chosen loopback
port and a generated password passed through the environment. The owned container
and its anonymous volume are removed on exit; other containers are never touched.
Alternatively, --postgres-bin owns an isolated native POSIX cluster under
--work-dir, stops only its own process, and preserves its files for inspection.

    python tools/test_postgres_compat.py
    python tools/test_postgres_compat.py --legacy-cli  # previous 0.2 binary
    python tools/test_postgres_compat.py --durable --scram  # WAL + SCRAM candidate

Exit codes: 0 all probes match; 1 compatibility gaps; 2 harness/infrastructure error.
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import queue
import re
import socket
import secrets
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))

CREATE = "CREATE TABLE compat (id INTEGER PRIMARY KEY, flag BOOLEAN, label TEXT)"
BASE = (
    CREATE,
    "INSERT INTO compat VALUES (1, TRUE, 'one')",
    "INSERT INTO compat VALUES (2, FALSE, NULL)",
    "INSERT INTO compat VALUES (3, NULL, 'three')",
)


@dataclass(frozen=True)
class Case:
    name: str
    feature: str
    setup: tuple[str, ...] = BASE
    statements: tuple[str, ...] = ()
    operation: str = "sql"


CASES = (
    Case("boolean_text", "typed result metadata", statements=("SELECT flag, label FROM compat WHERE id = 1",)),
    Case("integer_oid", "INTEGER wire OID", statements=("SELECT id FROM compat ORDER BY id",)),
    Case("point_select", "primary key lookup", statements=("SELECT label FROM compat WHERE id = 3",)),
    Case("filter_limit", "filters, order and limit", statements=("SELECT label FROM compat WHERE id > 1 AND id < 4 ORDER BY id DESC LIMIT 1",)),
    Case("crud", "CRUD command results", statements=(
        "INSERT INTO compat VALUES (4, FALSE, 'four')",
        "UPDATE compat SET label = 'changed' WHERE id = 4",
        "SELECT label FROM compat WHERE id = 4",
        "DELETE FROM compat WHERE id = 4",
        "SELECT label FROM compat WHERE id = 4",
    )),
    Case("duplicate_key", "SQLSTATE 23505", statements=("INSERT INTO compat VALUES (1, FALSE, 'duplicate')",)),
    Case("missing_table", "SQLSTATE 42P01", statements=("SELECT * FROM absent",)),
    Case("missing_column", "SQLSTATE 42703", statements=("SELECT missing FROM compat",)),
    Case("not_null", "SQLSTATE 23502", setup=("CREATE TABLE compat (id INTEGER PRIMARY KEY, label TEXT NOT NULL)",), statements=("INSERT INTO compat VALUES (1, NULL)",)),
    Case("integer_positive_overflow", "32-bit INTEGER range", setup=(CREATE,), statements=("INSERT INTO compat VALUES (2147483648, TRUE, 'overflow')",)),
    Case("integer_negative_overflow", "32-bit INTEGER range", setup=(CREATE,), statements=("INSERT INTO compat VALUES (-2147483649, TRUE, 'overflow')",)),
    Case("bigint", "64-bit BIGINT type", setup=("CREATE TABLE compat (id BIGINT PRIMARY KEY, label TEXT)",), statements=("INSERT INTO compat VALUES (9223372036854775807, 'max')", "SELECT id FROM compat")),
    Case("numeric", "exact NUMERIC type", setup=("CREATE TABLE compat (id INTEGER PRIMARY KEY, amount NUMERIC(18,4))",), statements=("INSERT INTO compat VALUES (1, 12.3456)", "SELECT amount FROM compat")),
    Case("degree_trig", "degree trigonometry and float8 metadata", setup=(), statements=(
        "SELECT pg_catalog.sind(30) AS s, cosd(120) AS c, cosd(270) AS axis",
        "SELECT sind('-0'::float8)::text AS signed_zero, sind(-360)::text AS wrapped_zero",
        "SELECT sind('NaN'::float8)::text AS special, cosd(NULL::float8) AS absent",
        "SELECT abs(sind(720.25) - 0.004363309284746572::float8) < 1e-15::float8 AS sine, "
        "abs(cosd(720.25) - 0.9999904807207345::float8) < 1e-15::float8 AS cosine",
    )),
    Case("degree_sine_infinity", "infinite degree input SQLSTATE 22003", setup=(),
         statements=("SELECT sind('Infinity'::float8)",)),
    Case("degree_cosine_infinity", "infinite degree input SQLSTATE 22003", setup=(),
         statements=("SELECT cosd('-Infinity'::float8)",)),
    Case("timestamp", "TIMESTAMPTZ type", setup=("CREATE TABLE compat (id INTEGER PRIMARY KEY, happened TIMESTAMPTZ)",), statements=("INSERT INTO compat VALUES (1, '2026-10-22T12:00:00Z')", "SELECT happened FROM compat")),
    Case("jsonb", "JSONB type and operators", setup=("CREATE TABLE compat (id INTEGER PRIMARY KEY, payload JSONB)",), statements=("INSERT INTO compat VALUES (1, '{\"kind\":\"event\"}')", "SELECT payload ->> 'kind' FROM compat")),
    Case("null_ascending", "default NULLS LAST for ASC", statements=("SELECT label FROM compat ORDER BY label ASC",)),
    Case("null_descending", "default NULLS FIRST for DESC", statements=("SELECT label FROM compat ORDER BY label DESC",)),
    Case("explicit_null_order", "NULLS FIRST syntax", statements=("SELECT label FROM compat ORDER BY label ASC NULLS FIRST",)),
    Case("aggregate", "COUNT and SUM aggregates", statements=("SELECT COUNT(*), SUM(id) FROM compat",)),
    Case("group_by", "GROUP BY aggregation", statements=("SELECT flag, COUNT(*) FROM compat GROUP BY flag ORDER BY flag",)),
    Case("join", "equi-join", setup=BASE + ("CREATE TABLE aux (id INTEGER PRIMARY KEY, label TEXT)", "INSERT INTO aux VALUES (1, 'joined')"), statements=("SELECT compat.label, aux.label FROM compat JOIN aux ON compat.id = aux.id",)),
    Case("cte", "common table expressions", statements=("WITH selected AS (SELECT label FROM compat WHERE id = 1) SELECT label FROM selected",)),
    Case("or_predicate", "OR predicates", statements=("SELECT label FROM compat WHERE id = 1 OR id = 3 ORDER BY id",)),
    Case("distinct", "DISTINCT", statements=("SELECT DISTINCT flag FROM compat ORDER BY flag",)),
    Case("returning", "INSERT RETURNING", statements=("INSERT INTO compat VALUES (4, FALSE, 'four') RETURNING label",)),
    Case("upsert", "ON CONFLICT", statements=("INSERT INTO compat VALUES (1, FALSE, 'upsert') ON CONFLICT (id) DO UPDATE SET label = EXCLUDED.label RETURNING label",)),
    Case("defaults", "DEFAULT values", setup=("CREATE TABLE compat (id INTEGER PRIMARY KEY, label TEXT DEFAULT 'default')",), statements=("INSERT INTO compat (id) VALUES (1)", "SELECT label FROM compat")),
    Case("identity", "identity columns", setup=("CREATE TABLE compat (id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY, label TEXT)",), statements=("INSERT INTO compat (label) VALUES ('generated') RETURNING id",)),
    Case("pg_type", "pg_catalog type discovery", setup=(), statements=("SELECT oid, typname FROM pg_catalog.pg_type WHERE typname = 'int4'",)),
    Case("information_schema", "information_schema discovery", statements=("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'compat' ORDER BY table_name",)),
    Case("read_your_writes", "transaction visibility", statements=("BEGIN", "UPDATE compat SET label = 'private' WHERE id = 1", "SELECT label FROM compat WHERE id = 1", "ROLLBACK", "SELECT label FROM compat WHERE id = 1")),
    Case("failed_transaction", "failed transaction SQLSTATE 25P02", operation="failed_transaction"),
    Case("savepoint", "SAVEPOINT and ROLLBACK TO", statements=("BEGIN", "SAVEPOINT item", "UPDATE compat SET label = 'temporary' WHERE id = 1", "ROLLBACK TO SAVEPOINT item", "SELECT label FROM compat WHERE id = 1", "COMMIT")),
    Case("copy", "COPY FROM STDIN", operation="copy"),
    Case("prepared", "extended query parameters", operation="prepared"),
    Case("binary", "binary result formats", operation="binary"),
    Case("read_committed", "default READ COMMITTED statement snapshots", operation="read_committed"),
)


def docker(*arguments, env=None):
    completed = subprocess.run(["docker", *arguments], check=True, capture_output=True, text=True, env=env, timeout=90)
    return completed.stdout.strip()


@contextmanager
def local_postgres(binary_directory, psycopg, work_directory):
    """Own an isolated native cluster; preserve its files and stop only our PID.

    Loopback trust matches the candidate's --insecure-local benchmark mode.
    Never connect to or reconfigure an existing PostgreSQL installation.
    """
    windows = os.name == "nt"
    if not windows and (os.name != "posix" or os.geteuid() == 0):
        raise RuntimeError("--postgres-bin requires Windows or a non-root POSIX user")
    binary_directory = Path(binary_directory).resolve()
    suffix = ".exe" if windows else ""
    initdb = binary_directory / ("initdb" + suffix)
    postgres = binary_directory / ("postgres" + suffix)
    pg_ctl = binary_directory / ("pg_ctl" + suffix)
    directory = Path(work_directory).resolve() / ("postgres-" + uuid.uuid4().hex)
    directory.mkdir(parents=True)
    data = directory / "data"
    subprocess.run([str(initdb), "-D", str(data), "-U", "ramsql",
                    "--auth=trust", "--encoding=UTF8", "--locale=C"],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    process = None
    connection = dict(host="127.0.0.1", port=port, user="ramsql", dbname="postgres", password="",
                      sslmode="disable", connect_timeout=3, autocommit=True,
                      application_name="ramsql-postgres-compat", options="-c statement_timeout=4000 -c TimeZone=UTC")
    server_log = directory / "server.log"
    settings = ["-c", "listen_addresses=127.0.0.1", "-c", f"port={port}",
                "-c", "unix_socket_directories=", "-c", "fsync=on",
                "-c", "synchronous_commit=on", "-c", "full_page_writes=on",
                "-c", "TimeZone=UTC"]
    with (directory / "control.log" if windows else server_log).open("wb") as log:
        try:
            if windows:
                # pg_ctl provides fast shutdown on Windows and owns only this new data directory.
                # File-backed output keeps the detached server from inheriting a subprocess pipe.
                subprocess.run([str(pg_ctl), "start", "-w", "-t", "30", "-D", str(data),
                                "-l", str(server_log), "-o", subprocess.list2cmdline(settings)],
                               stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW,
                               timeout=35, check=True)
            else:
                process = subprocess.Popen([str(postgres), "-D", str(data), *settings], stdout=log, stderr=log)
            deadline = time.monotonic() + 30
            while True:
                if process is not None and process.poll() is not None:
                    raise RuntimeError("owned PostgreSQL exited; see " + str(server_log))
                try:
                    with psycopg.connect(**connection) as reference:
                        reference.execute("CREATE DATABASE ramsql")
                        version = reference.execute("SELECT version()").fetchone()[0]
                        version_number = reference.execute("SHOW server_version_num").fetchone()[0]
                    break
                except psycopg.OperationalError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError("owned PostgreSQL startup timed out") from None
                    time.sleep(0.1)
            connection["dbname"] = "ramsql"
            yield connection, {"deployment": "owned native process", "server_version": version,
                               "server_version_num": version_number, "data_path": str(data),
                               "postgres_binary": str(postgres),
                               "postgres_sha256": hashlib.sha256(postgres.read_bytes()).hexdigest(),
                               "authentication": "loopback trust, isolated benchmark cluster"}
        finally:
            if windows and (data / "postmaster.pid").is_file():
                subprocess.run([str(pg_ctl), "stop", "-m", "fast", "-w", "-t", "30", "-D", str(data)],
                               stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW,
                               timeout=35, check=True)
            elif process is not None and process.poll() is None:
                process.send_signal(__import__("signal").SIGINT)  # PostgreSQL fast shutdown
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


@contextmanager
def native_postgres(image, psycopg, *, binary_directory=None, work_directory=None):
    if binary_directory is not None:
        with local_postgres(binary_directory, psycopg, work_directory) as reference:
            yield reference
        return
    info = json.loads(docker("image", "inspect", image))[0]
    name = "ramsql-pg-compat-" + uuid.uuid4().hex[:12]
    password = secrets.token_urlsafe(32)
    environment = os.environ.copy()
    environment["POSTGRES_PASSWORD"] = password
    container = None
    try:
        # Pass only the environment variable NAME on the command line, so the
        # generated password never appears in process arguments or the report.
        container = docker(
            # Keep the owned container across SIGKILL/start crash tests. The
            # finally block always removes this exact ID and its volume.
            "run", "--detach", "--name", name,
            "--publish", "127.0.0.1::5432",
            "--env", "POSTGRES_PASSWORD", "--env", "POSTGRES_USER=ramsql",
            "--env", "POSTGRES_DB=ramsql",
            "--env", "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            info["Id"], env=environment,
        )
        endpoint = docker("port", container, "5432/tcp")
        port = int(endpoint.rsplit(":", 1)[1])
        connection = dict(host="127.0.0.1", port=port, user="ramsql", dbname="ramsql", password=password,
                          sslmode="disable", connect_timeout=3, autocommit=True,
                          application_name="ramsql-postgres-compat", options="-c statement_timeout=4000 -c TimeZone=UTC")
        deadline = time.monotonic() + 40
        while True:
            try:
                with psycopg.connect(**connection) as reference:
                    version = reference.execute("SELECT version()").fetchone()[0]
                    version_number = reference.execute("SHOW server_version_num").fetchone()[0]
                break
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("native PostgreSQL did not become ready within 40 seconds") from None
                time.sleep(0.15)
        metadata = {"image_requested": image, "image_id": info["Id"], "image_digests": info.get("RepoDigests", []),
                    "container_id": container,
                    "platform": info["Os"] + "/" + info["Architecture"],
                    "server_version": version, "server_version_num": version_number}
        yield connection, metadata
    finally:
        environment.pop("POSTGRES_PASSWORD", None)
        if container is not None:
            # This exact ID came from the owned `docker run`, never enumeration.
            subprocess.run(["docker", "rm", "--force", "--volumes", container], capture_output=True, text=True, timeout=30)


def restart_native(connection, metadata, psycopg):
    """Crash-restart the owned Docker reference (SIGKILL, no shutdown checkpoint).

    Only the container ID created by native_postgres is restarted; the published
    loopback port may change, so the caller's connection dict is updated in place.
    """
    container = metadata.get("container_id")
    if container is None:
        raise RuntimeError("reference restart requires the Docker reference")
    # restart --time 0 still sends the image's stop signal first. A small
    # cluster can finish a shutdown checkpoint before Docker kills it, which
    # makes sequence log-ahead tests nondeterministically test clean shutdown.
    # Kill without a preceding stop signal, then start only our recorded ID.
    docker("kill", "--signal=KILL", container)
    docker("start", container)
    connection["port"] = int(docker("port", container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
    deadline = time.monotonic() + 40
    while True:
        try:
            with psycopg.connect(**connection) as reference:
                reference.execute("SELECT 1")
            return
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise RuntimeError("native PostgreSQL did not recover within 40 seconds") from None
            time.sleep(0.15)


def reference_timezone_dir(image):
    """The reference image's zoneinfo copied by tools/fetch_tzdata.py (fetched
    on first use from the local image; never pulled), or None when Docker or
    the image is unavailable. Both engines then use the same tzdata, and the
    Python client resolves the same zones (PYTHONTZPATH)."""
    try:
        from fetch_tzdata import fetch
        directory = fetch(image)
    except Exception as error:  # noqa: BLE001 - reported, the run continues
        print("note: no reference tzdata (" + str(error) + "); RAMSQL runs without --timezone-dir", file=sys.stderr)
        return None
    os.environ.setdefault("PYTHONTZPATH", str(directory))
    return directory


@contextmanager
def candidate_mode(work_directory, *, durable=False, scram=False, timezone_dir=None):
    """Yield running_ramsql keyword arguments and report metadata for a gate mode.

    --durable owns a fresh WAL under a unique directory in --work-dir instead of
    --memory; the first start creates it with --create-data. --scram derives a verifier exactly like tools/test_auth.py and
    connects with the generated password instead of --insecure-local. The
    owned directory (WAL and verifier) is removed on exit.
    """
    from test_auth import make_verifier

    directory = Path(work_directory).resolve() / ("ramsql-" + uuid.uuid4().hex)
    arguments = {}
    if timezone_dir is not None:
        arguments["extra_arguments"] = ("--timezone-dir", str(timezone_dir))
    try:
        if durable or scram:
            directory.mkdir(parents=True)
        if durable:
            arguments["data_path"] = directory / "database.wal"
            arguments["create_data"] = True
        if scram:
            password = secrets.token_urlsafe(32)
            verifier = directory / "ramsql.verifier"
            verifier.write_bytes(make_verifier(password.encode(), secrets.token_bytes(32)) + b"\n")
            verifier.chmod(0o600)
            arguments["auth"] = ("ramsql", verifier, password)
        yield arguments, {"durable": durable, "scram": scram,
                          "storage": "durable WAL" if durable else "memory",
                          "authentication": "SCRAM-SHA-256" if scram else "insecure-local",
                          "timezone_dir": str(timezone_dir) if timezone_dir is not None else None}
    finally:
        if directory.exists():
            __import__("shutil").rmtree(directory, ignore_errors=True)


@contextmanager
def running_ramsql(binary, legacy_cli=False, extra_arguments=(), *, data_path=None, create_data=False, auth=None, auth_list=None, startup_timeout=20):
    from postgres_profile import options as postgres_profile_options
    command = [str(binary), "--serve", "--port", "0"]
    if not legacy_cli:
        command += postgres_profile_options()
    if data_path is not None:
        command += ["--data", str(data_path)] + (["--create-data"] if create_data else [])
    elif not legacy_cli:
        command += ["--memory"]
    if auth is not None and auth_list is not None:
        raise ValueError("Specify only one authentication mode")
    user, password = "ramsql", ""
    if auth_list is not None:
        credentials, user, password = auth_list
        command += ["--auth-credentials-file", str(credentials)]
    elif auth is not None:
        user, verifier, password = auth
        command += ["--auth-user", user, "--auth-verifier-file", str(verifier)]
    elif data_path is not None or not legacy_cli:
        command += ["--insecure-local"]
    command += extra_arguments
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    output = queue.Queue()
    errors = deque(maxlen=30)

    def read_output():
        for line in process.stdout:
            output.put(line)
        output.put(None)

    def read_errors():
        for line in process.stderr:
            errors.append(line.rstrip())

    output_reader = threading.Thread(target=read_output, daemon=True)
    error_reader = threading.Thread(target=read_errors, daemon=True)
    output_reader.start()
    error_reader.start()
    try:
        deadline = time.monotonic() + startup_timeout
        port = None
        while port is None:
            try:
                line = output.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"RAMSQL startup/recovery exceeded {startup_timeout}s: " + "; ".join(errors.copy())) from None
            if line is None:
                drain_timeout = max(0, min(1, deadline - time.monotonic()))
                try:
                    exit_code = process.wait(timeout=drain_timeout)
                except subprocess.TimeoutExpired:
                    raise RuntimeError("RAMSQL closed stdout before startup: " + "; ".join(errors.copy())) from None
                # stdout EOF and the final stderr line arrive on separate threads.
                error_reader.join(timeout=drain_timeout)
                raise RuntimeError(f"RAMSQL exited before startup (status {exit_code}): " + "; ".join(errors.copy()))
            match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\s*", line)
            if match:
                port = int(match[1])
            elif time.monotonic() >= deadline:
                raise RuntimeError("RAMSQL did not report a PostgreSQL loopback port")
        yield dict(host="127.0.0.1", port=port, user=user, dbname="ramsql", password=password,
                   sslmode="disable", connect_timeout=3, autocommit=True,
                   application_name="ramsql-postgres-compat", options="-c statement_timeout=4000")
        if process.poll() is not None:
            error_reader.join(timeout=1)
            raise RuntimeError("RAMSQL exited during differential probes: " + "; ".join(errors.copy()))
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for thread, pipe in ((output_reader, process.stdout), (error_reader, process.stderr)):
            thread.join(timeout=1)
            if not thread.is_alive():
                pipe.close()


def json_value(value):
    if isinstance(value, float) and value != value:
        # NaN never equals itself; compare its spelling instead.
        return "NaN"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime) and value.tzinfo is not None:
        return {"datetime": value.isoformat(), "utcoffset": str(value.utcoffset()), "tzinfo": str(value.tzinfo)}
    if isinstance(value, (tuple, list)):
        return [json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"hex": bytes(value).hex()}
    return str(value)


def error_result(error):
    return {"sqlstate": getattr(error, "sqlstate", None) or "CLIENT_ERROR",
            "error_class": type(error).__name__, "message": str(error).splitlines()[0]}


def execute(connection, statement, params=None, *, binary=False, prepare=None):
    try:
        with connection.cursor(binary=binary) as cursor:
            cursor.execute(statement, params, prepare=prepare)
            columns = [{"name": column.name, "oid": column.type_code} for column in (cursor.description or ())]
            rows = json_value(cursor.fetchall()) if cursor.description else []
            return {"sqlstate": "00000", "columns": columns, "rows": rows,
                    "rowcount": cursor.rowcount, "status": cursor.statusmessage}
    except Exception as error:
        return error_result(error)


def cleanup(connection):
    # Use syntax supported by both engines; optional IF EXISTS is itself a
    # separate compatibility feature. These tables belong only to this harness.
    execute(connection, "ROLLBACK")
    for name in ("aux", "compat"):
        execute(connection, "DROP TABLE " + name)


def run_case(psycopg, connection_arguments, case):
    events = []
    with psycopg.connect(**connection_arguments) as connection:
        cleanup(connection)
        try:
            for index, statement in enumerate(case.setup):
                outcome = execute(connection, statement)
                if outcome["sqlstate"] != "00000":
                    return {"stage": "setup", "index": index, "sql": statement, "outcome": outcome}
            if case.operation == "sql":
                for statement in case.statements:
                    outcome = execute(connection, statement)
                    events.append({"sql": statement, "outcome": outcome})
                    if outcome["sqlstate"] != "00000":
                        break
            elif case.operation == "failed_transaction":
                for statement in ("BEGIN", "SELECT missing FROM compat", "SELECT label FROM compat", "ROLLBACK"):
                    events.append({"sql": statement, "outcome": execute(connection, statement)})
            elif case.operation == "copy":
                try:
                    with connection.cursor() as cursor:
                        with cursor.copy("COPY compat (id, label) FROM STDIN") as copier:
                            copier.write_row((4, "copied"))
                    outcome = execute(connection, "SELECT label FROM compat WHERE id = 4")
                except Exception as error:
                    outcome = error_result(error)
                events.append({"sql": "COPY compat (id, label) FROM STDIN", "outcome": outcome})
            elif case.operation in ("prepared", "binary"):
                for identity in (1, 3):
                    statement = "SELECT flag, label FROM compat WHERE id = %s"
                    outcome = execute(connection, statement, (identity,), binary=case.operation == "binary", prepare=True)
                    events.append({"sql": statement, "parameters": [identity], "outcome": outcome})
                    if outcome["sqlstate"] != "00000":
                        break
            elif case.operation == "read_committed":
                # The selected column is TEXT on both sides, so this isolates
                # visibility and progress rather than the separate INTEGER OID gap.
                with psycopg.connect(**connection_arguments) as writer:
                    for actor, statement in (
                        (connection, "BEGIN"),
                        (connection, "SELECT label FROM compat WHERE id = 1"),
                        (writer, "UPDATE compat SET label = 'visible' WHERE id = 1"),
                        (connection, "SELECT label FROM compat WHERE id = 1"),
                        (connection, "COMMIT"),
                    ):
                        events.append({"sql": statement, "actor": "writer" if actor is writer else "reader",
                                       "outcome": execute(actor, statement)})
            else:
                raise ValueError("unknown probe operation " + case.operation)
            return {"stage": "statements", "events": events}
        finally:
            cleanup(connection)


def differences(native, candidate, path=""):
    # Error text and exception classes are vendor-specific; callers rely on the
    # SQLSTATE. Success compares row values, OIDs, column names and command tags.
    if isinstance(native, dict) and isinstance(candidate, dict):
        if "stage" in native and "stage" in candidate and native["stage"] != candidate["stage"]:
            result = [{"path": path + "/stage", "postgres": native["stage"], "ramsql": candidate["stage"]}]
            for side, value in (("postgres", native), ("ramsql", candidate)):
                if value["stage"] == "setup":
                    result.append({"path": path + "/" + side + "/setup", "sql": value["sql"],
                                   "sqlstate": value["outcome"]["sqlstate"]})
            return result
        if "sqlstate" in native and "sqlstate" in candidate:
            if native["sqlstate"] != candidate["sqlstate"]:
                return [{"path": path + "/sqlstate", "postgres": native["sqlstate"], "ramsql": candidate["sqlstate"]}]
            if native["sqlstate"] != "00000":
                return []
        result = []
        for key in sorted(set(native) | set(candidate)):
            if key in ("error_class", "message"):
                continue
            result += differences(native.get(key), candidate.get(key), path + "/" + key)
        return result
    if isinstance(native, list) and isinstance(candidate, list):
        result = []
        if len(native) != len(candidate):
            result.append({"path": path + "/length", "postgres": len(native), "ramsql": len(candidate)})
        for index, (left, right) in enumerate(zip(native, candidate)):
            result += differences(left, right, path + "/" + str(index))
        return result
    if type(native) is not type(candidate) or native != candidate:
        return [{"path": path, "postgres": native, "ramsql": candidate}]
    return []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--image", default="postgres:18-alpine", help="locally available immutable reference image (no automatic pull)")
    parser.add_argument("--postgres-bin", type=Path, help="use an owned isolated native PostgreSQL installation instead of Docker")
    parser.add_argument("--work-dir", type=Path, default=ROOT / ".sig-cache" / "postgres-compat")
    parser.add_argument("--report", type=Path, default=ROOT / "compatibility" / "postgres-report.json")
    parser.add_argument("--legacy-cli", action="store_true", help="run a pre-secure-default 0.2 binary for baseline discovery")
    parser.add_argument("--ramsql-arg", action="append", default=[], help="extra RAMSQL argument; use --ramsql-arg=--flag")
    parser.add_argument("--durable", action="store_true", help="run RAMSQL on a fresh durable WAL under --work-dir instead of --memory")
    parser.add_argument("--scram", action="store_true", help="run RAMSQL with a generated SCRAM-SHA-256 verifier instead of --insecure-local")
    args = parser.parse_args()
    if args.legacy_cli and (args.durable or args.scram):
        parser.error("--legacy-cli cannot be combined with --durable or --scram")
    timezone_dir = None if (args.legacy_cli or args.postgres_bin) else reference_timezone_dir(args.image)
    import psycopg

    started = datetime.now(timezone.utc).isoformat()
    binary = args.binary.resolve()
    hasher = hashlib.sha256()
    with binary.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    report = {"schema": 1, "started_utc": started, "scope": "finite differential compatibility gate; passing does not establish full PostgreSQL parity",
              "ramsql_binary": str(binary), "ramsql_sha256": hasher.hexdigest(),
              "ramsql_legacy_cli": args.legacy_cli,
              "client": {"name": "psycopg", "version": psycopg.__version__}, "probes": []}
    try:
        with native_postgres(args.image, psycopg, binary_directory=args.postgres_bin, work_directory=args.work_dir) as (native, metadata), \
                candidate_mode(args.work_dir, durable=args.durable, scram=args.scram, timezone_dir=timezone_dir) as (mode_arguments, mode):
            report["reference"] = metadata
            report["mode"] = mode
            report["reference_image"] = {"id": metadata.get("image_id"), "repo_digests": metadata.get("image_digests")}
            extra = list(args.ramsql_arg) + list(mode_arguments.pop("extra_arguments", ()))
            with running_ramsql(args.binary.resolve(), args.legacy_cli, extra, **mode_arguments) as candidate:
                for case in CASES:
                    reference_result = run_case(psycopg, native, case)
                    candidate_result = run_case(psycopg, candidate, case)
                    gaps = differences(reference_result, candidate_result)
                    report["probes"].append({"name": case.name, "feature": case.feature,
                                             "match": not gaps, "differences": gaps,
                                             "postgres": reference_result, "ramsql": candidate_result})
                    print(("PASS" if not gaps else "GAP ") + " " + case.name + ("" if not gaps else ": " + gaps[0]["path"]))
        mismatching = sum(not probe["match"] for probe in report["probes"])
        report["summary"] = {"probes": len(report["probes"]), "matching": len(report["probes"]) - mismatching,
                             "mismatching": mismatching, "drop_in_gate_passed": mismatching == 0}
        result = 1 if mismatching else 0
    except Exception as error:
        report["harness_error"] = {"class": type(error).__name__, "message": str(error)}
        report["summary"] = {"probes": len(report["probes"]), "drop_in_gate_passed": False, "incomplete": True}
        print("HARNESS ERROR: " + type(error).__name__ + ": " + str(error), file=sys.stderr)
        result = 2
    report["finished_utc"] = datetime.now(timezone.utc).isoformat()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], sort_keys=True))
    print("Report: " + str(args.report.resolve()))
    return result


if __name__ == "__main__":
    raise SystemExit(main())
