"""Unmodified MySQL drivers and object mappers against RAMSQL's MySQL port.

  python tools/test_mysql_clients.py --binary PATH [--report FILE] [--only NAME]

Drivers: PyMySQL, mysql-connector-python (pure and C), mysqlclient
(libmysqlclient), Connector/J, mysql2, go-sql-driver, MySqlConnector,
SQLAlchemy and Django, and a raw-socket client for what no driver sends.
Each one runs its own program and reports named observations. They are
compared with fixed expectations, and with a real MySQL when one is given:
whatever the server under test answers must be what MySQL answers.

Environment (tools/run_dialect_tests.py, tools/install_client_drivers.py):
  RAMSQL_REQUIRE_CLIENTS=1  a missing driver, runtime or reference is a failure
  RAMSQL_CLIENTS_JAVA, _NODE, _GO, _DOTNET  where those drivers are
  RAMSQL_MYSQL_REFERENCE    mysql://user:password@host:port, a real MySQL 8
A driver that is not there is reported as skipped, never as passed.

What the drivers and object mappers send by themselves, before and between a
program's own statements (all of it must be answered for real, so the
programs below only pass when it is):
  PyMySQL           SET NAMES utf8mb4; SET AUTOCOMMIT = 0|1; COM_INIT_DB,
                    COM_PING, COM_PROCESS_KILL
  mysql-connector   SET NAMES 'utf8mb4' COLLATE 'utf8mb4_0900_ai_ci';
                    SET @@session.autocommit = ON|OFF; SET @@session.time_zone,
                    sql_mode; COM_STMT_*, COM_RESET_CONNECTION, COM_CHANGE_USER
  mysqlclient       SET NAMES utf8mb4; SET autocommit=0|1; SHOW WARNINGS;
                    COM_STATISTICS, COM_SET_OPTION
  Connector/J       SELECT @@session.auto_increment_increment AS
                    auto_increment_increment, @@character_set_client AS ...,
                    ... @@transaction_isolation AS transaction_isolation,
                    @@wait_timeout AS wait_timeout (19 variables in one list);
                    SET character_set_results = NULL; SET autocommit=0|1;
                    SET SESSION TRANSACTION ISOLATION LEVEL ...;
                    SELECT @@session.transaction_isolation; SHOW WARNINGS;
                    COM_STMT_FETCH, COM_STMT_SEND_LONG_DATA
  mysql2            nothing at connect (character set and flags are in the
                    handshake); START TRANSACTION, COMMIT, ROLLBACK;
                    COM_CHANGE_USER for a pool with resetOnRelease
  go-sql-driver     SELECT @@max_allowed_packet; SET NAMES with a charset
                    parameter; SET TRANSACTION ISOLATION LEVEL ...;
                    START TRANSACTION
  MySqlConnector    SET NAMES utf8mb4; COM_RESET_CONNECTION for its pool;
                    set session transaction isolation level ...;
                    start transaction; KILL QUERY id for Cancel
  SQLAlchemy        SELECT VERSION(); SELECT DATABASE(); SELECT
                    @@transaction_isolation; SELECT @@sql_mode; SELECT
                    @@lower_case_table_names; DESCRIBE / SHOW CREATE TABLE and
                    SHOW FULL TABLES to reflect
  Django            SELECT VERSION(), @@sql_mode, @@default_storage_engine,
                    @@sql_auto_is_null, @@lower_case_table_names,
                    CONVERT_TZ('2001-01-01 01:00:00', 'UTC', 'UTC') IS NOT NULL;
                    SET SQL_AUTO_IS_NULL = 0; SET SESSION TRANSACTION ISOLATION
                    LEVEL READ COMMITTED; SAVEPOINT; SHOW FULL TABLES;
                    information_schema.columns and .statistics
  Laravel (PDO)     use `db`; SET NAMES 'utf8mb4' COLLATE 'utf8mb4_unicode_ci',
                    SESSION sql_mode='...'; SET SESSION TRANSACTION ISOLATION
                    LEVEL ...; set names 'utf8mb4' collate ...; select
                    version(). Its driver, mysqlnd, is not among the installed
                    ones: laravel() replays the statements over PyMySQL.
The SQL itself (types, functions, information_schema) is
tools/test_mysql_dialect.py's subject; here it is only what a driver needs.
"""
import argparse
from contextlib import contextmanager
import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = Path(__file__).resolve().parent / "clients" / "mysql"
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
ROWS = 500
WORDS = 120  # bytes of each text: inline in every build (-Dtext-bytes is 128 or more)


class Missing(Exception):
    """A driver, its runtime or the reference server is not installed."""


class Target:
    def __init__(self, name, host, port, user, password, database):
        self.name, self.host, self.port = name, host, port
        self.user, self.password, self.database = user, password, database

    @property
    def arguments(self):
        return [self.host, str(self.port), self.user, self.password, self.database]

    @property
    def ramsql(self):
        return self.name == "ramsql"


class Seen(dict):
    """Observations by name."""

    def see(self, name, value):
        assert name not in self, name
        self[name] = value if isinstance(value, str) else repr(value)


def check(ok, message):
    if not ok:
        raise AssertionError(message)


