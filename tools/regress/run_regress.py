"""PostgreSQL 18.7 regression suite against RamSQL: the postgres_compatibility gate's suite.

Runs PostgreSQL's unchanged pg_regress parallel_schedule against a RamSQL server,
then requires every in-scope file (compatibility/regress-scope.json) to match one
of PostgreSQL's expected outputs exactly, after the scope file's masks are applied
to both sides (EXPLAIN output; row order of results without a top-level ORDER BY).
Out-of-scope files still run, because later files use what they create.

    sig build -Dregress-helpers=true -Doptimize=ReleaseSafe
    python tools/regress/run_regress.py --binary sig-out/bin/ramsql \
        --pg-bin /usr/lib/postgresql/18/bin --pg-regress .../pg_regress \
        --regress-dir postgresql-18.7/src/test/regress --work regress-work

The suite runs against a TEST BUILD of RamSQL (-Dregress-helpers=true, never
a release build): several files load PostgreSQL's test library
(`CREATE FUNCTION ... AS '$libdir/regress.so' LANGUAGE C`), whose functions
that build runs as ZPM's pure-Sig helpers (zpm src/core/sql/regress_helpers.sig,
after src/test/regress/regress.c). A product build refuses LANGUAGE C (58P01);
the report's "regress_helpers" says which binary ran (see the scope file).

Exit status 0 only when every in-scope file matches. The JSON report lists each
file's status and the share of expected lines matched (progress, not the gate).
"""
import argparse
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
SCOPE = ROOT / "compatibility" / "regress-scope.json"
ROWS = re.compile(r"^\(\d+ rows?\)$")
EXPLAIN = re.compile(r"^\s*explain\b", re.IGNORECASE)
# The suite's helper functions that run EXPLAIN and return (filtered) plan text or planner row estimates.
PLAN_WRAPPER = re.compile(r"^\s*\(?\s*select\b.*\b(check_estimated_rows|explain_[a-z_]+)\s*\(", re.IGNORECASE)
# A statement's last echoed line: it ends with ';', maybe with a comment after it.
STATEMENT_END = re.compile(r";\s*(--.*)?$")
ERROR_TAIL = re.compile(r"^(DETAIL|HINT|CONTEXT|LINE \d+|QUERY|WHERE):?|^\s*\^$")


def free_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def probe_regress_helpers(pg_bin, port, libdir, env):
    """Whether the server runs the regression library's helpers (a -Dregress-helpers=true build)."""
    library = str(libdir / "regress.so").replace("'", "''")
    # In a transaction that rolls back: the suite's database keeps no trace.
    probe = (f"BEGIN; CREATE FUNCTION regress_helpers_probe() RETURNS boolean AS '{library}', 'test_atomic_ops' "
             "LANGUAGE C; SELECT regress_helpers_probe(); ROLLBACK;")
    result = subprocess.run([str(Path(pg_bin) / "psql"), "-X", "-q", "-A", "-t", "-h", "127.0.0.1", "-p", str(port),
                             "-U", "ramsql", "-d", "regression", "-v", "ON_ERROR_STOP=1", "-c", probe],
                            env=env, capture_output=True, text=True, timeout=60)
    return result.returncode == 0 and "t" in result.stdout.split()


def mask_explain(lines):
    """Drop the output block of each EXPLAIN statement, or SELECT of a plan helper (statement text stays)."""
    out, index = [], 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        if not (EXPLAIN.match(line) or PLAN_WRAPPER.match(line)):
            continue
        # The echoed statement continues until the line that ends it.
        while not STATEMENT_END.search(line) and index < len(lines):
            line = lines[index]
            out.append(line)
            index += 1
        # Its output: a result table ending in "(N rows)", or an error with its detail lines.
        start = index
        while index < len(lines):
            current = lines[index]
            if ROWS.match(current):
                index += 1
                break
            if current.startswith("ERROR:"):
                index += 1
                while index < len(lines) and ERROR_TAIL.match(lines[index]):
                    index += 1
                break
            index += 1
        else:
            index = start
        out.append("<EXPLAIN output masked>")
    return out


SEPARATOR = re.compile(r"^-+(\+-+)*$")
STATEMENT_NOISE = re.compile(r"^(NOTICE|WARNING|INFO|DETAIL|HINT|CONTEXT):")
ORDER_BY = re.compile(r"\border\s+by\b", re.IGNORECASE)


