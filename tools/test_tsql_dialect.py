"""SQL Server's own scripts against RAMSQL's TDS listener: the T-SQL dialect.

  python tools/test_tsql_dialect.py --binary PATH [--report FILE] [--only TEXT]

Batches as Entity Framework Core migrations, Dapper and SSMS scripts send
them: control flow, types, DDL, queries, functions, catalog views,
procedures, transactions and error numbers. Every batch has a fixed answer.
With RAMSQL_MSSQL_REFERENCE the same batches run against that SQL Server
first, in a database of their own, so the fixed answers are checked too.

Environment (tools/run_dialect_tests.py):
  RAMSQL_REQUIRE_CLIENTS=1  a missing driver or reference server fails
  RAMSQL_MSSQL_REFERENCE    mssql://user:password@host:port
The driver is pymssql. Without it, or without the reference, that part is
reported as skipped, never as passed. docs/tsql.md in ZPM lists what the
dialect does not do.
"""
import argparse
import datetime
import decimal
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from urllib.parse import unquote, urlparse
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".sig-cache" / "client-deps"))
REQUIRED = os.environ.get("RAMSQL_REQUIRE_CLIENTS") == "1"

# (name, batch, answer): the result sets, or the number of the error the
# batch ends with. The batches run in this order in one session.
CASES = [
    # Values and expressions.
    ("division", "SELECT 7 / 2, 7 % 3, -7 / 2, 7 / 2.0", [[[3, 1, -3, "3.500000"]]]),
    ("concatenation", "SELECT 'a' + 'b', N'x' + N'y', CONCAT('n', NULL, 1)", [[["ab", "xy", "n1"]]]),
    ("equality", "SELECT CASE WHEN 'ABC' = 'abc  ' THEN 1 ELSE 0 END", [[[1]]]),
    ("iif", "SELECT IIF(1 = 1, 'y', 'n'), CHOOSE(2, 'a', 'b'), ISNULL(NULL, 5)", [[["y", "b", 5]]]),
    ("strings", "SELECT LEN('ab  '), DATALENGTH(N'ab'), CHARINDEX('c', 'abc'), STUFF('abcd', 2, 2, 'X'), REPLICATE('ab', 2)",
     [[[2, 4, 3, "aXd", "abab"]]]),
    ("dates", "SELECT DATEDIFF(day, '20240228', '20240301'), DATEPART(month, '20240229'), YEAR('20240229')", [[[2, 2, 2024]]]),
    ("dateadd", "SELECT DATEADD(month, 1, CAST('2024-01-31' AS DATE)), EOMONTH('20240210')", [[["2024-02-29", "2024-02-29"]]]),
    ("convert", "SELECT CONVERT(VARCHAR(10), CAST('2024-02-29' AS DATE), 120), CONVERT(VARCHAR(10), CAST('2024-02-29' AS DATE), 103)",
     [[["2024-02-29", "29/02/2024"]]]),
    ("try cast", "SELECT TRY_CAST('x' AS INT), TRY_CONVERT(INT, '12')", [[[None, 12]]]),
    ("money", "SELECT CAST(12.5 AS MONEY)", [[["12.5000"]]]),

    # Control flow.
    ("while", "DECLARE @i INT = 0, @s INT = 0; WHILE @i < 10 BEGIN SET @i += 1; IF @i % 2 = 0 CONTINUE; IF @i > 7 BREAK; SET @s = @s + @i END; SELECT @i, @s",
     [[[9, 16]]]),
    ("if else", "DECLARE @n INT; IF @n = 1 SELECT 'one' ELSE IF @n IS NULL SELECT 'none' ELSE SELECT 'more'", [[["none"]]]),
    ("try catch", "BEGIN TRY SELECT 1 / 0 END TRY BEGIN CATCH SELECT ERROR_NUMBER(), ERROR_SEVERITY() END CATCH", [[[8134, 16]]], "last"),
    ("throw", "THROW 51000, N'mine', 1", 51000),
    ("raiserror", "RAISERROR(N'told %d', 16, 1, 5)", 50000),
    ("undeclared", "SELECT @nothing", 137),
    ("syntax", "SELECT FROM WHERE", 156),
    ("unfinished", "SELECT (1", 102),

    # An Entity Framework Core migration.
    ("history", "IF OBJECT_ID(N'[__EFMigrationsHistory]') IS NULL BEGIN CREATE TABLE [__EFMigrationsHistory] ([MigrationId] nvarchar(150) NOT NULL, "
     "[ProductVersion] nvarchar(32) NOT NULL, CONSTRAINT [PK___EFMigrationsHistory] PRIMARY KEY ([MigrationId])); END;", []),
    ("begin", "BEGIN TRANSACTION", []),
    ("blogs", "CREATE TABLE [Blogs] ([Id] int NOT NULL IDENTITY, [Url] nvarchar(450) NOT NULL, [Rating] decimal(18,2) NOT NULL DEFAULT 0.0, "
     "[Created] datetime2 NOT NULL DEFAULT (SYSUTCDATETIME()), [Active] bit NOT NULL DEFAULT CAST(1 AS bit), CONSTRAINT [PK_Blogs] PRIMARY KEY ([Id]))", []),
    ("posts", "CREATE TABLE [Posts] ([Id] int NOT NULL IDENTITY(10, 5), [BlogId] int NOT NULL, [Title] nvarchar(max) NULL, [Views] bigint NOT NULL DEFAULT CAST(0 AS bigint), "
     "CONSTRAINT [PK_Posts] PRIMARY KEY ([Id]), CONSTRAINT [FK_Posts_Blogs_BlogId] FOREIGN KEY ([BlogId]) REFERENCES [Blogs] ([Id]) ON DELETE CASCADE)", []),
    ("indexes", "CREATE UNIQUE INDEX [IX_Blogs_Url] ON [Blogs] ([Url]); CREATE INDEX [IX_Posts_BlogId] ON [Posts] ([BlogId])", []),
    ("applied", "INSERT INTO [__EFMigrationsHistory] ([MigrationId], [ProductVersion]) VALUES (N'20240101000000_Initial', N'8.0.0')", []),
    ("commit", "COMMIT", []),
    ("add column", "ALTER TABLE [Blogs] ADD [Owner] nvarchar(100) NOT NULL DEFAULT N'nobody'", []),
    ("drop default", "DECLARE @var0 sysname; SELECT @var0 = [d].[name] FROM [sys].[default_constraints] [d] INNER JOIN [sys].[columns] [c] ON "
     "[d].[parent_column_id] = [c].[column_id] AND [d].[parent_object_id] = [c].[object_id] WHERE ([d].[parent_object_id] = OBJECT_ID(N'[Blogs]') "
     "AND [c].[name] = N'Owner'); IF @var0 IS NOT NULL EXEC(N'ALTER TABLE [Blogs] DROP CONSTRAINT [' + @var0 + '];'); "
     "ALTER TABLE [Blogs] ALTER COLUMN [Owner] nvarchar(200) NULL;", []),
    ("migrations", "SELECT [MigrationId] FROM [__EFMigrationsHistory] ORDER BY [MigrationId]", [[["20240101000000_Initial"]]]),

    # Data, as EF Core and Dapper write and read it.
    ("insert output", "SET NOCOUNT ON; INSERT INTO [Blogs] ([Url], [Owner]) OUTPUT INSERTED.[Id], INSERTED.[Active] VALUES (N'http://a', N'Ann')", [[[1, True]]]),
    ("merge output", "SET NOCOUNT ON; MERGE [Blogs] USING (VALUES (N'http://b', 0), (N'http://c', 1)) AS i ([Url], _Position) ON 1=0 "
     "WHEN NOT MATCHED THEN INSERT ([Url]) VALUES (i.[Url]) OUTPUT INSERTED.[Id], i._Position;", [[[2, 0], [3, 1]]], "sorted"),
    ("scope identity", "INSERT INTO Posts (BlogId, Title) VALUES (1, N'first'), (1, N'second'), (2, NULL); SELECT CAST(SCOPE_IDENTITY() AS INT), @@ROWCOUNT",
     [[[20, 3]]], "last"),
    ("update output", "UPDATE Posts SET Views += 3 OUTPUT DELETED.Views, INSERTED.Views WHERE Id = 10", [[[0, 3]]]),
    ("update from", "UPDATE p SET p.Title = b.Url FROM Posts AS p INNER JOIN Blogs AS b ON b.Id = p.BlogId WHERE p.Title IS NULL; SELECT Title FROM Posts WHERE Id = 20",
     [[["http://b"]]], "last"),
    ("page", "SELECT [b].[Id], [b].[Url] FROM [Blogs] AS [b] ORDER BY [b].[Id] OFFSET 1 ROWS FETCH NEXT 1 ROWS ONLY", [[[2, "http://b"]]]),
    ("top ties", "SELECT TOP (1) WITH TIES BlogId FROM Posts ORDER BY BlogId", [[[1], [1]]]),
    ("case insensitive", "SELECT Id FROM Blogs WHERE Url = 'HTTP://A'", [[[1]]]),
    ("outer apply", "SELECT b.Id, t.Title FROM Blogs b OUTER APPLY (SELECT TOP 1 p.Title FROM Posts p WHERE p.BlogId = b.Id ORDER BY p.Id DESC) t ORDER BY b.Id",
     [[[1, "second"], [2, "http://b"], [3, None]]]),
    ("cross apply", "SELECT b.Id, COUNT(*) FROM Blogs b CROSS APPLY (SELECT p.Id FROM Posts p WHERE p.BlogId = b.Id) t GROUP BY b.Id ORDER BY b.Id", [[[1, 2], [2, 1]]]),
    # Without the GROUP BY, SQL Server 2022 ignores the order once it made the
    # 1 a parameter (it is right again with OPTION (RECOMPILE)).
    ("string_agg", "SELECT STRING_AGG(Title, ',') WITHIN GROUP (ORDER BY Id DESC) FROM Posts WHERE BlogId = 1 GROUP BY BlogId", [[["second,first"]]]),
    ("string_split", "SELECT value FROM STRING_SPLIT('a,b,c', ',')", [[["a"], ["b"], ["c"]]], "sorted"),
    ("openjson", "SELECT id, name FROM OPENJSON(N'[{\"id\":1,\"name\":\"x\"},{\"id\":2}]') WITH (id INT, name NVARCHAR(20)) ORDER BY id", [[[1, "x"], [2, None]]]),
    ("json_value", "SELECT JSON_VALUE('{\"a\":{\"b\":\"c\"}}', '$.a.b'), ISJSON('[1]'), ISJSON('no')", [[["c", 1, 0]]]),
    ("for json", "SELECT Id AS [id], Url AS [url] FROM Blogs WHERE Id = 1 FOR JSON PATH, WITHOUT_ARRAY_WRAPPER", [[['{"id":1,"url":"http:\\/\\/a"}']]]),
    # SQLGetTypeInfo's: DATETIME2, DATETIME and SMALLDATETIME.
    ("type information", "EXEC sys.sp_datatype_info_100 @data_type = 93, @ODBCVer = 4",
     [[["datetime2", 93, 27, "'", "'", "scale", 1, 0, 3, None, 0, None, "datetime2", 0, 7, 9, 3, None, None, 0],
       ["datetime", 93, 23, "'", "'", None, 1, 0, 3, None, 0, None, "datetime", 3, 3, 9, 3, None, None, 12],
       ["smalldatetime", 93, 16, "'", "'", None, 1, 0, 3, None, 0, None, "smalldatetime", 0, 0, 9, 3, None, None, 22]]]),
    ("type information before 2008", "EXEC sp_datatype_info @data_type = 6",
     [[["float", 6, 15, None, None, None, 1, 0, 2, 0, 0, 0, "float", None, None, 6, None, 10, None, 8]]]),
    ("pivot", "SELECT [1], [2] FROM (SELECT BlogId, Id FROM Posts) s PIVOT (COUNT(Id) FOR BlogId IN ([1], [2])) p", [[[2, 1]]]),
    ("recursive", "WITH n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 4) SELECT SUM(i) FROM n", [[[10]]]),
    ("window", "SELECT Id, ROW_NUMBER() OVER (PARTITION BY BlogId ORDER BY Id) FROM Posts ORDER BY Id", [[[10, 1], [15, 2], [20, 1]]]),
    ("temporary table", "SELECT Id INTO #kept FROM Posts WHERE BlogId = 1; SELECT COUNT(*) FROM #kept; DROP TABLE #kept", [[[2]]], "last"),
    ("table variable", "DECLARE @t TABLE (n INT PRIMARY KEY, w NVARCHAR(10)); INSERT @t VALUES (1, N'a'), (2, N'b'); SELECT w FROM @t WHERE n = 2", [[["b"]]], "last"),
    ("identity insert", "SET IDENTITY_INSERT Blogs ON; INSERT Blogs (Id, Url) VALUES (50, N'http://z'); SET IDENTITY_INSERT Blogs OFF; "
     "INSERT Blogs (Url) VALUES (N'http://y'); SELECT MAX(Id) FROM Blogs; DELETE Blogs WHERE Id >= 50", [[[51]]], "last"),

    # Errors.
    ("duplicate index", "INSERT Blogs (Url) VALUES (N'HTTP://a')", 2601),
    ("duplicate key", "INSERT [__EFMigrationsHistory] VALUES (N'20240101000000_initial', N'9')", 2627),
    ("foreign key", "INSERT Posts (BlogId) VALUES (99)", 547),
    ("not null", "INSERT Blogs (Url) VALUES (NULL)", 515),
    ("too long", "INSERT [__EFMigrationsHistory] VALUES (N'x', REPLICATE(N'9', 40))", 2628),
    ("no object", "SELECT * FROM Absent", 208),
    ("no column", "SELECT Absent FROM Blogs", 207),
    ("explicit identity", "INSERT Blogs (Id, Url) VALUES (7, N'http://q')", 544),
    ("bad number", "SELECT CAST('abc' AS INT)", 245),
    ("overflow", "SELECT CAST(300 AS TINYINT)", 220),
    ("no procedure", "EXEC NoSuchProcedure", 2812),

    # Transactions.
    ("nesting", "BEGIN TRAN; BEGIN TRAN; SELECT @@TRANCOUNT; COMMIT; SELECT @@TRANCOUNT; ROLLBACK; SELECT @@TRANCOUNT", [[[2]], [[1]], [[0]]]),
    ("savepoint", "BEGIN TRAN; INSERT Blogs (Url) VALUES (N's1'); SAVE TRAN p; INSERT Blogs (Url) VALUES (N's2'); ROLLBACK TRAN p; "
     "SELECT COUNT(*) FROM Blogs WHERE Url LIKE 's_'; ROLLBACK", [[[1]]], "last"),
    ("statement fails alone", "SET NOCOUNT ON; BEGIN TRAN; INSERT Blogs (Url) VALUES (N'kept'); BEGIN TRY INSERT Blogs (Url) VALUES (N'http://a') END TRY "
     "BEGIN CATCH END CATCH; SELECT XACT_STATE(), COUNT(*) FROM Blogs WHERE Url = N'kept'; ROLLBACK", [[[1, 1]]], "last"),
    ("xact_abort", "SET XACT_ABORT ON; SET NOCOUNT ON; BEGIN TRAN; BEGIN TRY INSERT Posts (BlogId) VALUES (99) END TRY BEGIN CATCH SELECT XACT_STATE(), "
     "ERROR_NUMBER(); ROLLBACK END CATCH; SET XACT_ABORT OFF", [[[-1, 547]]], "last"),
    ("no transaction", "COMMIT", 3902),

    # Procedures and views.
    ("procedure", "CREATE PROCEDURE dbo.PostsOf @blog INT, @total INT OUTPUT AS BEGIN SET NOCOUNT ON; SELECT @total = COUNT(*) FROM Posts WHERE BlogId = @blog; "
     "SELECT Id FROM Posts WHERE BlogId = @blog ORDER BY Id; RETURN 4 END", []),
    ("execute", "DECLARE @n INT, @r INT; EXEC @r = PostsOf @blog = 1, @total = @n OUTPUT; SELECT @n, @r", [[[10], [15]], [[2, 4]]]),
    ("alter procedure", "ALTER PROCEDURE dbo.PostsOf @blog INT AS SELECT COUNT(*) FROM Posts WHERE BlogId = @blog", []),
    ("executed again", "EXEC PostsOf 2", [[[1]]]),
    ("sp_executesql", "EXEC sp_executesql N'SELECT Url FROM Blogs WHERE Id = @p0', N'@p0 int', @p0 = 1", [[["http://a"]]]),
    ("view", "CREATE VIEW dbo.Busy AS SELECT BlogId, COUNT(*) AS n FROM dbo.Posts GROUP BY BlogId", []),
    ("read view", "SELECT n FROM Busy ORDER BY n", [[[1], [2]]]),
    ("sequence", "CREATE SEQUENCE dbo.Numbers AS INT START WITH 5 INCREMENT BY 2", []),
    ("next value", "SELECT NEXT VALUE FOR dbo.Numbers", [[[5]]]),

    # The catalog.
    ("sys.tables", "SELECT name FROM sys.tables WHERE name IN ('Blogs', 'Posts') ORDER BY name", [[["Blogs"], ["Posts"]]]),
    ("sys.columns", "SELECT c.name, t.name, c.max_length, c.is_nullable, c.is_identity FROM sys.columns c JOIN sys.types t ON t.user_type_id = c.user_type_id "
     "WHERE c.object_id = OBJECT_ID('dbo.Posts') ORDER BY c.column_id",
     [[["Id", "int", 4, False, True], ["BlogId", "int", 4, False, False], ["Title", "nvarchar", -1, True, False], ["Views", "bigint", 8, False, False]]]),
    ("sys.indexes", "SELECT name, type_desc, is_unique, is_primary_key FROM sys.indexes WHERE object_id = OBJECT_ID('Blogs') ORDER BY name",
     [[["IX_Blogs_Url", "NONCLUSTERED", True, False], ["PK_Blogs", "CLUSTERED", True, True]]]),
    ("sys.foreign_keys", "SELECT name, OBJECT_NAME(parent_object_id), delete_referential_action_desc FROM sys.foreign_keys", [[["FK_Posts_Blogs_BlogId", "Posts", "CASCADE"]]]),
    ("information_schema", "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = 'Blogs' "
     "AND TABLE_SCHEMA = 'dbo' ORDER BY ORDINAL_POSITION",
     [[["Id", "int", None, "NO"], ["Url", "nvarchar", 450, "NO"], ["Rating", "decimal", None, "NO"], ["Created", "datetime2", None, "NO"], ["Active", "bit", None, "NO"],
       ["Owner", "nvarchar", 200, "YES"]]]),
    ("schema", "SELECT SCHEMA_NAME(), CAST(SERVERPROPERTY('EngineEdition') AS INT) - CAST(SERVERPROPERTY('EngineEdition') AS INT)", [[["dbo", 0]]]),

    # The migration's way back.
    ("rename", "EXEC sp_rename N'[Posts].[Title]', N'Heading', N'COLUMN'", []),
    ("renamed", "SELECT Heading FROM Posts WHERE Id = 10", [[["first"]]]),
    ("drop", "DROP VIEW IF EXISTS Busy; DROP PROCEDURE PostsOf; DROP SEQUENCE Numbers; DROP TABLE [Posts]; DROP TABLE [Blogs]; DROP TABLE IF EXISTS [Absent]", []),
    ("dropped", "SELECT OBJECT_ID('Posts'), OBJECT_ID('PostsOf')", [[[None, None]]]),
]