@contextmanager
def server(binary):
    process = subprocess.Popen([str(binary), "--serve", "--memory", "--insecure-local", "--port", "0", "--mysql-port", "0",
                                "--workers", "2"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines, errors = queue.Queue(), []
    threading.Thread(target=lambda: [lines.put(line) for line in process.stdout], daemon=True).start()
    threading.Thread(target=lambda: [errors.append(line) for line in process.stderr], daemon=True).start()
    try:
        ports = {}
        while "mysql" not in ports:
            try:
                match = re.match(r"RAMSQL (\w+) 127\.0\.0\.1:(\d+)", lines.get(timeout=30))
            except queue.Empty:
                raise RuntimeError("RAMSQL did not start: " + "".join(errors)) from None
            if match:
                ports[match[1]] = int(match[2])
        yield Target("ramsql", "127.0.0.1", ports["mysql"], "app", "", "ramsql")
        check(process.poll() is None, "the server ended during the tests: " + "".join(errors))
        broken = [line for line in errors if re.match(r"^\S+ (?:ERROR|FATAL) ", line)]
        check(not broken, "the server logged errors: " + "".join(broken))
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


@contextmanager
def reference(url):
    """A database of our own on the real MySQL."""
    import pymysql
    parts = urlsplit(url)
    user, password = unquote(parts.username), unquote(parts.password or "")
    database = "ramsql_clients_" + secrets.token_hex(4)
    options = dict(host=parts.hostname, port=parts.port or 3306, user=user, password=password, autocommit=True)
    with pymysql.connect(**options) as db, db.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {database} CHARACTER SET utf8mb4")
    try:
        yield Target("reference", options["host"], options["port"], user, password, database)
    finally:
        with pymysql.connect(**options) as db, db.cursor() as cursor:
            cursor.execute(f"DROP DATABASE {database}")


def prepare(target):
    """The table every program reads: ids 1 to ROWS."""
    with pymysql_connect(target) as db, db.cursor() as cursor:
        cursor.execute("CREATE TABLE client_rows (id INT PRIMARY KEY, words VARCHAR(200))")
        for start in range(1, ROWS + 1, 100):
            cursor.executemany("INSERT INTO client_rows (id, words) VALUES (%s, %s)",
                               [(index, "w" * WORDS) for index in range(start, start + 100)])


# ---------------------------------------------------------------- PyMySQL

def pymysql_connect(target, **extra):
    import pymysql
    return pymysql.connect(host=target.host, port=target.port, user=target.user, password=target.password, database=target.database,
                           connect_timeout=10, read_timeout=60, **({"autocommit": True, "charset": "utf8mb4"} | extra))


def error_of(cursor, text, arguments=None):
    """The error number of a refused statement (PyMySQL drops the SQLSTATE)."""
    import pymysql
    try:
        cursor.execute(text, arguments)
    except pymysql.err.MySQLError as error:
        return error.args[0]
    return None


def pymysql_program(target, seen):
    import pymysql
    from pymysql.constants import CLIENT
    db = pymysql_connect(target)
    with db.cursor() as cursor:
        cursor.execute("SELECT VERSION()")
        seen.see("major version", cursor.fetchone()[0].split(".")[0])
        cursor.execute("CREATE TABLE py_items (id INT AUTO_INCREMENT PRIMARY KEY, email VARCHAR(40) NOT NULL UNIQUE, price DECIMAL(10,2),"
                       " big BIGINT, ratio DOUBLE, born DATE, seen DATETIME(6), clock TIME, words TEXT, raw_bytes BLOB, small SMALLINT, flag BOOLEAN)")
        seen.see("insert", (cursor.execute("INSERT INTO py_items (email, price) VALUES (%s, %s), (%s, %s)", ("a@b", Decimal("1.5"), "c@d", 2)), cursor.lastrowid))
        row = ("it's \\ \"\u05e9\" %", Decimal("12.34"), -2**63, -0.25, datetime.date(2024, 2, 29),
               datetime.datetime(2024, 2, 29, 13, 14, 15, 123456), datetime.timedelta(hours=1, minutes=2, seconds=3), "long\nwords", b"\0\xff'\\", -5, True)
        cursor.execute("INSERT INTO py_items (email, price, big, ratio, born, seen, clock, words, raw_bytes, small, flag) VALUES (" + ", ".join(["%s"] * 11) + ")", row)
        seen.see("lastrowid", cursor.lastrowid)
        cursor.execute("SELECT email, price, big, ratio, born, seen, clock, words, raw_bytes, small, flag FROM py_items WHERE id = %s", (3,))
        seen.see("types", [column[1] for column in cursor.description])
        seen.see("row", cursor.fetchone())
        cursor.execute("SELECT i.id, i.email AS mail, i.price FROM py_items i WHERE i.id = 0")
        seen.see("columns", [(f.name, f.org_name, f.table_name, f.org_table, f.flags & (1 | 2 | 512)) for f in cursor._result.fields])
        # Changed rows, not matched ones, without CLIENT_FOUND_ROWS.
        seen.see("changed", cursor.execute("UPDATE py_items SET price = 2"))
        for name, text in (("syntax", "SELEC 1"), ("table", "SELECT * FROM py_missing"), ("column", "SELECT missing FROM py_items"),
                           ("duplicate", "INSERT INTO py_items (email) VALUES ('a@b')"), ("null", "INSERT INTO py_items (email) VALUES (NULL)"),
                           ("too long", "INSERT INTO py_items (email) VALUES ('" + "x" * 41 + "')"), ("exists", "CREATE TABLE py_items (id INT)"),
                           ("empty", "/* nothing */"), ("two statements", "SELECT 1; SELECT 2")):
            seen.see(name, error_of(cursor, text))
        cursor.execute("SELECT COUNT(*) FROM py_items")
        seen.see("count", cursor.fetchone())
    db.select_db(target.database)
    db.ping(reconnect=False)
    try:
        db.select_db("no_such_database_here")
    except pymysql.err.MySQLError as error:
        seen.see("unknown database", error.args[0])
    with pymysql_connect(target, client_flag=CLIENT.FOUND_ROWS | CLIENT.MULTI_STATEMENTS) as found, found.cursor() as cursor:
        seen.see("matched", cursor.execute("UPDATE py_items SET price = 2"))
        cursor.execute("SELECT 1; UPDATE py_items SET price = 3 WHERE id = 1; SELECT ';', id FROM py_items WHERE id = 1;")
        results = [cursor.fetchall()]
        while cursor.nextset():
            results.append(cursor.fetchall() if cursor.description else cursor.rowcount)
        seen.see("several results", results)
    # Rows read one by one, more of them than any buffer holds.
    with pymysql_connect(target, cursorclass=pymysql.cursors.SSCursor) as streaming, streaming.cursor() as cursor:
        cursor.execute("SELECT a.id, b.words FROM client_rows a JOIN client_rows b ON b.id <= 40")
        total = count = 0
        for number, words in cursor:
            total += number
            count += 1
            check(len(words) == WORDS, "a streamed row is damaged")
        seen.see("streamed", (count, total))
        cursor.execute("SELECT 1")
        seen.see("after the stream", cursor.fetchall())
    # Text of a latin1 connection.
    with pymysql_connect(target, charset="latin1") as latin, latin.cursor() as cursor:
        cursor.execute("INSERT INTO py_items (email) VALUES (%s)", ("caf\xe9",))
        cursor.execute("SELECT email FROM py_items WHERE email LIKE 'caf%'")
        seen.see("latin1", cursor.fetchall())
    with db.cursor() as cursor:
        cursor.execute("SELECT email FROM py_items WHERE email LIKE 'caf%'")
        seen.see("latin1 as utf8mb4", cursor.fetchall())
    db.begin()
    with db.cursor() as cursor:
        cursor.execute("DELETE FROM py_items")
        db.rollback()
        cursor.execute("SELECT COUNT(*) FROM py_items")
        seen.see("after rollback", cursor.fetchone())
    pymysql_kill(target, db, seen)
    db.close()


def pymysql_kill(target, db, seen):
    import pymysql
    holder, waiter = pymysql_connect(target), pymysql_connect(target)
    seen.see("distinct ids", len({db.thread_id(), holder.thread_id(), waiter.thread_id()}))
    with waiter.cursor() as cursor:
        cursor.execute("SELECT CONNECTION_ID()")
        seen.see("connection id", cursor.fetchone()[0] == waiter.thread_id())
    holder.begin()
    with holder.cursor() as cursor:
        cursor.execute("UPDATE client_rows SET words = 'held' WHERE id = 1")
    outcome = []

    def wait():
        with waiter.cursor() as cursor:
            outcome.append(error_of(cursor, "UPDATE client_rows SET words = 'waited' WHERE id = 1"))
            cursor.execute("SELECT 'usable'")
            outcome.append(cursor.fetchone()[0])

    thread = threading.Thread(target=wait)
    thread.start()
    time.sleep(1)
    with db.cursor() as cursor:
        cursor.execute(f"KILL QUERY {waiter.thread_id()}")
        thread.join(timeout=20)
        check(not thread.is_alive(), "KILL QUERY did not end a waiting statement")
        seen.see("killed query", outcome)
        cursor.execute(f"KILL {holder.thread_id()}")
        seen.see("unknown id", error_of(cursor, "KILL 4000000000"))
        # The killed connection's row lock is gone with it.
        cursor.execute("UPDATE client_rows SET words = %s WHERE id = 1", ("w" * WORDS,))
    try:
        with holder.cursor() as cursor:
            cursor.execute("SELECT 1")
    except pymysql.err.MySQLError as error:
        seen.see("killed connection", error.args[0] in (2006, 2013))
    waiter.close()


PYMYSQL = {
    "major version": "8", "insert": "(2, 1)", "lastrowid": "3",
    "types": "[253, 246, 8, 5, 10, 12, 11, 252, 252, 2, 1]",
    "row": repr(("it's \\ \"\u05e9\" %", Decimal("12.34"), -2**63, -0.25, datetime.date(2024, 2, 29), datetime.datetime(2024, 2, 29, 13, 14, 15, 123456),
                 datetime.timedelta(hours=1, minutes=2, seconds=3), "long\nwords", b"\0\xff'\\", -5, 1)),
    "columns": "[('id', 'id', 'i', 'py_items', 515), ('mail', 'email', 'i', 'py_items', 1), ('price', 'price', 'i', 'py_items', 0)]",
    "changed": "2", "syntax": "1064", "table": "1146", "column": "1054", "duplicate": "1062", "null": "1048", "too long": "1406", "exists": "1050",
    "empty": "None", "two statements": "1064", "count": "(3,)", "unknown database": "1049", "matched": "3",
    "several results": "[((1,),), 1, ((';', 1),)]", "streamed": repr((ROWS * 40, ROWS * (ROWS + 1) // 2 * 40)), "after the stream": "[(1,)]",
    "latin1": "(('caf\xe9',),)", "latin1 as utf8mb4": "(('caf\xe9',),)", "after rollback": "(4,)", "distinct ids": "3", "connection id": "True",
    "killed query": "[1317, 'usable']", "unknown id": "1094", "killed connection": "True",
}


# ---------------------------------------------------------------- mysql-connector-python

def connector_program(target, seen, pure=True):
    import mysql.connector
    from mysql.connector.constants import ClientFlag, FieldFlag
    if not pure and not mysql.connector.HAVE_CEXT:
        raise Missing("mysql-connector-python has no C extension here")
    prefix = "conn_pure" if pure else "conn_c"
    options = dict(host=target.host, port=target.port, user=target.user, password=target.password, database=target.database,
                   use_pure=pure, connection_timeout=10, client_flags=[ClientFlag.FOUND_ROWS])
    db = mysql.connector.connect(**options)
    seen.see("autocommit", db.autocommit)
    db.autocommit = True
    cursor = db.cursor()
    cursor.execute(f"CREATE TABLE {prefix} (id INT AUTO_INCREMENT PRIMARY KEY, label VARCHAR(40) NOT NULL, price DECIMAL(10,2), seen DATETIME(6), raw_bytes BLOB)")
    cursor.close()
    # Binary prepared statements: prepared once, executed with new values.
    cursor = db.cursor(prepared=True)
    moment = datetime.datetime(2024, 2, 29, 13, 14, 15, 123456)
    for values in (("it's \\ \u05e9 ?", Decimal("12.34"), moment, b"\0\xff'\\"), ("nulls", None, None, None)):
        cursor.execute(f"INSERT INTO {prefix} (label, price, seen, raw_bytes) VALUES (?, ?, ?, ?)", values)
    seen.see("prepared insert", (cursor.rowcount, cursor.lastrowid))
    cursor.close()
    cursor = db.cursor(prepared=True)
    cursor.execute(f"SELECT id, label, price, seen FROM {prefix} WHERE id >= ? ORDER BY id", (1,))
    seen.see("prepared rows", cursor.fetchall())
    cursor.close()
    cursor = db.cursor()
    cursor.execute(f"SELECT id, label FROM {prefix}")
    seen.see("flags", [bool(column[7] & FieldFlag.PRI_KEY) for column in cursor.description])
    cursor.fetchall()
    try:
        cursor.execute("SELECT * FROM conn_missing")
    except mysql.connector.Error as error:
        seen.see("error", (error.errno, error.sqlstate))
    db.start_transaction()
    cursor.execute(f"DELETE FROM {prefix}")
    db.rollback()
    cursor.execute(f"SELECT COUNT(*) FROM {prefix}")
    seen.see("after rollback", cursor.fetchone())
    cursor.execute("SET @kept = 5")
    db.cmd_reset_connection()
    cursor.execute("SELECT @kept")
    seen.see("after reset", cursor.fetchone())
    seen.see("statistics", "Uptime" in db.cmd_statistics())
    db.cmd_change_user(target.user, target.password, target.database)
    cursor = db.cursor()
    cursor.execute("SELECT DATABASE()")
    seen.see("after change user", cursor.fetchone() == (target.database,))
    cursor.close()
    db.ping()
    db.close()


CONNECTOR = {
    "autocommit": "False", "prepared insert": "(1, 2)", "flags": "[True, False]", "error": "(1146, '42S02')", "after rollback": "(2,)",
    "prepared rows": repr([(1, "it's \\ \u05e9 ?", Decimal("12.34"), datetime.datetime(2024, 2, 29, 13, 14, 15, 123456)), (2, "nulls", None, None)]),
    "after reset": "(None,)", "statistics": "True", "after change user": "True",
}


# ---------------------------------------------------------------- mysqlclient (libmysqlclient)

def mysqlclient_program(target, seen):
    import MySQLdb
    import MySQLdb.cursors
    options = dict(host=target.host, port=target.port, user=target.user, password=target.password, database=target.database, charset="utf8mb4", connect_timeout=10)
    db = MySQLdb.connect(**options)
    db.autocommit(True)
    cursor = db.cursor()
    cursor.execute("CREATE TABLE c_items (id INT AUTO_INCREMENT PRIMARY KEY, label VARCHAR(40) NOT NULL, price DECIMAL(10,2), seen DATETIME(6), raw_bytes BLOB)")
    moment = datetime.datetime(2024, 2, 29, 13, 14, 15, 123456)
    seen.see("insert", (cursor.executemany("INSERT INTO c_items (label, price, seen, raw_bytes) VALUES (%s, %s, %s, %s)",
                                           [("it's \\ \u05e9 %", Decimal("12.34"), moment, b"\0\xff'\\"), ("nulls", None, None, None)]), db.insert_id()))
    cursor.execute("SELECT id, label, price, seen, raw_bytes FROM c_items ORDER BY id")
    seen.see("rows", cursor.fetchall())
    seen.see("not null", [column[6] for column in cursor.description])
    seen.see("changed", cursor.execute("UPDATE c_items SET price = 12.34"))
    seen.see("info", db.info())
    seen.see("escaped", db.escape_string(b"it's \\").decode())
    try:
        cursor.execute("INSERT INTO c_items (label) VALUES (NULL)")
    except MySQLdb.MySQLError as error:
        seen.see("error", error.args[0])
    seen.see("sqlstate", db.sqlstate())
    seen.see("warnings", [(level, code) for level, code, _ in db.show_warnings()])
    # mysqlclient opens multi-statements by default.
    cursor.execute("SELECT 1; SELECT 'two'")
    results = [cursor.fetchall()]
    while cursor.nextset():
        results.append(cursor.fetchall())
    seen.see("several results", results)
    seen.see("statistics", db.stat().startswith("Uptime"))
    seen.see("character set", db.character_set_name())
    db.ping()
    streaming = db.cursor(MySQLdb.cursors.SSCursor)
    streaming.execute("SELECT id FROM client_rows ORDER BY id")
    seen.see("streamed", sum(row[0] for row in streaming))
    streaming.close()
    victim = MySQLdb.connect(**options)
    db.kill(victim.thread_id())
    try:
        for _ in range(50):
            victim.query("SELECT 1")
            victim.store_result()
            time.sleep(0.1)
        seen.see("killed", False)
    except MySQLdb.MySQLError as error:
        seen.see("killed", error.args[0] in (2006, 2013, 4031))
    cursor.close()
    db.close()


MYSQLCLIENT = {
    "insert": "(2, 1)", "not null": "[0, 0, 1, 1, 1]", "changed": "1", "info": "Rows matched: 2  Changed: 1  Warnings: 0", "escaped": "it\\'s \\\\",
    "rows": repr(((1, "it's \\ \u05e9 %", Decimal("12.34"), datetime.datetime(2024, 2, 29, 13, 14, 15, 123456), b"\0\xff'\\"), (2, "nulls", None, None, None))),
    "error": "1048", "sqlstate": "23000", "warnings": "[('Error', 1048)]", "several results": "[((1,),), (('two',),)]", "statistics": "True",
    "character set": "utf8mb4", "streamed": str(ROWS * (ROWS + 1) // 2), "killed": "True",
}


# ---------------------------------------------------------------- programs in other languages

def executable(name):
    found = shutil.which(name)
    if found is None:
        raise Missing(f"{name} is not on PATH")
    return found


def location(name):
    value = os.environ.get("RAMSQL_CLIENTS_" + name)
    if not value:
        raise Missing(f"RAMSQL_CLIENTS_{name} is not set (tools/install_client_drivers.py)")
    return value


def program(seen, command, cwd=None, environment=None):
    """Runs a client program: one "name<TAB>value" line per observation."""
    done = subprocess.run(command, cwd=cwd, env=os.environ | {"PYTHONIOENCODING": "utf-8"} | (environment or {}), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8", timeout=600)
    for line in done.stdout.splitlines():
        name, tab, value = line.partition("\t")
        if tab:
            seen.see(name, value.rstrip())
    if done.returncode != 0:
        raise AssertionError(f"exit {done.returncode} after {list(seen)[-1:]}:\n{done.stderr[-4000:] or done.stdout[-4000:]}")


def java_program(target, seen):
    program(seen, [executable("java"), "-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-cp", location("JAVA"), str(PROGRAMS / "ClientTest.java"), *target.arguments])


def node_program(target, seen):
    program(seen, [executable("node"), str(PROGRAMS / "client_test.js"), *target.arguments], environment={"NODE_PATH": location("NODE")})


def go_program(target, seen):
    module = location("GO")
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "clients"
        shutil.copytree(module, copy)
        (copy / "mysqltest").mkdir()
        shutil.copy(PROGRAMS / "main.go", copy / "mysqltest" / "main.go")
        program(seen, [executable("go"), "run", "./mysqltest", *target.arguments], cwd=copy)


def dotnet_program(target, seen):
    project = location("DOTNET")
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "clients"
        shutil.copytree(project, copy)
        shutil.copy(PROGRAMS / "Program.cs", copy / "Program.cs")
        program(seen, [executable("dotnet"), "run", "--", *target.arguments], cwd=copy, environment={"DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"})


def django_program(target, seen):
    import django  # noqa: F401
    import MySQLdb  # noqa: F401
    program(seen, [sys.executable, str(PROGRAMS / "django_app.py"), *target.arguments])


JAVA = {
    "insert": "2", "generated": "1", "matched": "1", "row1": "1 a@b 1.50", "row2": "2 c@d null", "column1": re.compile(r"id id java_items INT 0 true .*"),
    "column2": re.compile(r"mail email java_items VARCHAR 0 false 40 0"), "column3": re.compile(r"price price java_items DECIMAL 1 false 10 2"),
    "syntax": "1064 42000", "table": "1146 42S02", "duplicate": "1062 23000", "second statement": "1064 42000", "parameters": "13", "prepared insert": "1",
    "kinds": "1|-5|-9223372036854775808|18446744073709551615|12.34|-0.25|2024-02-29|2024-02-29 13:14:15.123456|01:02:03|true|abc|[0, -1, 39, 92]|true",
    "nulls": "12", "streamed": "streamed", "cursor": f"{ROWS} {ROWS * (ROWS + 1) // 2}", "batch": "[1, 1, 1, 1, 1]", "after rollback": "2",
    "several results": "1 u1 two", "valid": "true", "isolation": "8", "isolation again": "2", "product": "MySQL 8",
}
NODE = {
    "insert": "[2,1]", "update": "[2,1]", "execute insert": "[1,3]", "execute nulls": '[{"price":"2.00","doc":null},{"price":"2.00","doc":null}]',
    "columns": '[["id","id","i","node_items",3,3],["mail","email","i","node_items",253,1],["price","price","i","node_items",246,0],["next","","","",8,null]]',
    "execute": json.dumps(["it's \\ \u05e9 ?", "3.25", "-9223372036854775808", "2024-02-29 13:14:15.123456", "00ff275c", {}], ensure_ascii=False, separators=(",", ":")),
    "repeated": "1275", "several results": '[[{"one":1}],1,[{"two":";"}]]', "syntax": "1064 42000 ER_PARSE_ERROR", "duplicate": "1062 23000 ER_DUP_ENTRY",
    "second fails": "1146 42S02 ER_NO_SUCH_TABLE", "after rollback": '[{"n":3}]', "streamed": str(ROWS * 20), "after change user": '[{"seven":7}]',
    "pool": "[0,1,2,3,4,5,6,7,8,9]",
}
GO = {
    "insert": "1 1", "row": "true 12.34 -0.25 2024-02-29T13:14:15.123456Z 2024-02-29 [0 255 39 92] 18446744073709551615", "changed": "2", "null": "false",
    "type id": "INT false", "type email": "VARCHAR false", "type price": "DECIMAL true", "type seen": "DATETIME true", "type ubig": "UNSIGNED BIGINT true",
    "repeated": "1275", "several results": "1 two", "syntax": "1064 42000", "duplicate": "1062 23000", "after rollback": "3",
}
DOTNET = {
    "insert": "1 1", "insert nulls": "1 2", "nulls": "7", "matched": "2", "several results": "1 two", "syntax": "1064 42000", "duplicate": "1062 23000",
    "row": "1 True 12.34 -0.25 2024-02-29 13:14:15.123456 01:02:03 00FF275C 18446744073709551615 True", "ping": "True", "after rollback": "2", "after reset": "2",
}
DJANGO = {
    "version": "8", "tables": "['django_author', 'django_book']", "keys": "(1, 2)", "update": "2", "get or create": "False", "duplicate": "1062",
    "book": repr(("Ada", datetime.date(1815, 12, 10), Decimal("12.34"), datetime.datetime(2024, 2, 29, 13, 14, 15, 123456), True, {"a": [1, None]})),
    "aggregate": "[('Ada', 2, Decimal('13.34')), ('Bob', 1, Decimal('2.50'))]", "after savepoint": "3", "page": repr(["Third", "it's \\ \u05e9 %"]), "deleted": "3",
}


# ---------------------------------------------------------------- SQLAlchemy, Laravel's statements

def sqlalchemy_program(target, seen):
    import sqlalchemy as sa
    from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship
    from sqlalchemy.pool import QueuePool

    class Base(DeclarativeBase):
        pass

    class Owner(Base):
        __tablename__ = "sa_owner"
        id: Mapped[int] = mapped_column(primary_key=True)
        name: Mapped[str] = mapped_column(sa.String(40), unique=True)
        items: Mapped[list["Item"]] = relationship(back_populates="owner")

    class Item(Base):
        __tablename__ = "sa_item"
        id: Mapped[int] = mapped_column(primary_key=True)
        owner_id: Mapped[int] = mapped_column(sa.ForeignKey("sa_owner.id"))
        price: Mapped[Decimal] = mapped_column(sa.Numeric(10, 2))
        seen: Mapped[datetime.datetime | None]
        active: Mapped[bool] = mapped_column(default=True)
        owner: Mapped[Owner] = relationship(back_populates="items")

    url = sa.URL.create("mysql+pymysql", target.user, target.password, target.host, target.port, target.database, query={"charset": "utf8mb4"})
    engine = sa.create_engine(url, poolclass=QueuePool, pool_size=2, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    # A second time finds the tables.
    Base.metadata.create_all(engine)
    with engine.connect() as connection:
        seen.see("isolation", connection.execution_options(isolation_level="READ COMMITTED").get_isolation_level())
    inspector = sa.inspect(engine)
    seen.see("tables", sorted(name for name in inspector.get_table_names() if name.startswith("sa_")))
    seen.see("columns", [(column["name"], column["nullable"]) for column in inspector.get_columns("sa_item")])
    seen.see("primary key", inspector.get_pk_constraint("sa_item")["constrained_columns"])
    seen.see("foreign key", [(key["constrained_columns"], key["referred_table"], key["referred_columns"]) for key in inspector.get_foreign_keys("sa_item")])
    with Session(engine) as session:
        session.add(Owner(name="Ada", items=[Item(price=Decimal("1.5")), Item(price=Decimal("2.25"), seen=datetime.datetime(2024, 2, 29, 13, 14, 15))]))
        session.commit()
        owner = session.scalars(sa.select(Owner).where(Owner.name == "Ada")).one()
        seen.see("items", [(item.id, item.price, item.seen, item.active) for item in sorted(owner.items, key=lambda item: item.id)])
        owner.items[0].price = Decimal("3")
        session.commit()
        seen.see("sum", session.execute(sa.select(sa.func.sum(Item.price))).scalar())
        session.add(Owner(name="Ada"))
        try:
            session.commit()
        except sa.exc.IntegrityError as error:
            seen.see("duplicate", error.orig.args[0])
            session.rollback()
    engine.dispose()


SQLALCHEMY = {
    "isolation": "READ COMMITTED", "tables": "['sa_item', 'sa_owner']", "primary key": "['id']", "foreign key": "[(['owner_id'], 'sa_owner', ['id'])]",
    "columns": "[('id', False), ('owner_id', False), ('price', False), ('seen', True), ('active', False)]",
    "items": repr([(1, Decimal("1.50"), None, True), (2, Decimal("2.25"), datetime.datetime(2024, 2, 29, 13, 14, 15), True)]),
    "sum": "Decimal('5.25')", "duplicate": "1062",
}


def laravel(target, seen):
    """What Laravel's MySqlConnector runs on a new connection, and its
    schema grammar's first queries, over PyMySQL."""
    with pymysql_connect(target) as db, db.cursor() as cursor:
        for text in (f"use `{target.database}`;",
                     "SET NAMES 'utf8mb4' COLLATE 'utf8mb4_unicode_ci', SESSION sql_mode='ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,"
                     "ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION';",
                     "set names 'utf8mb4' collate 'utf8mb4_unicode_ci'",
                     "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED;"):
            cursor.execute(text)
        cursor.execute("select @@collation_connection, @@transaction_isolation")
        seen.see("session", cursor.fetchone())
        cursor.execute("create table `migrations` (`id` int unsigned not null auto_increment primary key, `migration` varchar(255) not null, `batch` int not null)"
                       " default character set utf8mb4 collate 'utf8mb4_unicode_ci'")
        cursor.execute("insert into `migrations` (`migration`, `batch`) values (%s, %s)", ("0001_create_users", 1))
        cursor.execute("select exists (select 1 from information_schema.tables where table_schema = schema() and table_name = 'migrations' and"
                       " table_type in ('BASE TABLE', 'SYSTEM VERSIONED')) as `exists`")
        seen.see("exists", cursor.fetchone())
        cursor.execute("select `migration` from `migrations` order by `batch` asc, `migration` asc")
        seen.see("migrations", cursor.fetchall())


LARAVEL = {"session": "('utf8mb4_unicode_ci', 'READ-COMMITTED')", "exists": "(1,)", "migrations": "(('0001_create_users',),)"}


# ---------------------------------------------------------------- the protocol itself

class Raw:
    """A client of its own, for packets no driver sends (RAMSQL only: it
    logs in with an empty password)."""
    base = 0x1 | 0x4 | 0x8 | 0x200 | 0x2000 | 0x8000 | 0x80000
    deprecate_eof, session_track, multi = 0x1000000, 0x800000, 0x10000

    def __init__(self, target, flags=0):
        self.socket = socket.create_connection((target.host, target.port), timeout=30)
        self.sequence = 0
        greeting = self.read()
        check(greeting[0] == 10, "protocol 10 greeting")
        self.flags = self.base | flags
        self.write(struct.pack("<IIB23x", self.flags, 1 << 24, 45) + b"app\0\0" + target.database.encode() + b"\0caching_sha2_password\0")
        check(self.read()[0] == 0, "login")

    def close(self):
        self.socket.close()

    def exact(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.socket.recv(size - len(data))
            check(bool(chunk), "the server closed the connection")
            data += chunk
        return bytes(data)

    def read(self):
        header = self.exact(4)
        check(header[3] == self.sequence, f"packet {header[3]}, expected {self.sequence}")
        self.sequence = (self.sequence + 1) & 255
        return self.exact(int.from_bytes(header[:3], "little"))

    def write(self, payload):
        self.socket.sendall(len(payload).to_bytes(3, "little") + bytes([self.sequence]) + payload)
        self.sequence = (self.sequence + 1) & 255

    def command(self, payload):
        self.sequence = 0
        self.write(payload)
        return self.read()

    def result(self, payload):
        """(columns' packets, rows, last packet) of a query or fetch."""
        first = self.command(payload)
        check(first[0] != 0xff, f"refused: {first!r}")
        columns = [self.read() for _ in range(first[0])]
        if not self.flags & self.deprecate_eof:
            check(self.read()[0] == 0xfe, "EOF after the columns")
        return columns, *self.rows()

    def rows(self):
        rows = []
        while True:
            packet = self.read()
            if packet[0] == 0xfe and len(packet) < 0xffffff:
                return rows, packet
            check(packet[0] != 0xff, f"refused: {packet!r}")
            rows.append(packet)


def number(packet):
    return int.from_bytes(packet[1:3], "little") if packet[0] == 0xff else 0


def raw_program(target, seen):
    if not target.ramsql:
        return
    plain = Raw(target)
    _, rows, last = plain.result(b"\x03SELECT 1")
    seen.see("classic", (rows, last[0], len(last)))
    modern = Raw(target, Raw.deprecate_eof | Raw.session_track)
    _, rows, last = modern.result(b"\x03SELECT 1")
    seen.see("deprecate eof", (rows, last[0], len(last)))
    seen.see("tracked", b"\x14character_set_client\x06latin1" in modern.command(b"\x03SET NAMES latin1"))
    modern.close()
    # COM_SET_OPTION turns several statements on and off.
    seen.see("option off", number(plain.command(b"\x03SELECT 1; SELECT 2")))
    check(plain.command(b"\x1b\0\0")[0] == 0xfe, "COM_SET_OPTION")
    first = plain.result(b"\x03SELECT 1; SELECT 2")
    check(first[2][3] & 8, "SERVER_MORE_RESULTS_EXISTS")
    check(plain.read() == b"\x01", "second result")
    plain.read()
    plain.read()
    seen.see("option on", plain.rows()[0])
    check(plain.command(b"\x1b\1\0")[0] == 0xfe, "COM_SET_OPTION")
    seen.see("option off again", number(plain.command(b"\x03SELECT 1; SELECT 2")))
    # COM_FIELD_LIST: definitions, each with its default.
    first = plain.command(b"\x04client_rows\0i%")
    check(first[-1] == 0xfb and b"client_rows" in first, "COM_FIELD_LIST")
    check(plain.read()[0] == 0xfe, "COM_FIELD_LIST's end")
    seen.see("field list of nothing", number(plain.command(b"\x04no_such_table\0")))
    # Longer than the server takes: refused, and the connection goes on.
    for size in (70000, 0xffffff + 100):
        body = b"\x03SELECT '" + b"x" * (size - 9)
        plain.sequence = 0
        while True:
            part, body = body[:0xffffff], body[0xffffff:]
            plain.write(part)
            if len(part) < 0xffffff:
                break
        seen.see(f"{size} bytes", number(plain.read()))
        check(plain.result(b"\x03SELECT 1")[1] == [b"\x011"], "the connection after an oversized packet")
    # Prepared: a cursor, two rows at a time, and another query in between.
    prepared = plain.command(b"\x16SELECT id FROM client_rows WHERE id <= ? ORDER BY id")
    check(prepared[0] == 0 and prepared[5:9] == b"\1\0\1\0", "COM_STMT_PREPARE")
    for _ in range(4):
        plain.read()
    statement = prepared[1:5]
    opened = plain.command(b"\x17" + statement + b"\x01" + struct.pack("<I", 1) + b"\0\1\x03\0" + struct.pack("<i", 3))
    check(opened == b"\1", "EXECUTE's column count")
    plain.read()
    check(plain.read()[3] & 0x40, "SERVER_STATUS_CURSOR_EXISTS")
    fetched = []
    for _ in range(2):
        plain.sequence = 0
        plain.write(b"\x1c" + statement + struct.pack("<I", 2))
        rows, last = plain.rows()
        fetched.append(([int.from_bytes(row[2:6], "little") for row in rows], bool(last[3] & 0x80)))
        plain.result(b"\x03SELECT 1")
    seen.see("fetched", fetched)
    plain.sequence = 0
    plain.write(b"\x19" + statement)  # COM_STMT_CLOSE has no answer
    seen.see("closed statement", number(plain.command(b"\x17" + statement + b"\0" + struct.pack("<I", 1) + b"\0\0")))
    seen.see("local infile", number(plain.command(b"\x03LOAD DATA LOCAL INFILE '/etc/hostname' INTO TABLE client_rows")))
    seen.see("unknown command", number(plain.command(b"\x7f")))
    # Any split of the bytes is the same packet.
    plain.sequence = 0
    message = b"\x03SELECT 'slow'"
    for byte in len(message).to_bytes(3, "little") + b"\0" + message:
        plain.socket.sendall(bytes([byte]))
        time.sleep(0.002)
    plain.sequence = 1
    check(plain.read() == b"\1", "a query sent byte by byte")
    plain.read()
    plain.read()
    seen.see("byte by byte", plain.rows()[0])
    plain.close()


RAW = {
    "classic": "([b'\\x011'], 254, 5)", "deprecate eof": "([b'\\x011'], 254, 7)", "tracked": "True", "option off": "1064", "option on": "[b'\\x012']",
    "option off again": "1064", "field list of nothing": "1146", "70000 bytes": "1153", f"{0xffffff + 100} bytes": "1153",
    "fetched": "[([1, 2], False), ([3], True)]", "closed statement": "1243", "local infile": "3948", "unknown command": "1047", "byte by byte": "[b'\\x04slow']",
}

CLIENTS = {
    "protocol": (raw_program, RAW),
    "pymysql": (pymysql_program, PYMYSQL),
    "mysql-connector-python": (connector_program, CONNECTOR),
    "mysql-connector-python-c": (lambda target, seen: connector_program(target, seen, pure=False), CONNECTOR),
    "mysqlclient": (mysqlclient_program, MYSQLCLIENT),
    "connector-j": (java_program, JAVA),
    "mysql2": (node_program, NODE),
    "go-sql-driver": (go_program, GO),
    "mysqlconnector-net": (dotnet_program, DOTNET),
    "sqlalchemy": (sqlalchemy_program, SQLALCHEMY),
    "django": (django_program, DJANGO),
    "laravel": (laravel, LARAVEL),
}


def differences(seen, expected):
    out = []
    for name, value in expected.items():
        found = seen.get(name)
        same = found is not None and (value.fullmatch(found) is not None if isinstance(value, re.Pattern) else found == value)
        if not same:
            out.append(f"{name}: {found!r}, expected {value.pattern if isinstance(value, re.Pattern) else value!r}")
    return out


def run_client(name, targets):
    """The client's outcome on every server, and where they differ."""
    run, expected = CLIENTS[name]
    entry = {"status": "passed", "problems": [], "observations": {}}
    for target in targets:
        seen = Seen()
        entry["observations"][target.name] = seen
        try:
            run(target, seen)
        except (Missing, ImportError) as error:
            return {"status": "skipped", "reason": str(error)}
        except Exception as error:  # reported, and the next client still runs
            entry["problems"].append(f"on {target.name}: {type(error).__name__}: {error}")
            traceback.print_exc()
        if name != "protocol" or target.ramsql:
            entry["problems"] += [f"on {target.name}: {text}" for text in differences(seen, expected)]
    if len(targets) == 2 and name != "protocol":
        mine, real = (entry["observations"][target.name] for target in targets)
        entry["problems"] += [f"{key}: {mine.get(key)!r}, MySQL {real.get(key)!r}" for key in real if mine.get(key) != real[key]]
    if entry["problems"]:
        entry["status"] = "failed"
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, default=ROOT / "sig-out" / "bin" / ("ramsql.exe" if os.name == "nt" else "ramsql"))
    parser.add_argument("--report", type=Path)
    parser.add_argument("--only", action="append", choices=sorted(CLIENTS))
    args = parser.parse_args()
    required = os.environ.get("RAMSQL_REQUIRE_CLIENTS") == "1"
    url = os.environ.get("RAMSQL_MYSQL_REFERENCE")
    report = {"suite": "mysql-clients", "pass": False, "reference": bool(url), "clients": {}}
    try:
        with server(args.binary.resolve(strict=True)) as mine:
            prepare(mine)

            def everything(targets):
                for name in args.only or CLIENTS:
                    entry = report["clients"][name] = run_client(name, targets)
                    print(f"{name}: {entry['status']}" + (f" ({entry['reason']})" if "reason" in entry else ""), flush=True)
                    for problem in entry.get("problems", ()):
                        print(f"  {problem}", flush=True)

            if url:
                with reference(url) as real:
                    prepare(real)
                    everything([mine, real])
            else:
                everything([mine])
        outcomes = [entry["status"] for entry in report["clients"].values()]
        report["pass"] = "failed" not in outcomes and "passed" in outcomes and not (required and ("skipped" in outcomes or not url))
        if required and not url:
            print("RAMSQL_MYSQL_REFERENCE is not set, and RAMSQL_REQUIRE_CLIENTS=1 asks for it")
    finally:
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"suite": report["suite"], "pass": report["pass"], "clients": {name: entry["status"] for name, entry in report["clients"].items()}}))
    if not report["pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