def top_level_sql(text):
    """Statement text with string literals, comments and every parenthesised part removed."""
    text = re.sub(r"--[^\n]*", " ", text)
    text = re.sub(r"'(?:[^']|'')*'", "''", text)
    text = re.sub(r"\$([A-Za-z_]*)\$.*?\$\1\$", " ", text, flags=re.DOTALL)
    while True:
        stripped = re.sub(r"\([^()]*\)", " ", text)
        if stripped == text:
            return text
        text = stripped


def statement_before(lines, header):
    """Echoed statement text of the result table whose header is lines[header], or None (meta-command output)."""
    end = header - 1
    while end >= 0 and (not lines[end].strip() or STATEMENT_NOISE.match(lines[end])):
        end -= 1
    if end < 0 or not lines[end].rstrip().endswith(";"):
        return None
    start = end
    while start > 0:
        previous = lines[start - 1]
        if (not previous.strip() or previous.rstrip().endswith(";") or ROWS.match(previous)
                or previous.startswith(("ERROR:", "\\")) or STATEMENT_NOISE.match(previous)):
            break
        start -= 1
    return "\n".join(lines[start:end + 1])


def is_table_header(header, separator):
    """psql's aligned header: the separator's '+' sit under the header's '|', and the header is no SQL comment."""
    if not SEPARATOR.match(separator) or not header.strip() or header.lstrip().startswith("--"):
        return False
    if len(header.rstrip()) > len(separator):
        return False
    return all(position < len(header) and header[position] == "|"
               for position, char in enumerate(separator) if char == "+")


def unordered_tables(lines):
    """(first data line, end) of each result table whose statement has no top-level ORDER BY.

    PostgreSQL promises no row order without ORDER BY, and RamSQL keeps an updated
    row in its slot where PostgreSQL's heap appends it (owner's decision 2026-12-20:
    such tables compare as row multisets; every run reports how many it reordered)."""
    tables, index = [], 1
    while index < len(lines):
        if is_table_header(lines[index - 1], lines[index]):
            end = index + 1
            while end < len(lines) and lines[end] and not ROWS.match(lines[end]):
                end += 1
            if end < len(lines) and ROWS.match(lines[end]):
                statement = statement_before(lines, index - 1)
                if statement is not None and not ORDER_BY.search(top_level_sql(statement)):
                    tables.append((index + 1, end))
                index = end
        index += 1
    return tables


def table_rows(lines, start, end):
    """Rows of a result table; a row psql wraps ('+' at the end of a line) stays one row."""
    rows, current = [], []
    for line in lines[start:end]:
        current.append(line)
        if not line.endswith("+"):
            rows.append(tuple(current))
            current = []
    if current:
        rows.append(tuple(current))
    return rows


def mask_row_order(lines):
    """Sort the rows of every unordered result table; returns (lines, sorted tables' original rows)."""
    out, originals, previous = [], [], 0
    for start, end in unordered_tables(lines):
        rows = table_rows(lines, start, end)
        out.extend(lines[previous:start])
        out.extend(line for row in sorted(rows) for line in row)
        originals.append(rows)
        previous = end
    out.extend(lines[previous:])
    return out, originals


def expected_files(regress_dir, name):
    expected = Path(regress_dir) / "expected"
    first = expected / f"{name}.out"
    alternatives = sorted(expected.glob(f"{name}_[0-9].out"))
    return [path for path in [first, *alternatives] if path.exists()]


