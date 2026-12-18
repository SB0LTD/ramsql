"""PostgreSQL 18.7 regression suite against RamSQL: the postgres_compatibility gate's suite.

Runs PostgreSQL's unchanged pg_regress parallel_schedule against a RamSQL server,
then requires every in-scope file (compatibility/regress-scope.json) to match one
of PostgreSQL's expected outputs exactly, after the scope file's masks are applied
to both sides. Out-of-scope files still run, because later files use what they
create.

    python tools/regress/run_regress.py --binary sig-out/bin/ramsql \
        --pg-bin /usr/lib/postgresql/18/bin --pg-regress .../pg_regress \
        --regress-dir postgresql-18.7/src/test/regress --work regress-work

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
ERROR_TAIL = re.compile(r"^(DETAIL|HINT|CONTEXT|LINE \d+|QUERY|WHERE):?|^\s*\^$")


def free_port():
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def mask_explain(lines):
    """Drop the output block of each EXPLAIN statement, or SELECT of a plan helper (statement text stays)."""
    out, index = [], 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        if not (EXPLAIN.match(line) or PLAN_WRAPPER.match(line)):
            continue
        # The echoed statement continues until a line ending with ';'.
        while not line.rstrip().endswith(";") and index < len(lines):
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


def expected_files(regress_dir, name):
    expected = Path(regress_dir) / "expected"
    first = expected / f"{name}.out"
    alternatives = sorted(expected.glob(f"{name}_[0-9].out"))
    return [path for path in [first, *alternatives] if path.exists()]


def compare(regress_dir, results_dir, name):
    result_path = Path(results_dir) / f"{name}.out"
    if not result_path.exists():
        return "missing", 0.0
    result = mask_explain(result_path.read_text(errors="replace").splitlines())
    best = 0.0
    for path in expected_files(regress_dir, name):
        expected = mask_explain(path.read_text(errors="replace").splitlines())
        if expected == result:
            return "match", 1.0
        matcher = difflib.SequenceMatcher(None, expected, result, autojunk=False)
        matched = sum(block.size for block in matcher.get_matching_blocks())
        best = max(best, matched / max(1, len(expected)))
    return "differs", best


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
        server = subprocess.Popen([str(Path(args.binary).resolve()), "--serve", "--data", str(work / "ramsql.wal"),
                                   "--create-data", "--port", str(port), "--mysql-port", "0", "--mssql-port", "0",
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
            # RamSQL serves one database: pg_regress uses it instead of creating "regression".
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

    files, matched_in_scope, in_scope = {}, 0, 0
    total_share = 0.0
    for name in tests:
        status, share = compare(regress_dir, work / "results", name)
        scoped = name not in out_of_scope
        files[name] = dict(status=status, share=round(share, 4), in_scope=scoped)
        if scoped:
            in_scope += 1
            total_share += share
            matched_in_scope += status == "match"
    report = dict(suite=scope["suite"], in_scope=in_scope, out_of_scope=len(out_of_scope),
                  in_scope_matching=matched_in_scope, in_scope_line_share=round(total_share / max(1, in_scope), 4),
                  passed=matched_in_scope == in_scope, files=files)
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({key: value for key, value in report.items() if key != "files"}))
    for name, entry in files.items():
        if entry["in_scope"] and entry["status"] != "match":
            print(f"  {entry['status']:8} {entry['share']:.0%}  {name}")
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
