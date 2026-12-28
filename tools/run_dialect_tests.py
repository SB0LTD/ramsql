"""Run the MySQL and SQL Server client and dialect tests that exist.

  python tools/run_dialect_tests.py list
  python tools/run_dialect_tests.py run --binary PATH --reports DIR

Each test is called as `python tools/<name> --binary PATH --report FILE`. What
else it needs is in the environment:

  RAMSQL_REQUIRE_CLIENTS=1   a missing driver or reference server is a failure
  RAMSQL_CLIENTS_*           drivers (tools/install_client_drivers.py)
  RAMSQL_MYSQL_REFERENCE     mysql://user:password@host:port, a real MySQL 8
  RAMSQL_MSSQL_REFERENCE     mssql://user:password@host:port, a real SQL Server
                             (its certificate is self-signed)

A test another branch has not added yet is listed as not run. It never counts
as passed.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

TOOLS = Path(__file__).resolve().parent
# name: the reference server it compares with
TESTS = {
    "test_mysql_clients.py": "mysql",
    "test_mysql_dialect.py": "mysql",
    "test_tds_clients.py": "sqlserver",
    "test_tsql_dialect.py": "sqlserver",
}


def present(tools=TOOLS):
    return [name for name in TESTS if (tools / name).is_file()]


def summarize(lines):
    text = "\n".join(lines) + "\n"
    print(text, end="", flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8", newline="\n") as summary:
            summary.write(text)


def list_tests():
    names = present()
    servers = {TESTS[name] for name in names}
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8", newline="\n") as output:
            output.write(f"any={'true' if names else 'false'}\n")
            for server in ("mysql", "sqlserver"):
                output.write(f"{server}={'true' if server in servers else 'false'}\n")
    for name in TESTS:
        if name not in names:
            print(f"::warning title=Not run::tools/{name} does not exist on this commit")
    print("present: " + (", ".join(names) or "none"))


def run_tests(binary, reports):
    names = present()
    reports.mkdir(parents=True, exist_ok=True)
    lines = ["| Client test | Result | Seconds |", "| --- | --- | --- |"]
    failed = []
    for name in TESTS:
        if name not in names:
            lines.append(f"| `{name}` | **not run**: it does not exist on this commit | |")
            continue
        print(f"::group::{name}", flush=True)
        started = time.monotonic()
        status = subprocess.run([sys.executable, str(TOOLS / name), "--binary", str(binary),
                                 "--report", str(reports / f"{Path(name).stem}.json")]).returncode
        print("::endgroup::", flush=True)
        if status != 0:
            failed.append(name)
        lines.append(f"| `{name}` | {'passed' if status == 0 else f'**failed** (exit {status})'} "
                     f"| {time.monotonic() - started:.0f} |")
    summarize(lines)
    if failed:
        raise SystemExit("failed: " + ", ".join(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    run = commands.add_parser("run")
    run.add_argument("--binary", type=Path, required=True)
    run.add_argument("--reports", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "list":
        list_tests()
    else:
        run_tests(args.binary.resolve(strict=True), args.reports)


if __name__ == "__main__":
    main()