def cell(value):
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def number(error):
    return error.args[0] if error.args and isinstance(error.args[0], int) else str(error)


def answer(pymssql, connection, batch):
    """The batch's result sets, or the number of its error."""
    cursor = connection.cursor()
    try:
        sets = []
        cursor.execute(batch)
        while True:
            if cursor.description:
                sets.append([[cell(value) for value in row] for row in cursor.fetchall()])
            if not cursor.nextset():
                return sets
    except pymssql.Error as error:
        return number(error)
    finally:
        cursor.close()


def judge(case, got):
    """None, or what is wrong. A fourth item "last": only the last result
    set counts; "sorted": the rows may come in any order."""
    expected, how = case[2], case[3] if len(case) == 4 else None
    if isinstance(got, list) and how == "last":
        got = got[-1:]
    elif isinstance(got, list) and how == "sorted":
        got = [sorted(rows) for rows in got]
    return None if got == expected else f"answered {got!r}, expected {expected!r}"[:900]


def locks(pymssql, connect):
    """A second session waits for a row and gives up after LOCK_TIMEOUT."""
    first, second = connect(), connect()
    try:
        answer(pymssql, first, "CREATE TABLE Held (Id INT PRIMARY KEY, V INT); INSERT Held VALUES (1, 0)")
        held = answer(pymssql, first, "BEGIN TRAN; UPDATE Held SET V = 1 WHERE Id = 1")
        started = time.monotonic()
        refused = answer(pymssql, second, "SET LOCK_TIMEOUT 200; UPDATE Held SET V = 2 WHERE Id = 1")
        waited = time.monotonic() - started
        answer(pymssql, first, "ROLLBACK")
        after = answer(pymssql, second, "UPDATE Held SET V = 3 WHERE Id = 1; SELECT V FROM Held")
        answer(pymssql, first, "DROP TABLE Held")
        good = held == [] and refused == 1222 and waited < 15 and isinstance(after, list) and after[-1:] == [[[3]]]
        return None if good else f"held {held!r}, refused {refused!r} after {waited:.1f} s, then {after!r}"
    finally:
        first.close()
        second.close()