def compare(regress_dir, results_dir, name):
    result_path = Path(results_dir) / f"{name}.out"
    if not result_path.exists():
        return "missing", 0.0, 0
    result, result_tables = mask_row_order(mask_explain(result_path.read_text(errors="replace").splitlines()))
    best, best_reordered = 0.0, 0
    for path in expected_files(regress_dir, name):
        expected, expected_tables = mask_row_order(mask_explain(path.read_text(errors="replace").splitlines()))
        # Tables the rule reordered: same rows as PostgreSQL's table in the same place, other order.
        reordered = sum(1 for mine, theirs in zip(result_tables, expected_tables)
                        if mine != theirs and sorted(mine) == sorted(theirs))
        if expected == result:
            return "match", 1.0, reordered
        matcher = difflib.SequenceMatcher(None, expected, result, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
        share = matched / max(1, len(expected))
        if share > best:
            best, best_reordered = share, reordered
    return "differs", best, best_reordered


def schedule_tests(regress_dir):
    names = []
    for line in (Path(regress_dir) / "parallel_schedule").read_text().splitlines():
        if line.startswith("test:"):
            names.extend(line.split()[1:])
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", default="sig-out/bin/ramsql")
    parser.add_argument("--pg-bin", required=True, help="directory holding psql")
    parser.add_argument("--pg-regress", required=True)
    parser.add_argument("--regress-dir", required=True, help="postgresql-18.7/src/test/regress")
    parser.add_argument("--work", default="regress-work")
    parser.add_argument("--ramsql-arg", action="append", default=[])
    parser.add_argument("--tsearch-data", help="PostgreSQL's share/tsearch_data; copied to <work>/tsearch_data, where RamSQL opens dictionary files")
    parser.add_argument("--cluster", action="store_true",
                        help="run a database cluster (CREATE DATABASE works) and the suite in its database regression")
    parser.add_argument("--report", help="write the JSON report here")
    parser.add_argument("--compare-only", action="store_true", help="re-compare an existing run in --work")
    args = parser.parse_args()

    scope = json.loads(SCOPE.read_text())
    out_of_scope = scope["out_of_scope"]
    work = Path(args.work).resolve()
    regress_dir = Path(args.regress_dir).resolve()
    tests = schedule_tests(regress_dir)
    unknown = sorted(set(out_of_scope) - set(tests))
    if unknown:
        sys.exit(f"regress-scope.json names files the schedule does not have: {unknown}")

    if not args.compare_only:
        shutil.rmtree(work, ignore_errors=True)
        (work / "lib").mkdir(parents=True)
        if args.tsearch_data:
            shutil.copytree(args.tsearch_data, work / "tsearch_data")
        port = free_port()
        log = (work / "ramsql.log").open("wb")
        # A cluster serves PostgreSQL's protocol only.
        mode = (["--database-cluster", "--auth-user", "ramsql"] if args.cluster
                else ["--mysql-port", "0", "--mssql-port", "0"])
        server = subprocess.Popen([str(Path(args.binary).resolve()), "--serve", "--data", str(work / "ramsql.wal"),
                                   "--create-data", "--port", str(port), *mode,
                                   "--insecure-local", "--capacity", "auto", *args.ramsql_arg],
                                  stdout=log, stderr=subprocess.STDOUT, cwd=work)
        try:
            deadline = time.monotonic() + 60
            while True:
                if server.poll() is not None:
                    sys.exit(f"RamSQL exited with {server.returncode} before accepting connections")
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        sys.exit("RamSQL did not accept connections")
                    time.sleep(0.1)
            env = dict(os.environ, PGTZ="UTC")
            if args.cluster:
                subprocess.run([str(Path(args.pg_bin) / "psql"), "-X", "-h", "127.0.0.1", "-p", str(port), "-U", "ramsql",
                                "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", "CREATE DATABASE regression"],
                               env=env, check=True, timeout=60)
            regress_helpers = probe_regress_helpers(args.pg_bin, port, work / "lib", env)
            if not regress_helpers:
                print("warning: this RamSQL binary is not a -Dregress-helpers=true test build; "
                      "files that load regress.so will fail", file=sys.stderr)
            # The database exists already: pg_regress uses it instead of creating "regression".
            with (work / "pg_regress.log").open("wb") as output:
                subprocess.run([args.pg_regress, "--use-existing", "--host=127.0.0.1", f"--port={port}",
                                "--user=ramsql", f"--bindir={args.pg_bin}", f"--inputdir={regress_dir}",
                                f"--outputdir={work}", f"--dlpath={work / 'lib'}",
                                f"--schedule={regress_dir / 'parallel_schedule'}", "--max-connections=20"],
                               env=env, stdout=output, stderr=subprocess.STDOUT, timeout=7200)
            crashed = server.poll() is not None
        finally:
            server.terminate()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()
            log.close()
        if crashed:
            print("RamSQL exited during the suite (see ramsql.log)")

    if args.compare_only:
        regress_helpers = None
    files, matched_in_scope, in_scope = {}, 0, 0
    total_share, reordered_tables = 0.0, 0
    for name in tests:
        status, share, reordered = compare(regress_dir, work / "results", name)
        scoped = name not in out_of_scope
        files[name] = dict(status=status, share=round(share, 4), in_scope=scoped, row_order_masked=reordered)
        if scoped:
            in_scope += 1
            total_share += share
            matched_in_scope += status == "match"
            reordered_tables += reordered
    report = dict(suite=scope["suite"], regress_helpers=regress_helpers, in_scope=in_scope, out_of_scope=len(out_of_scope),
                  in_scope_matching=matched_in_scope, in_scope_line_share=round(total_share / max(1, in_scope), 4),
                  row_order_masked_tables=reordered_tables, passed=matched_in_scope == in_scope, files=files)
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "files"}))
    for name, entry in files.items():
        if entry["in_scope"] and entry["status"] != "match":
            print(f"  {entry['status']:8} {entry['share']:.0%}  {name}")
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
