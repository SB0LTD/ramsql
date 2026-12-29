"""Unmodified SQL Server drivers against RAMSQL's TDS listener.

  python tools/test_tds_clients.py --binary PATH [--report FILE] [--only NAME ...]

Drivers: pymssql (FreeTDS), python-tds, pyodbc with ODBC Driver 18, mssql-jdbc,
tedious, go-mssqldb and Microsoft.Data.SqlClient. Every driver runs the same
steps (typed parameters and results, NULLs, prepared statements, transactions,
error numbers, several result sets, long text, cancellation and, where it has
them, output parameters, bulk load and server cursors) and its answers are
compared with the fixed ones below, which a real SQL Server gives too: with
RAMSQL_MSSQL_REFERENCE the same programs run against that server first.

Environment (tools/run_dialect_tests.py):
  RAMSQL_REQUIRE_CLIENTS=1  a missing driver or reference server fails
  RAMSQL_CLIENTS_JAVA       class path with mssql-jdbc
  RAMSQL_CLIENTS_NODE       node_modules with tedious
  RAMSQL_CLIENTS_GO         Go module that requires go-mssqldb
  RAMSQL_CLIENTS_DOTNET     project that references Microsoft.Data.SqlClient
  RAMSQL_MSSQL_REFERENCE    mssql://user:password@host:port
A driver that is not there is reported as skipped, never as passed.

What the drivers send of their own, and who answers (codec: ZPM db/tds.sig;
engine: the T-SQL dialect and its catalog):

  all        PRELOGIN (MARS off), LOGIN7 with FeatureExt; Attention to cancel
  pymssql    SET ARITHABORT ON; SET CONCAT_NULL_YIELDS_NULL ON; SET ANSI_NULLS
  (FreeTDS)  ON; SET ANSI_NULL_DFLT_ON ON; SET ANSI_PADDING ON; SET
             ANSI_WARNINGS ON; SET CURSOR_CLOSE_ON_COMMIT ON; SET
             QUOTED_IDENTIFIER ON; SET TEXTSIZE 2147483647 [codec]; BEGIN TRAN,
             COMMIT TRAN, ROLLBACK TRAN as text [codec]; values are literals in
             the text [engine]; bcp: SET FMTONLY ON select * from t SET FMTONLY
             OFF, INSERT BULK [codec]
  python-tds transaction manager requests, sp_executesql, INSERT BULK [codec]
  pyodbc     transaction manager requests, sp_prepexec, sp_execute,
             sp_unprepare, sp_describe_undeclared_parameters for a NULL of
             unknown type [codec]
  JDBC       set implicit_transactions on|off; IF @@TRANCOUNT > 0 COMMIT TRAN;
             IF @@TRANCOUNT > 0 ROLLBACK TRAN; SET TRANSACTION ISOLATION LEVEL;
             SET TEXTSIZE; SET ROWCOUNT; EXEC sp_unprepare n; sp_prepexec,
             sp_cursoropen, sp_cursorfetch, sp_cursorclose [codec]; SELECT
             CAST(SERVERPROPERTY('EngineEdition') AS INT); savepoints: IF
             @@TRANCOUNT = 0 BEGIN BEGIN TRAN IF @@TRANCOUNT = 2 COMMIT TRAN END
             SAVE TRAN name; bulk copy: sp_executesql N'SET FMTONLY ON SELECT *
             FROM t', the columns' collations from sys.columns [engine]
  tedious    SET ANSI_NULLS ON ... SET TEXTSIZE, SET TRANSACTION ISOLATION LEVEL
             as one batch [codec]; sp_executesql, sp_prepare, sp_execute
             [codec]
  go-mssqldb SET FMTONLY ON, SELECT * FROM t SET FMTONLY OFF for CopyIn,
             transaction manager requests, sp_executesql [codec]
  SqlClient  RESETCONNECTION on a pooled connection, transaction manager
             requests, sp_executesql [codec]; SqlBulkCopy first runs a batch
             with @@TRANCOUNT, the columns under SET FMTONLY ON (from
             version 7 on through @variables, sys.all_columns and dynamic
             EXEC) and sp_tablecollations_100 [codec]
"""
import argparse
import base64
import datetime
import decimal
import faulthandler
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
REQUIRED = os.environ.get("RAMSQL_REQUIRE_CLIENTS") == "1"

COLUMNS = ("(id INT NOT NULL PRIMARY KEY, name NVARCHAR(100), amount DECIMAL(10,2), flag BIT, "
           "moment DATETIME2(3), data VARBINARY(100), big BIGINT, ratio FLOAT)")
NAME = "h\u00e9llo \u65e5\u672c '--"
LONG = "0123456789\u00e9" * 800
MOMENT = datetime.datetime(2024, 2, 29, 13, 14, 15, 123000)

EXPECTED = {
    "insert": [1, 1],
    "rows": [[1, NAME, "12.50", True, "2024-02-29 13:14:15.123", "00ff07", "9007199254740993", 1.5],
             [2, None, None, None, None, None, None, None]],
    "prepared": 210,
    "rollback": 2,
    "commit": 3,
    "duplicate": 2627,
    "missing": 208,
    "after_error": 3,
    "sets": [[1], [2, 3]],
    "long": True,
    "output": 42,
    "canceled": True,
    "after_cancel": 3,
    "bulk": [100, 5050],
    "cursor": [5050, 100, 99, 10],
    "pooled": 3,
}
COMMON = ("insert", "rows", "prepared", "rollback", "commit", "duplicate", "missing", "after_error", "sets", "long")
CANCEL = ("canceled", "after_cancel")
STEPS = {
    "pymssql": COMMON + ("bulk",),
    "python-tds": COMMON + ("bulk",),
    "pyodbc": COMMON + CANCEL,
    "mssql-jdbc": COMMON + CANCEL + ("output", "bulk", "cursor"),
    "tedious": COMMON + CANCEL + ("output", "bulk"),
    "go-mssqldb": COMMON + CANCEL + ("output", "bulk"),
    "Microsoft.Data.SqlClient": COMMON + CANCEL + ("output", "pooled", "bulk"),
}
# Reported as gaps, never as passed; anything else that differs is a failure.
KNOWN_GAPS = {}


class Skipped(Exception):
    pass


class Target:
    def __init__(self, host, port, user, password, database, encrypt):
        self.host, self.port, self.user, self.password = host, port, user, password
        self.database, self.encrypt = database, encrypt

    def arguments(self, table):
        return [self.host, str(self.port), self.user, self.password, self.database, "1" if self.encrypt else "0", table]


# ---- Python drivers ---------------------------------------------------------