def run_cases(pymssql, connect, only):
    results = {}
    connection = connect()
    try:
        for case in CASES:
            # The batches build on each other: --only picks what is reported.
            problem = judge(case, answer(pymssql, connection, case[1]))
            if only is None or only in case[0]:
                results[case[0]] = "passed" if problem is None else "failed: " + problem
    finally:
        connection.close()
    if only is None or only in "lock timeout":
        problem = locks(pymssql, connect)
        results["lock timeout"] = "passed" if problem is None else "failed: " + problem
    return results


class Ramsql:
    def __init__(self, binary):
        self.process = subprocess.Popen([str(binary), "--serve", "--memory", "--insecure-local", "--port", "0", "--mssql-port", "0",
                                         "--workers", "2"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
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

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


def on_ramsql(pymssql, binary, only):
    server = Ramsql(binary)
    try:
        def connect():
            return pymssql.connect(server="127.0.0.1", port=str(server.port), user="ramsql", password="", database="ramsql",
                                   autocommit=True, login_timeout=10, timeout=60, tds_version="7.4", charset="UTF-8")

        results = run_cases(pymssql, connect, only)
        results["server"] = "passed" if server.process.poll() is None else "failed: RAMSQL ended: " + "".join(server.errors)[-2000:]
        return results
    finally:
        server.close()


def on_reference(pymssql, value, only):
    url = urlparse(value)
    if url.scheme != "mssql" or not url.hostname or not url.port:
        raise SystemExit("RAMSQL_MSSQL_REFERENCE is not mssql://user:password@host:port")

    def connect(database):
        return pymssql.connect(server=url.hostname, port=str(url.port), user=unquote(url.username or ""), password=unquote(url.password or ""),
                               database=database, autocommit=True, login_timeout=30, timeout=60, tds_version="7.4", charset="UTF-8")

    name = f"ramsql_tsql_{uuid.uuid4().hex[:12]}"
    master = connect("master")
    try:
        cursor = master.cursor()
        cursor.execute(f"CREATE DATABASE {name}")
        try:
            return run_cases(pymssql, lambda: connect(name), only)
        finally:
            cursor.execute(f"ALTER DATABASE {name} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE {name}")
    finally:
        master.close()


def outcome(run):
    try:
        cases = run()
    except Exception as error:  # noqa: BLE001 (the driver's or the server's)
        return {"status": "failed", "reason": f"{type(error).__name__}: {error}"[:3000]}
    failed = [name for name, state in cases.items() if state != "passed"]
    return {"status": "failed" if failed or not cases else "passed", "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--only", help="report only the cases whose name contains this")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    reference = os.environ.get("RAMSQL_MSSQL_REFERENCE")
    report = {"suite": "tsql-dialect", "required": REQUIRED}
    try:
        import pymssql
    except ImportError as error:
        reason = {"status": "skipped", "reason": f"pymssql is not installed ({error})"}
        report.update(reference=reason, ramsql=reason)
    else:
        report["driver"] = f"pymssql {pymssql.__version__}"
        if reference:
            report["reference"] = outcome(lambda: on_reference(pymssql, reference, args.only))
        else:
            report["reference"] = {"status": "skipped", "reason": "RAMSQL_MSSQL_REFERENCE is not set"}
        report["ramsql"] = outcome(lambda: on_ramsql(pymssql, binary, args.only))
    problems = []
    for side, name in (("reference", "SQL Server"), ("ramsql", "RAMSQL")):
        entry = report[side]
        cases = entry.get("cases", {})
        passed = sum(state == "passed" for state in cases.values())
        print(f"T-SQL on {name}: {entry['status']} {entry.get('reason', '')} ({passed} of {len(cases)} cases passed)", flush=True)
        for case, state in cases.items():
            if state != "passed":
                print(f"  {case}: {state}", flush=True)
        if entry["status"] == "failed" or (entry["status"] == "skipped" and REQUIRED):
            problems.append(f"{name}: {entry['status']}")
    report["pass"] = not problems and report["ramsql"]["status"] == "passed"
    report["problems"] = problems
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if problems:
        raise SystemExit("failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
