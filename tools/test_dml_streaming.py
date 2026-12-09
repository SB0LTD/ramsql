"""Data-modifying statements whose source outgrows the query workspace.

INSERT ... SELECT, CREATE TABLE AS and ORDER BY sources read their first
FROM item in windows inside one statement (ZPM sourceRowBatches), so a
small --work-rows does not bound how many rows they write. Every shape
runs at --rows rows (50,000 by default) against a server started with
--work-rows 1024, over psycopg, and its result is checked against values
computed here. Also checked: statement atomicity (unique and CHECK
violations deep in the source, ROLLBACK), triggers, serial defaults, the
same table as source and target, COPY FROM, and which shapes still keep
the 54000 refusal. Timings are reported per statement; no throughput claim.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time

import psycopg

from test_postgres_compat import running_ramsql


def fingerprint(db, table):
    row = db.execute(f"SELECT count(*), coalesce(sum(id), 0), coalesce(sum(g), 0), "
                     f"coalesce(sum(length(v)), 0) FROM {table}").fetchone()
    return tuple(int(value) for value in row)


def expect(ids, text, group):
    ids = list(ids)
    return (len(ids), sum(ids), sum(group(i) for i in ids), sum(len(text(i)) for i in ids))


def run(binary, count, work_rows, memory_budget=None):
    rows = 4 * count + 64
    options = ("--rows", str(rows), "--versions", str(2 * rows), "--tx-writes", str(2 * rows),
               "--work-rows", str(work_rows), "--result-rows", str(work_rows), "--workers", "1")
    if memory_budget:
        options += ("--memory-budget", memory_budget)
    cases = []
    with running_ramsql(binary, extra_arguments=options) as endpoint:
        with psycopg.connect(**{**endpoint, "autocommit": True}, prepare_threshold=None) as db:
            def timed(name, sql, expected_rows=None):
                start = time.monotonic()
                cursor = db.execute(sql)
                elapsed = time.monotonic() - start
                if expected_rows is not None:
                    assert cursor.rowcount == expected_rows, (name, cursor.rowcount, expected_rows)
                cases.append(dict(shape=name, rows=cursor.rowcount, seconds=round(elapsed, 3)))
                return cursor

            def refused(name, sql, sqlstate):
                start = time.monotonic()
                try:
                    db.execute(sql)
                except psycopg.Error as error:
                    assert error.sqlstate == sqlstate, (name, error.sqlstate, str(error))
                    cases.append(dict(shape=name, refused=error.sqlstate, seconds=round(time.monotonic() - start, 3)))
                    return
                raise AssertionError(f"{name} was not refused")

            for table in ("src", "dst", "joined", "u", "u2", "tr", "w", "chk"):
                db.execute(f"CREATE TABLE {table} (id int PRIMARY KEY, v text, g int)")
            db.execute("ALTER TABLE chk ADD CONSTRAINT chk_g CHECK (g < 6)")
            n = count
            row_text = lambda i: f"row {i}"

            timed("INSERT ... SELECT FROM generate_series",
                  f"INSERT INTO src SELECT i, 'row ' || i, i % 7 FROM generate_series(1, {n}) i", n)
            assert fingerprint(db, "src") == expect(range(1, n + 1), row_text, lambda i: i % 7)

            kept = [i for i in range(1, n + 1) if i % 7 != 3]
            timed("INSERT ... SELECT FROM table WHERE, expressions",
                  "INSERT INTO dst SELECT id, v || '/d', g * 3 FROM src WHERE g <> 3", len(kept))
            assert fingerprint(db, "dst") == expect(kept, lambda i: f"row {i}/d", lambda i: 3 * (i % 7))

            timed("INSERT ... SELECT with LEFT JOIN",
                  "INSERT INTO joined SELECT s.id, coalesce(d.v, 'none'), s.g FROM src s LEFT JOIN dst d ON d.id = s.id", n)
            assert fingerprint(db, "joined") == expect(range(1, n + 1),
                                                       lambda i: f"row {i}/d" if i % 7 != 3 else "none", lambda i: i % 7)

            timed("CREATE TABLE AS SELECT FROM table", "CREATE TABLE ctas AS SELECT id, v, g * 2 AS g FROM src", n)
            assert fingerprint(db, "ctas") == expect(range(1, n + 1), row_text, lambda i: 2 * (i % 7))
            timed("CREATE TABLE AS SELECT FROM generate_series",
                  f"CREATE TABLE ctas2 AS SELECT i AS id, 'c' || i AS v, i % 5 AS g FROM generate_series(1, {n}) i", n)
            assert fingerprint(db, "ctas2") == expect(range(1, n + 1), lambda i: f"c{i}", lambda i: i % 5)

            timed("INSERT ... SELECT FROM the same table (Halloween)",
                  f"INSERT INTO src SELECT id + {n}, v, g FROM src", n)
            assert fingerprint(db, "src")[0] == 2 * n
            timed("UPDATE whole table", "UPDATE src SET g = g + 1", 2 * n)
            timed("UPDATE moving keys (Halloween)", f"UPDATE src SET id = id + {10 * n} WHERE id > {n}", n)
            assert db.execute(f"SELECT count(*) FROM src WHERE id > {10 * n}").fetchone()[0] == n
            timed("DELETE many rows", f"DELETE FROM src WHERE id > {10 * n}", n)
            assert fingerprint(db, "src") == expect(range(1, n + 1), row_text, lambda i: i % 7 + 1)

            timed("INSERT ... SELECT ON CONFLICT DO NOTHING",
                  f"INSERT INTO u SELECT i % 1000, 'u' || i, i FROM generate_series(1, {n}) i ON CONFLICT DO NOTHING", 1000)
            assert fingerprint(db, "u") == expect(list(range(1, 1000)) + [0], lambda i: f"u{i if i else 1000}",
                                                  lambda i: i if i else 1000)
            timed("INSERT ... SELECT ON CONFLICT DO UPDATE",
                  "INSERT INTO u SELECT id % 1000, v, g FROM src WHERE id <= 1000 ON CONFLICT (id) DO UPDATE SET v = excluded.v", 1000)
            refused("ON CONFLICT DO UPDATE meeting a key twice",
                    "INSERT INTO u SELECT id % 1000, v, g FROM src ON CONFLICT (id) DO UPDATE SET v = excluded.v", "21000")

            refused("unique violation deep in the source",
                    f"INSERT INTO u2 SELECT i % {n - 1000}, 'x', 0 FROM generate_series(1, {n}) i", "23505")
            assert fingerprint(db, "u2")[0] == 0
            refused("CHECK violation deep in the source",
                    f"INSERT INTO chk SELECT id, v, CASE WHEN id = {n - 7} THEN 9 ELSE (g - 1) % 6 END FROM src", "23514")
            assert fingerprint(db, "chk")[0] == 0

            db.execute("CREATE TABLE q (id serial PRIMARY KEY, v text, g int DEFAULT 42)")
            timed("INSERT ... SELECT into serial defaults", f"INSERT INTO q (v) SELECT 'q' || i FROM generate_series(1, {n}) i", n)
            assert db.execute("SELECT count(*), sum(id), min(g), max(g) FROM q").fetchone() == (n, n * (n + 1) // 2, 42, 42)
            db.execute("CREATE TABLE q2 (id serial PRIMARY KEY, v text, g int)")
            timed("INSERT ... SELECT ... ORDER BY (serial follows the order)",
                  "INSERT INTO q2 (v, g) SELECT v, id FROM src ORDER BY id DESC", n)
            assert db.execute(f"SELECT count(*) FROM q2 WHERE id + g = {n + 1}").fetchone()[0] == n
            timed("CREATE TABLE AS ... ORDER BY", "CREATE TABLE ordered AS SELECT id, v, g FROM src ORDER BY g, id DESC", n)
            assert fingerprint(db, "ordered") == fingerprint(db, "src")
            db.execute("CREATE SEQUENCE seq")
            timed("INSERT ... SELECT nextval(...)", "INSERT INTO w SELECT nextval('seq'), v, g FROM src", n)
            assert db.execute("SELECT count(*), min(id), max(id) FROM w").fetchone() == (n, 1, n)

            db.execute("CREATE TABLE counter (n int)")
            db.execute("INSERT INTO counter VALUES (0)")
            db.execute("CREATE FUNCTION bump() RETURNS trigger LANGUAGE plpgsql AS "
                       "$$BEGIN UPDATE counter SET n = n + 1; NEW.v := upper(NEW.v); RETURN NEW; END$$")
            db.execute("CREATE TRIGGER tr_bump BEFORE INSERT ON tr FOR EACH ROW EXECUTE FUNCTION bump()")
            timed("INSERT ... SELECT with a BEFORE ROW trigger", "INSERT INTO tr SELECT id, v, g FROM src", n)
            assert db.execute("SELECT n FROM counter").fetchone()[0] == n
            assert db.execute("SELECT count(*) FROM tr WHERE v LIKE 'ROW %'").fetchone()[0] == n

            with db.transaction(force_rollback=True):
                timed("INSERT ... SELECT inside a transaction, rolled back", "INSERT INTO chk SELECT id, v, (g - 1) % 6 FROM src", n)
                assert db.execute("SELECT count(*) FROM chk").fetchone()[0] == n
            assert fingerprint(db, "chk")[0] == 0

            # Typed tables are charged to the memory budget at CREATE TABLE: return
            # the finished ones so the probe needs no more memory than its peak.
            db.execute("DROP TABLE joined, u, u2, tr, chk, ctas, ctas2, q, q2, ordered, counter")
            db.execute("CREATE TABLE copied (id int PRIMARY KEY, v text, g int)")
            start = time.monotonic()
            with db.cursor().copy("COPY copied FROM STDIN") as copy:
                for i in range(1, n + 1):
                    copy.write_row((i, f"row {i}", i % 7))
            cases.append(dict(shape="COPY FROM STDIN", rows=n, seconds=round(time.monotonic() - start, 3)))
            assert fingerprint(db, "copied") == expect(range(1, n + 1), row_text, lambda i: i % 7)

            # Shapes that still hold their source or output whole.
            refused("INSERT ... SELECT ... LIMIT", f"INSERT INTO w SELECT id + {n}, v, g FROM src LIMIT {n}", "54000")
            refused("INSERT ... SELECT DISTINCT", f"INSERT INTO w SELECT DISTINCT id + {n}, v, g FROM src", "54000")
            refused("INSERT ... RETURNING many rows", f"INSERT INTO w SELECT id + {n}, v, g FROM src RETURNING id", "54000")
            refused("UPDATE ... FROM a large source", "UPDATE dst SET g = s.g FROM src s WHERE s.id = dst.id", "54000")
            refused("DELETE ... USING a large source", "DELETE FROM dst USING src s WHERE s.id = dst.id", "54000")
            refused("MERGE from a large source",
                    "MERGE INTO dst USING src s ON s.id = dst.id WHEN MATCHED THEN UPDATE SET g = s.g", "54000")
            assert db.execute("SELECT count(*) FROM w").fetchone()[0] == n
    return dict(rows=count, work_rows=work_rows, cases=cases, passed=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--rows", type=int, default=50000)
    parser.add_argument("--work-rows", type=int, default=1024)
    parser.add_argument("--memory-budget", help="server --memory-budget (default: the machine's available memory)")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    caps = json.loads(subprocess.check_output([str(binary), "--capabilities"], text=True))
    assert caps["tables"] >= 16 and caps["columns"] >= 3
    assert args.rows > 4 * args.work_rows, "the source must outgrow the workspace"
    report = dict(scope="functional correctness; timings are informative", passed=False)
    with binary.open("rb") as source:
        report["binary_sha256"] = hashlib.file_digest(source, "sha256").hexdigest()
    try:
        report.update(run(binary, args.rows, args.work_rows, args.memory_budget))
        report["passed"] = True
    finally:
        if args.report is not None:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