def cell(value):
    if isinstance(value, decimal.Decimal):
        return f"{value:.2f}"  # python-tds drops trailing zeros
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.") + f"{value.microsecond // 1000:03d}"
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def run_dbapi(table, connect, mark, error_number, bulk=None, set_timeout=None, errors=(Exception,), binary=bytes):
    """The steps over PEP 249. `connect(autocommit)`; `mark` is the
    placeholder; `set_timeout(connection, seconds)` when a timed-out
    statement leaves the connection usable."""
    out = {}
    db = connect(True)
    cursor = db.cursor()
    marks = ", ".join([mark] * 8)

    def value(sql, *parameters):
        cursor.execute(sql, parameters)
        return cursor.fetchone()[0]

    def count():
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
        return cursor.fetchone()[0]

    def failure(sql):
        try:
            cursor.execute(sql)
            while cursor.nextset():
                pass
        except errors as error:
            return error_number(error)
        return None

    cursor.execute(f"CREATE TABLE {table} {COLUMNS}")
    try:
        counts = []
        for row in ((1, NAME, decimal.Decimal("12.50"), True, MOMENT, binary(b"\x00\xff\x07"), 9007199254740993, 1.5),
                    (2, None, None, None, None, None, None, None)):
            cursor.execute(f"INSERT INTO {table} VALUES ({marks})", row)
            counts.append(cursor.rowcount)
        out["insert"] = counts
        cursor.execute(f"SELECT * FROM {table} ORDER BY id")
        rows = [[cell(item) for item in row] for row in cursor.fetchall()]
        for row in rows:
            row[6] = None if row[6] is None else str(row[6])
        out["rows"] = rows
        out["prepared"] = sum(value(f"SELECT id + {mark} FROM {table} WHERE id = 1", i) for i in range(20))
        work = connect(False)
        for step, end in (("rollback", work.rollback), ("commit", work.commit)):
            other = work.cursor()
            other.execute(f"INSERT INTO {table} (id) VALUES (3)")
            other.close()
            end()
            out[step] = count()
        work.close()
        out["duplicate"] = failure(f"INSERT INTO {table} (id) VALUES (1)")
        out["missing"] = failure(f"SELECT * FROM {table}_absent")
        out["after_error"] = count()
        cursor.execute(f"SELECT id FROM {table} WHERE id = 1; SELECT id FROM {table} WHERE id > 1 ORDER BY id")
        sets = [[row[0] for row in cursor.fetchall()]]
        while cursor.nextset():
            sets.append([row[0] for row in cursor.fetchall()])
        out["sets"] = sets
        out["long"] = value(f"SELECT {mark} AS v", LONG) == LONG
        if set_timeout:
            holder = connect(False)
            holder.cursor().execute(f"UPDATE {table} SET ratio = 1 WHERE id = 1")
            set_timeout(db, 1)
            cursor.close()
            cursor = db.cursor()  # pyodbc gives the timeout to new cursors only
            started = time.monotonic()
            out["canceled"] = failure(f"UPDATE {table} SET ratio = 2 WHERE id = 1") is not None and time.monotonic() - started < 20
            set_timeout(db, 0)
            holder.rollback()
            holder.close()
            cursor.close()
            cursor = db.cursor()
            out["after_cancel"] = count()
        if bulk:
            cursor.execute(f"CREATE TABLE {table}_bulk (id INT NOT NULL PRIMARY KEY, name NVARCHAR(50))")
            try:
                bulk(db, f"{table}_bulk", [(i, f"row {i}") for i in range(1, 101)])
                cursor = db.cursor()  # python-tds has one open cursor without MARS
                cursor.execute(f"SELECT COUNT(*), SUM(id) FROM {table}_bulk")
                out["bulk"] = list(cursor.fetchone())
            finally:
                cursor.execute(f"DROP TABLE {table}_bulk")
    finally:
        try:
            cursor.execute(f"DROP TABLE {table}")
        finally:
            db.close()
    return out


def run_pymssql(target, table, _):
    try:
        import pymssql
    except ImportError as error:
        raise Skipped(f"pymssql is not installed ({error})")

    def connect(autocommit):
        return pymssql.connect(server=target.host, port=str(target.port), user=target.user, password=target.password,
                               database=target.database, autocommit=autocommit, login_timeout=10, timeout=30,
                               tds_version="7.4", charset="UTF-8")

    return pymssql.__version__, run_dbapi(table, connect, "%s", lambda error: error.args[0] if error.args else None,
                                          bulk=lambda db, name, rows: db.bulk_copy(name, rows), errors=(pymssql.Error,))


def run_pytds(target, table, _):
    try:
        import pytds
        from pytds import tds_types
    except ImportError as error:
        raise Skipped(f"python-tds is not installed ({error})")

    def connect(autocommit):
        if target.encrypt:
            raise Skipped("python-tds needs the server's CA; the reference's certificate is self-signed")
        return pytds.connect(server=target.host, port=target.port, user=target.user, password=target.password,
                             database=target.database, autocommit=autocommit, login_timeout=10, timeout=30, use_mars=False)

    def bulk(db, name, rows):
        with db.cursor() as cursor:
            cursor.copy_to(data=rows, table_or_view=name, columns=[
                pytds.Column("id", type=tds_types.IntType()), pytds.Column("name", type=tds_types.NVarCharType(size=50))])

    version = getattr(pytds, "__version__", "unknown")
    return version, run_dbapi(table, connect, "%s", lambda error: getattr(error, "number", None) or getattr(error, "msg_no", None),
                              bulk=bulk, errors=(pytds.Error,), binary=pytds.Binary)


def run_pyodbc(target, table, _):
    try:
        import pyodbc
    except ImportError as error:
        raise Skipped(f"pyodbc is not installed ({error})")
    if ODBC_DRIVER not in pyodbc.drivers():
        raise Skipped(f"{ODBC_DRIVER} is not installed")

    def connect(autocommit):
        return pyodbc.connect(f"Driver={{{ODBC_DRIVER}}};Server={target.host},{target.port};Database={target.database};"
                              f"UID={target.user};PWD={{{target.password}}};LoginTimeout=10;TrustServerCertificate=yes;"
                              f"Encrypt={'yes' if target.encrypt else 'no'}", autocommit=autocommit)

    def number(error):
        found = re.findall(r"\((\d+)\) \(SQL", str(error))
        return int(found[0]) if found else str(error)

    def set_timeout(db, seconds):
        db.timeout = seconds

    return pyodbc.version, run_dbapi(table, connect, "?", number, set_timeout=set_timeout, errors=(pyodbc.Error,))


# ---- the other drivers: one program each, a line "step<TAB>JSON" per answer --

JAVA = r'''
import java.io.PrintStream;
import java.math.BigDecimal;
import java.nio.charset.StandardCharsets;
import java.sql.*;
import java.util.Properties;
import com.microsoft.sqlserver.jdbc.*;

public class TdsTest {
    // Rows 1 to 100 for the bulk copy.
    static class Numbers implements ISQLServerBulkData {
        int row = 0;
        public java.util.Set<Integer> getColumnOrdinals() { return new java.util.TreeSet<>(java.util.List.of(1, 2)); }
        public String getColumnName(int column) { return column == 1 ? "id" : "name"; }
        public int getColumnType(int column) { return column == 1 ? Types.INTEGER : Types.NVARCHAR; }
        public int getPrecision(int column) { return column == 1 ? 10 : 50; }
        public int getScale(int column) { return 0; }
        public Object[] getRowData() { return new Object[] { row, "row " + row }; }
        public boolean next() { return ++row <= 100; }
    }

    static String[] a;
    static PrintStream out;

    static Connection open(boolean cursors) throws SQLException {
        Properties p = new Properties();
        p.setProperty("user", a[2]);
        p.setProperty("password", a[3]);
        p.setProperty("databaseName", a[4]);
        p.setProperty("encrypt", a[5].equals("1") ? "true" : "false");
        p.setProperty("trustServerCertificate", "true");
        p.setProperty("loginTimeout", "10");
        if (cursors) p.setProperty("selectMethod", "cursor");
        return DriverManager.getConnection("jdbc:sqlserver://" + a[0] + ":" + a[1], p);
    }

    static void emit(String step, Object value) { out.println(step + "\t" + value); }

    // Base64: a Windows command line reaches Java in the ANSI code page.
    static String text(String s) { return new String(java.util.Base64.getDecoder().decode(s), StandardCharsets.UTF_8); }

    static String quote(String s) { return s == null ? "null" : "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"") + "\""; }

    static int number(Connection c, String sql) throws SQLException {
        try (Statement s = c.createStatement(); ResultSet r = s.executeQuery(sql)) { r.next(); return r.getInt(1); }
    }

    static int failure(Connection c, String sql) {
        try (Statement s = c.createStatement()) { s.execute(sql); return 0; } catch (SQLException e) { return e.getErrorCode(); }
    }

    public static void main(String[] args) throws Exception {
        a = args;
        out = new PrintStream(System.out, true, StandardCharsets.UTF_8);
        String t = a[6], name = text(a[7]), text = text(a[8]).repeat(800);
        try (Connection c = open(false)) {
            out.println("version\t" + quote(c.getMetaData().getDriverVersion()));
            try (Statement s = c.createStatement()) { s.execute("CREATE TABLE " + t + " " + a[9]); }
            try {
                steps(c, t, name, text);
            } finally {
                try (Statement s = c.createStatement()) { s.execute("DROP TABLE " + t); }
            }
        }
    }

    static void steps(Connection c, String t, String name, String text) throws Exception {
        try (PreparedStatement p = c.prepareStatement("INSERT INTO " + t + " VALUES (?, ?, ?, ?, ?, ?, ?, ?)")) {
            p.setInt(1, 1);
            p.setNString(2, name);
            p.setBigDecimal(3, new BigDecimal("12.50"));
            p.setBoolean(4, true);
            p.setTimestamp(5, Timestamp.valueOf("2024-02-29 13:14:15.123"));
            p.setBytes(6, new byte[] {0, (byte) 0xff, 7});
            p.setLong(7, 9007199254740993L);
            p.setDouble(8, 1.5);
            int first = p.executeUpdate();
            p.setInt(1, 2);
            int[] types = {Types.NVARCHAR, Types.DECIMAL, Types.BIT, Types.TIMESTAMP, Types.VARBINARY, Types.BIGINT, Types.DOUBLE};
            for (int i = 0; i < types.length; i++) p.setNull(i + 2, types[i]);
            emit("insert", "[" + first + "," + p.executeUpdate() + "]");
        }
        try (Statement s = c.createStatement(); ResultSet r = s.executeQuery("SELECT * FROM " + t + " ORDER BY id")) {
            StringBuilder rows = new StringBuilder("[");
            while (r.next()) {
                if (rows.length() > 1) rows.append(",");
                rows.append("[").append(r.getInt(1)).append(",").append(quote(r.getNString(2)));
                BigDecimal amount = r.getBigDecimal(3);
                rows.append(",").append(quote(amount == null ? null : amount.toPlainString()));
                boolean flag = r.getBoolean(4);
                rows.append(",").append(r.wasNull() ? "null" : flag);
                Timestamp moment = r.getTimestamp(5);
                rows.append(",").append(quote(moment == null ? null : moment.toString()));
                byte[] data = r.getBytes(6);
                if (data == null) rows.append(",null"); else {
                    rows.append(",\"");
                    for (byte b : data) rows.append(String.format("%02x", b));
                    rows.append("\"");
                }
                long big = r.getLong(7);
                rows.append(",").append(r.wasNull() ? "null" : quote(Long.toString(big)));
                double ratio = r.getDouble(8);
                rows.append(",").append(r.wasNull() ? "null" : ratio).append("]");
            }
            emit("rows", rows.append("]"));
        }
        int sum = 0;
        try (PreparedStatement p = c.prepareStatement("SELECT id + ? FROM " + t + " WHERE id = 1")) {
            for (int i = 0; i < 20; i++) {
                p.setInt(1, i);
                try (ResultSet r = p.executeQuery()) { r.next(); sum += r.getInt(1); }
            }
        }
        emit("prepared", sum);
        try (Connection w = open(false)) {
            w.setAutoCommit(false);
            for (String step : new String[] {"rollback", "commit"}) {
                try (Statement s = w.createStatement()) { s.executeUpdate("INSERT INTO " + t + " (id) VALUES (3)"); }
                if (step.equals("commit")) w.commit(); else w.rollback();
                emit(step, number(c, "SELECT COUNT(*) FROM " + t));
            }
        }
        emit("duplicate", failure(c, "INSERT INTO " + t + " (id) VALUES (1)"));
        emit("missing", failure(c, "SELECT * FROM " + t + "_absent"));
        emit("after_error", number(c, "SELECT COUNT(*) FROM " + t));
        try (Statement s = c.createStatement()) {
            StringBuilder sets = new StringBuilder("[");
            boolean rows = s.execute("SELECT id FROM " + t + " WHERE id = 1; SELECT id FROM " + t + " WHERE id > 1 ORDER BY id");
            while (rows || s.getUpdateCount() != -1) {
                if (rows) try (ResultSet r = s.getResultSet()) {
                    if (sets.length() > 1) sets.append(",");
                    sets.append("[");
                    for (int i = 0; r.next(); i++) sets.append(i == 0 ? "" : ",").append(r.getInt(1));
                    sets.append("]");
                }
                rows = s.getMoreResults();
            }
            emit("sets", sets.append("]"));
        }
        try (PreparedStatement p = c.prepareStatement("SELECT ? AS v")) {
            p.setNString(1, text);
            try (ResultSet r = p.executeQuery()) { r.next(); emit("long", text.equals(r.getNString(1))); }
        }
        try (Connection holder = open(false)) {
            holder.setAutoCommit(false);
            try (Statement s = holder.createStatement()) { s.executeUpdate("UPDATE " + t + " SET ratio = 1 WHERE id = 1"); }
            try (Statement s = c.createStatement()) {
                s.setQueryTimeout(1);
                boolean canceled = false;
                try { s.executeUpdate("UPDATE " + t + " SET ratio = 2 WHERE id = 1"); } catch (SQLException e) { canceled = true; }
                emit("canceled", canceled);
            }
            holder.rollback();
        }
        emit("after_cancel", number(c, "SELECT COUNT(*) FROM " + t));
        try (CallableStatement call = c.prepareCall("{call sp_executesql(?, ?, ?, ?)}")) {
            call.setNString(1, "SET @b = @a + 2");
            call.setNString(2, "@a INT, @b INT OUTPUT");
            call.setInt(3, 40);
            call.registerOutParameter(4, Types.INTEGER);
            call.execute();
            emit("output", call.getInt(4));
        }
        String b = t + "_bulk";
        try (Statement s = c.createStatement()) { s.execute("CREATE TABLE " + b + " (id INT NOT NULL PRIMARY KEY, name NVARCHAR(50))"); }
        try {
            try (SQLServerBulkCopy copy = new SQLServerBulkCopy(c)) {
                copy.setDestinationTableName(b);
                copy.writeToServer(new Numbers());
            }
            emit("bulk", "[" + number(c, "SELECT COUNT(*) FROM " + b) + "," + number(c, "SELECT SUM(id) FROM " + b) + "]");
            int total = 0;
            try (Connection w = open(true); Statement s = w.createStatement()) {
                s.setFetchSize(7);
                try (ResultSet r = s.executeQuery("SELECT id FROM " + b + " ORDER BY id")) { while (r.next()) total += r.getInt(1); }
            }
            try (Statement s = c.createStatement(ResultSet.TYPE_SCROLL_INSENSITIVE, ResultSet.CONCUR_READ_ONLY)) {
                s.setFetchSize(7);
                try (ResultSet r = s.executeQuery("SELECT id FROM " + b + " ORDER BY id")) {
                    r.last();
                    int last = r.getInt(1);
                    r.previous();
                    int before = r.getInt(1);
                    r.absolute(10);
                    emit("cursor", "[" + total + "," + last + "," + before + "," + r.getInt(1) + "]");
                }
            }
        } finally {
            try (Statement s = c.createStatement()) { s.execute("DROP TABLE " + b); }
        }
    }
}
'''

NODE = r'''
const { Connection, Request, TYPES } = require('tedious');
const [host, port, user, password, database, encrypt, t, name, piece, columns] = process.argv.slice(2);
const emit = (step, value) => console.log(step + '\t' + JSON.stringify(value));

const open = (requestTimeout = 30000) => new Promise((resolve, reject) => {
  const connection = new Connection({ server: host,
    authentication: { type: 'default', options: { userName: user, password } },
    options: { port: Number(port), database, encrypt: encrypt === '1', trustServerCertificate: true,
      connectTimeout: 10000, requestTimeout, useUTC: true } });
  connection.connect((error) => error ? reject(error) : resolve(connection));
});

// Rows of every result set, the row count and the output parameters.
const run = (connection, sql, parameters = [], outputs = []) => new Promise((resolve, reject) => {
  const sets = [];
  const values = {};
  const request = new Request(sql, (error, count) => error ? reject(error) : resolve({ sets, count, values }));
  for (const [key, type, value, options] of parameters) request.addParameter(key, type, value, options);
  for (const [key, type] of outputs) request.addOutputParameter(key, type);
  request.on('columnMetadata', () => sets.push([]));
  request.on('row', (row) => sets[sets.length - 1].push(row.map((column) => column.value)));
  request.on('returnValue', (key, value) => { values[key] = value; });
  if (parameters.length || outputs.length) connection.execSql(request); else connection.execSqlBatch(request);
});
const count = async (connection) => (await run(connection, `SELECT COUNT(*) FROM ${t}`)).sets[0][0][0];
const failure = (connection, sql) => run(connection, sql).then(() => 0, (error) => error.number);
const call = (connection, method) => new Promise((resolve, reject) =>
  connection[method]((error) => error ? reject(error) : resolve()));

const prepared = (connection) => new Promise((resolve, reject) => {
  let sum = 0;
  let i = 0;
  const request = new Request(`SELECT id + @i FROM ${t} WHERE id = 1`, (error) => {
    if (error) return reject(error);
    i += 1;
    if (i < 20) return setImmediate(() => connection.execute(request, { i }));
    return resolve(sum);
  });
  request.addParameter('i', TYPES.Int);
  request.on('row', (row) => { sum += row[0].value; });
  request.on('error', reject);
  request.on('prepared', () => setImmediate(() => connection.execute(request, { i })));
  connection.prepare(request);
});

const bulk = (connection, table) => new Promise((resolve, reject) => {
  const load = connection.newBulkLoad(table, (error, rows) => error ? reject(error) : resolve(rows));
  load.addColumn('id', TYPES.Int, { nullable: false });
  load.addColumn('name', TYPES.NVarChar, { length: 50, nullable: true });
  connection.execBulkLoad(load, Array.from({ length: 100 }, (_, index) => ({ id: index + 1, name: `row ${index + 1}` })));
});

const types = [TYPES.Int, TYPES.NVarChar, TYPES.Decimal, TYPES.Bit, TYPES.DateTime2, TYPES.VarBinary, TYPES.BigInt, TYPES.Float];
const options = [undefined, undefined, { precision: 10, scale: 2 }, undefined, { scale: 3 }, undefined, undefined, undefined];

(async () => {
  emit('version', require('tedious/package.json').version);
  const c = await open();
  await run(c, `CREATE TABLE ${t} ${columns}`);
  try {
    const counts = [];
    for (const row of [[1, name, 12.5, true, new Date('2024-02-29T13:14:15.123Z'), Buffer.from([0, 255, 7]), '9007199254740993', 1.5],
      [2, null, null, null, null, null, null, null]]) {
      const parameters = row.map((value, index) => ['p' + index, types[index], value, options[index]]);
      counts.push((await run(c, `INSERT INTO ${t} VALUES (@p0, @p1, @p2, @p3, @p4, @p5, @p6, @p7)`, parameters)).count);
    }
    emit('insert', counts);
    emit('rows', (await run(c, `SELECT * FROM ${t} ORDER BY id`)).sets[0].map((row) => [row[0], row[1],
      row[2] === null ? null : row[2].toFixed(2), row[3],
      row[4] === null ? null : row[4].toISOString().replace('T', ' ').replace('Z', ''),
      row[5] === null ? null : row[5].toString('hex'), row[6], row[7]]));
    emit('prepared', await prepared(c));
    const w = await open();
    for (const step of ['rollback', 'commit']) {
      await call(w, 'beginTransaction');
      await run(w, `INSERT INTO ${t} (id) VALUES (3)`);
      await call(w, step + 'Transaction');
      emit(step, await count(c));
    }
    w.close();
    emit('duplicate', await failure(c, `INSERT INTO ${t} (id) VALUES (1)`));
    emit('missing', await failure(c, `SELECT * FROM ${t}_absent`));
    emit('after_error', await count(c));
    const two = await run(c, `SELECT id FROM ${t} WHERE id = 1; SELECT id FROM ${t} WHERE id > 1 ORDER BY id`);
    emit('sets', two.sets.map((set) => set.map((row) => row[0])));
    const text = piece.repeat(800);
    emit('long', (await run(c, 'SELECT @v AS v', [['v', TYPES.NVarChar, text, { length: Infinity }]])).sets[0][0][0] === text);
    const holder = await open();
    await call(holder, 'beginTransaction');
    await run(holder, `UPDATE ${t} SET ratio = 1 WHERE id = 1`);
    const hasty = await open(1000);
    emit('canceled', await run(hasty, `UPDATE ${t} SET ratio = 2 WHERE id = 1`).then(() => false, () => true));
    await call(holder, 'rollbackTransaction');
    holder.close();
    emit('after_cancel', await count(hasty));
    hasty.close();
    emit('output', (await run(c, 'SET @b = @a + 2', [['a', TYPES.Int, 40]], [['b', TYPES.Int]])).values.b);
    await run(c, `CREATE TABLE ${t}_bulk (id INT NOT NULL PRIMARY KEY, name NVARCHAR(50))`);
    try {
      await bulk(c, `${t}_bulk`);
      emit('bulk', (await run(c, `SELECT COUNT(*), SUM(id) FROM ${t}_bulk`)).sets[0][0]);
    } finally {
      await run(c, `DROP TABLE ${t}_bulk`);
    }
  } finally {
    await run(c, `DROP TABLE ${t}`);
    c.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
'''

GO = r'''
package main

import (
	"context"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"runtime/debug"
	"strconv"
	"strings"
	"time"

	"github.com/golang-sql/civil"
	mssql "github.com/microsoft/go-mssqldb"
)

func must(err error) {
	if err != nil {
		panic(err)
	}
}

func emit(step string, value any) {
	text, err := json.Marshal(value)
	must(err)
	fmt.Printf("%s\t%s\n", step, text)
}

func failure(db *sql.DB, query string) int32 {
	_, err := db.Exec(query)
	var failed mssql.Error
	if errors.As(err, &failed) {
		return failed.Number
	}
	return 0
}

func main() {
	a := os.Args[1:]
	encrypt := "disable"
	if a[5] == "1" {
		encrypt = "true"
	}
	address := url.URL{Scheme: "sqlserver", User: url.UserPassword(a[2], a[3]), Host: a[0] + ":" + a[1],
		RawQuery: url.Values{"database": {a[4]}, "encrypt": {encrypt}, "trustservercertificate": {"true"}, "dial timeout": {"10"}}.Encode()}
	db, err := sql.Open("sqlserver", address.String())
	must(err)
	defer db.Close()
	t := a[6]
	if info, ok := debug.ReadBuildInfo(); ok {
		for _, module := range info.Deps {
			if module.Path == "github.com/microsoft/go-mssqldb" {
				emit("version", module.Version)
			}
		}
	}
	_, err = db.Exec("CREATE TABLE " + t + " " + a[9])
	must(err)
	defer db.Exec("DROP TABLE " + t)
	count := func() (n int) {
		must(db.QueryRow("SELECT COUNT(*) FROM " + t).Scan(&n))
		return
	}
	insert := "INSERT INTO " + t + " VALUES (@p1, @p2, @p3, @p4, @p5, @p6, @p7, @p8)"
	moment := civil.DateTimeOf(time.Date(2024, 2, 29, 13, 14, 15, 123000000, time.UTC))
	counts := []int64{}
	for _, row := range [][]any{
		{1, a[7], "12.50", true, moment, []byte{0, 255, 7}, int64(9007199254740993), 1.5},
		{2, sql.NullString{}, sql.NullString{}, sql.NullBool{}, sql.NullTime{}, []byte(nil), sql.NullInt64{}, sql.NullFloat64{}},
	} {
		result, err := db.Exec(insert, row...)
		must(err)
		n, err := result.RowsAffected()
		must(err)
		counts = append(counts, n)
	}
	emit("insert", counts)
	rows, err := db.Query("SELECT * FROM " + t + " ORDER BY id")
	must(err)
	all := [][]any{}
	for rows.Next() {
		var id int
		var name, amount sql.NullString
		var flag sql.NullBool
		var at sql.NullTime
		var data []byte
		var big sql.NullInt64
		var ratio sql.NullFloat64
		must(rows.Scan(&id, &name, &amount, &flag, &at, &data, &big, &ratio))
		row := []any{id, nil, nil, nil, nil, nil, nil, nil}
		if name.Valid {
			row[1] = name.String
		}
		if amount.Valid {
			row[2] = amount.String
		}
		if flag.Valid {
			row[3] = flag.Bool
		}
		if at.Valid {
			row[4] = at.Time.Format("2006-01-02 15:04:05.000")
		}
		if data != nil {
			row[5] = hex.EncodeToString(data)
		}
		if big.Valid {
			row[6] = strconv.FormatInt(big.Int64, 10)
		}
		if ratio.Valid {
			row[7] = ratio.Float64
		}
		all = append(all, row)
	}
	must(rows.Err())
	emit("rows", all)
	statement, err := db.Prepare("SELECT id + @p1 FROM " + t + " WHERE id = 1")
	must(err)
	sum := 0
	for i := 0; i < 20; i++ {
		var n int
		must(statement.QueryRow(i).Scan(&n))
		sum += n
	}
	must(statement.Close())
	emit("prepared", sum)
	for _, step := range []string{"rollback", "commit"} {
		tx, err := db.Begin()
		must(err)
		_, err = tx.Exec("INSERT INTO " + t + " (id) VALUES (3)")
		must(err)
		if step == "commit" {
			must(tx.Commit())
		} else {
			must(tx.Rollback())
		}
		emit(step, count())
	}
	emit("duplicate", failure(db, "INSERT INTO "+t+" (id) VALUES (1)"))
	emit("missing", failure(db, "SELECT * FROM "+t+"_absent"))
	emit("after_error", count())
	rows, err = db.Query("SELECT id FROM " + t + " WHERE id = 1; SELECT id FROM " + t + " WHERE id > 1 ORDER BY id")
	must(err)
	sets := [][]int{}
	for {
		set := []int{}
		for rows.Next() {
			var id int
			must(rows.Scan(&id))
			set = append(set, id)
		}
		sets = append(sets, set)
		if !rows.NextResultSet() {
			break
		}
	}
	must(rows.Err())
	emit("sets", sets)
	text := strings.Repeat(a[8], 800)
	var back string
	must(db.QueryRow("SELECT @p1 AS v", text).Scan(&back))
	emit("long", back == text)
	holder, err := db.Begin()
	must(err)
	_, err = holder.Exec("UPDATE " + t + " SET ratio = 1 WHERE id = 1")
	must(err)
	single, err := db.Conn(context.Background())
	must(err)
	hasty, cancel := context.WithTimeout(context.Background(), time.Second)
	_, err = single.ExecContext(hasty, "UPDATE "+t+" SET ratio = 2 WHERE id = 1")
	cancel()
	emit("canceled", err != nil)
	must(holder.Rollback())
	single.Close() // go-mssqldb gives up a connection whose statement timed out
	emit("after_cancel", count())
	var output int
	_, err = db.Exec("SET @b = @a + 2", sql.Named("a", 40), sql.Named("b", sql.Out{Dest: &output}))
	must(err)
	emit("output", output)
	b := t + "_bulk"
	_, err = db.Exec("CREATE TABLE " + b + " (id INT NOT NULL PRIMARY KEY, name NVARCHAR(50))")
	must(err)
	defer db.Exec("DROP TABLE " + b)
	tx, err := db.Begin()
	must(err)
	load, err := tx.Prepare(mssql.CopyIn(b, mssql.BulkOptions{}, "id", "name"))
	must(err)
	for i := 1; i <= 100; i++ {
		_, err = load.Exec(i, fmt.Sprintf("row %d", i))
		must(err)
	}
	_, err = load.Exec()
	must(err)
	must(load.Close())
	must(tx.Commit())
	var loaded, total int
	must(db.QueryRow("SELECT COUNT(*), SUM(id) FROM "+b).Scan(&loaded, &total))
	emit("bulk", []int{loaded, total})
}
'''

DOTNET = r'''
using System.Data;
using System.Data.SqlTypes;
using System.Globalization;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using Microsoft.Data.SqlClient;

Console.OutputEncoding = new UTF8Encoding(false);
var json = new JsonSerializerOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
void Emit(string step, object? value) => Console.Out.Write(step + "\t" + JsonSerializer.Serialize(value, json) + "\n");
var builder = new SqlConnectionStringBuilder
{
    DataSource = $"tcp:{args[0]},{args[1]}", UserID = args[2], Password = args[3], InitialCatalog = args[4],
    Encrypt = args[5] == "1" ? SqlConnectionEncryptOption.Mandatory : SqlConnectionEncryptOption.Optional,
    TrustServerCertificate = true, ConnectTimeout = 10, MaxPoolSize = 4,
};
var t = args[6];
SqlConnection Open() { var opened = new SqlConnection(builder.ConnectionString); opened.Open(); return opened; }
object? Scalar(SqlConnection on, string sql) { using var command = new SqlCommand(sql, on); return command.ExecuteScalar(); }
int Execute(SqlConnection on, string sql, SqlTransaction? inside = null)
{
    using var command = new SqlCommand(sql, on, inside);
    return command.ExecuteNonQuery();
}
int Failure(SqlConnection on, string sql)
{
    try { Execute(on, sql); return 0; } catch (SqlException error) { return error.Number; }
}
Emit("version", typeof(SqlConnection).Assembly.GetName().Version!.ToString());
using var c = Open();
Execute(c, $"CREATE TABLE {t} {args[9]}");
try
{
    var kinds = new[] { SqlDbType.Int, SqlDbType.NVarChar, SqlDbType.Decimal, SqlDbType.Bit, SqlDbType.DateTime2, SqlDbType.VarBinary, SqlDbType.BigInt, SqlDbType.Float };
    var counts = new List<int>();
    foreach (var row in new object?[][]
    {
        new object?[] { 1, args[7], 12.50m, true, new DateTime(2024, 2, 29, 13, 14, 15, 123), new byte[] { 0, 255, 7 }, 9007199254740993L, 1.5 },
        new object?[] { 2, null, null, null, null, null, null, null },
    })
    {
        using var insert = new SqlCommand($"INSERT INTO {t} VALUES (@p0, @p1, @p2, @p3, @p4, @p5, @p6, @p7)", c);
        for (var i = 0; i < row.Length; i++) insert.Parameters.Add("@p" + i, kinds[i]).Value = row[i] ?? DBNull.Value;
        counts.Add(insert.ExecuteNonQuery());
    }
    Emit("insert", counts);
    var rows = new List<object?[]>();
    using (var command = new SqlCommand($"SELECT * FROM {t} ORDER BY id", c))
    using (var reader = command.ExecuteReader())
        while (reader.Read())
        {
            T? Get<T>(int i, Func<int, T> read) where T : class => reader.IsDBNull(i) ? null : read(i);
            rows.Add(new object?[]
            {
                reader.GetInt32(0), Get(1, reader.GetString), Get(2, i => reader.GetDecimal(i).ToString(CultureInfo.InvariantCulture)),
                Get<object>(3, i => reader.GetBoolean(i)),
                Get(4, i => reader.GetDateTime(i).ToString("yyyy-MM-dd HH:mm:ss.fff", CultureInfo.InvariantCulture)),
                Get(5, i => Convert.ToHexString((byte[])reader.GetValue(i)).ToLowerInvariant()),
                Get(6, i => reader.GetInt64(i).ToString(CultureInfo.InvariantCulture)), Get<object>(7, i => reader.GetDouble(i)),
            });
        }
    Emit("rows", rows);
    var sum = 0;
    using (var command = new SqlCommand($"SELECT id + @i FROM {t} WHERE id = 1", c))
    {
        var parameter = command.Parameters.Add("@i", SqlDbType.Int);
        command.Prepare();
        for (var i = 0; i < 20; i++) { parameter.Value = i; sum += (int)command.ExecuteScalar()!; }
    }
    Emit("prepared", sum);
    using (var work = Open())
        foreach (var step in new[] { "rollback", "commit" })
        {
            using var transaction = work.BeginTransaction();
            Execute(work, $"INSERT INTO {t} (id) VALUES (3)", transaction);
            if (step == "commit") transaction.Commit(); else transaction.Rollback();
            Emit(step, Scalar(c, $"SELECT COUNT(*) FROM {t}"));
        }
    Emit("duplicate", Failure(c, $"INSERT INTO {t} (id) VALUES (1)"));
    Emit("missing", Failure(c, $"SELECT * FROM {t}_absent"));
    Emit("after_error", Scalar(c, $"SELECT COUNT(*) FROM {t}"));
    var sets = new List<List<int>>();
    using (var command = new SqlCommand($"SELECT id FROM {t} WHERE id = 1; SELECT id FROM {t} WHERE id > 1 ORDER BY id", c))
    using (var reader = command.ExecuteReader())
        do
        {
            var set = new List<int>();
            while (reader.Read()) set.Add(reader.GetInt32(0));
            sets.Add(set);
        } while (reader.NextResult());
    Emit("sets", sets);
    var text = string.Concat(Enumerable.Repeat(args[8], 800));
    using (var command = new SqlCommand("SELECT @v AS v", c))
    {
        command.Parameters.Add("@v", SqlDbType.NVarChar, -1).Value = text;
        Emit("long", (string)command.ExecuteScalar()! == text);
    }
    using (var holder = Open())
    {
        using var transaction = holder.BeginTransaction();
        Execute(holder, $"UPDATE {t} SET ratio = 1 WHERE id = 1", transaction);
        using var hasty = new SqlCommand($"UPDATE {t} SET ratio = 2 WHERE id = 1", c) { CommandTimeout = 1 };
        var canceled = false;
        try { hasty.ExecuteNonQuery(); } catch (SqlException) { canceled = true; }
        Emit("canceled", canceled);
        transaction.Rollback();
    }
    Emit("after_cancel", Scalar(c, $"SELECT COUNT(*) FROM {t}"));
    using (var command = new SqlCommand("SET @b = @a + 2", c))
    {
        command.Parameters.Add("@a", SqlDbType.Int).Value = 40;
        var output = command.Parameters.Add("@b", SqlDbType.Int);
        output.Direction = ParameterDirection.Output;
        command.ExecuteNonQuery();
        Emit("output", output.Value);
    }
    // A pooled connection comes back reset: no transaction of its last user.
    // A pool of one, so the second user gets the first one's connection.
    var one = new SqlConnectionStringBuilder(builder.ConnectionString) { MaxPoolSize = 1, ApplicationName = "one" }.ConnectionString;
    using (var first = new SqlConnection(one)) { first.Open(); Execute(first, $"BEGIN TRAN; INSERT INTO {t} (id) VALUES (4)"); }
    using (var second = new SqlConnection(one)) { second.Open(); Emit("pooled", Scalar(second, $"SELECT COUNT(*) FROM {t}")); }
    Execute(c, $"CREATE TABLE {t}_bulk (id INT NOT NULL PRIMARY KEY, name NVARCHAR(50))");
    try
    {
        var table = new DataTable();
        table.Columns.Add("id", typeof(int));
        table.Columns.Add("name", typeof(string));
        for (var i = 1; i <= 100; i++) table.Rows.Add(i, "row " + i);
        using (var copy = new SqlBulkCopy(c) { DestinationTableName = t + "_bulk" }) copy.WriteToServer(table);
        Emit("bulk", new[] { Scalar(c, $"SELECT COUNT(*) FROM {t}_bulk"), Scalar(c, $"SELECT SUM(id) FROM {t}_bulk") });
    }
    catch (SqlException error)
    {
        Emit("bulk", $"{error.Number}: {error.Message}");
    }
    finally { Execute(c, $"DROP TABLE {t}_bulk"); }
}
finally { Execute(c, $"DROP TABLE {t}"); }
'''


def configured(name):
    path = os.environ.get(name)
    if not path:
        raise Skipped(f"{name} is not set (tools/install_client_drivers.py)")
    return path


def tool(name):
    path = shutil.which(name)
    if path is None:
        raise Skipped(f"{name} is not installed")
    return path


def run_program(command, target, table, cwd, env=None, timeout=600, encode=False):
    texts = [NAME, "0123456789\u00e9"]
    if encode:
        texts = [base64.b64encode(text.encode()).decode() for text in texts]
    arguments = target.arguments(table) + texts + [COLUMNS]
    process = subprocess.run([*command, *arguments], cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, timeout=timeout)
    text = process.stdout.decode("utf-8", "replace")
    out = {}
    for line in text.splitlines():
        step, separator, value = line.partition("\t")
        if separator and (step == "version" or step in EXPECTED):
            out[step] = json.loads(value)
    version = out.pop("version", "unknown")
    if process.returncode != 0:
        # Programs print no credentials; the driver's error is the evidence.
        out["program"] = f"exit {process.returncode}: " + process.stderr.decode("utf-8", "replace")[-3000:]
    return version, out


def run_jdbc(target, table, directory):
    classpath, java = configured("RAMSQL_CLIENTS_JAVA"), tool("java")
    source = directory / "TdsTest.java"
    source.write_text(JAVA, encoding="utf-8")
    return run_program([java, "-cp", classpath, str(source)], target, table, directory, encode=True)


def run_tedious(target, table, directory):
    modules, node = configured("RAMSQL_CLIENTS_NODE"), tool("node")
    source = directory / "tds_test.js"
    source.write_text(NODE, encoding="utf-8")
    return run_program([node, str(source)], target, table, directory, {"NODE_PATH": modules})


def run_go(target, table, directory):
    module, go = configured("RAMSQL_CLIENTS_GO"), tool("go")
    copy = directory / "go"
    binary = directory / ("tds_test.exe" if os.name == "nt" else "tds_test")
    if not binary.exists():
        shutil.copytree(module, copy, dirs_exist_ok=True)
        (copy / "tdstest").mkdir(exist_ok=True)
        (copy / "tdstest" / "main.go").write_text(GO, encoding="utf-8")
        # civil is an indirect requirement of the pinned module already.
        built = subprocess.run([go, "build", "-mod=mod", "-o", str(binary), "./tdstest"], cwd=copy, capture_output=True, timeout=600)
        if built.returncode != 0:
            raise AssertionError("go build: " + built.stderr.decode("utf-8", "replace")[-3000:])
    return run_program([str(binary)], target, table, directory)


def run_dotnet(target, table, directory):
    project, dotnet = configured("RAMSQL_CLIENTS_DOTNET"), tool("dotnet")
    copy = directory / "dotnet"
    built = copy / "out" / "clients.dll"
    if not built.exists():
        shutil.copytree(project, copy, dirs_exist_ok=True)
        (copy / "Program.cs").write_text(DOTNET, encoding="utf-8")
        done = subprocess.run([dotnet, "build", "-c", "Release", "-o", str(copy / "out")], cwd=copy, capture_output=True, timeout=600)
        if done.returncode != 0:
            raise AssertionError("dotnet build: " + done.stdout.decode("utf-8", "replace")[-3000:])
    return run_program([dotnet, str(built)], target, table, directory)


DRIVERS = {
    "pymssql": run_pymssql,
    "python-tds": run_pytds,
    "pyodbc": run_pyodbc,
    "mssql-jdbc": run_jdbc,
    "tedious": run_tedious,
    "go-mssqldb": run_go,
    "Microsoft.Data.SqlClient": run_dotnet,
}


# ---- servers ----------------------------------------------------------------

class Ramsql:
    def __init__(self, binary, workers):
        self.process = subprocess.Popen([str(binary), "--serve", "--memory", "--insecure-local", "--port", "0", "--mssql-port", "0",
                                         "--workers", str(workers)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.errors = []
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in self.process.stdout], daemon=True).start()
        threading.Thread(target=lambda: [self.errors.append(line) for line in self.process.stderr], daemon=True).start()
        deadline = time.monotonic() + 60
        self.port = None
        while self.port is None:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                self.close()
                raise RuntimeError("RAMSQL did not start: " + "".join(self.errors))
            match = re.fullmatch(r"RAMSQL mssql 127\.0\.0\.1:(\d+)\s*", line)
            if match:
                self.port = int(match[1])

    def alive(self):
        return self.process.poll() is None

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def reference_target():
    value = os.environ.get("RAMSQL_MSSQL_REFERENCE")
    if not value:
        return None
    url = urlparse(value)
    if url.scheme != "mssql" or not url.hostname or not url.port:
        raise SystemExit("RAMSQL_MSSQL_REFERENCE is not mssql://user:password@host:port")
    return Target(url.hostname, url.port, unquote(url.username or ""), unquote(url.password or ""), "tempdb", True)


def compare(driver, answers, reference):
    """Steps as {name: "passed" | "gap: ..." | "failed: ..."}."""
    steps = {}
    for step in STEPS[driver]:
        gap = None if reference else KNOWN_GAPS.get((driver, step))
        if answers.get(step) == EXPECTED[step] and step in answers:
            steps[step] = "passed"
        elif gap:
            steps[step] = f"gap: {gap}; answered {answers.get(step)!r}"[:600]
        elif step not in answers:
            steps[step] = "failed: no answer"
        else:
            steps[step] = f"failed: {answers[step]!r}, expected {EXPECTED[step]!r}"[:600]
    if "program" in answers:
        steps["program"] = "failed: " + answers["program"]
    return steps


def run_driver(name, target, directory, reference):
    table = f"tds_clients_{re.sub('[^a-z]', '', name.lower())}_{os.getpid()}"
    # The Python drivers run in this process, where one that never returns
    # would hold the whole job: say where it stands, and end.
    faulthandler.dump_traceback_later(900, exit=True)
    try:
        version, answers = DRIVERS[name](target, table, directory)
    except Skipped as reason:
        return {"status": "skipped", "reason": str(reason)}
    except Exception as error:  # noqa: BLE001 (a driver's own exception type)
        return {"status": "failed", "reason": f"{type(error).__name__}: {error}"[:3000]}
    finally:
        faulthandler.cancel_dump_traceback_later()
    steps = compare(name, answers, reference)
    failed = [step for step, state in steps.items() if state.startswith("failed")]
    return {"status": "failed" if failed else "passed", "version": version, "steps": steps}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--workers", default="2")
    parser.add_argument("--only", nargs="+", choices=list(DRIVERS))
    args = parser.parse_args()
    names = args.only or list(DRIVERS)
    report = {"suite": "tds-clients", "required": REQUIRED, "reference": {}, "drivers": {}}
    problems = []
    reference = reference_target()
    if reference is None:
        report["reference"] = {"status": "skipped", "reason": "RAMSQL_MSSQL_REFERENCE is not set"}
        if REQUIRED:
            problems.append("no reference server")
    server = Ramsql(args.binary.resolve(strict=True), args.workers)
    try:
        with tempfile.TemporaryDirectory(prefix="ramsql-tds-") as folder:
            ramsql = Target("127.0.0.1", server.port, "ramsql", "", "ramsql", False)
            for name in names:
                directory = Path(folder) / re.sub(r"[^A-Za-z]", "", name)
                directory.mkdir()
                if reference is not None:
                    outcome = run_driver(name, reference, directory, True)
                    report["reference"][name] = outcome
                    print(f"{name} on SQL Server: {outcome['status']} {outcome.get('reason', '')}", flush=True)
                    if outcome["status"] == "failed":
                        problems.append(f"{name} on SQL Server")
                outcome = run_driver(name, ramsql, directory, False)
                report["drivers"][name] = outcome
                print(f"{name} on RAMSQL: {outcome['status']} {outcome.get('reason', '')}", flush=True)
                for step, state in outcome.get("steps", {}).items():
                    if state != "passed":
                        print(f"  {step}: {state}", flush=True)
                if outcome["status"] == "failed" or (outcome["status"] == "skipped" and REQUIRED):
                    problems.append(name)
                if not server.alive():
                    problems.append(f"RAMSQL ended during {name}: " + "".join(server.errors)[-2000:])
                    break
    finally:
        server.close()
    report["pass"] = not problems
    report["problems"] = problems
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    counts = {state: sum(entry["status"] == state for entry in report["drivers"].values()) for state in ("passed", "skipped", "failed")}
    print(f"TDS drivers: {counts['passed']} passed, {counts['skipped']} skipped, {counts['failed']} failed")
    if problems:
        raise SystemExit("failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
