"""Install a release package as a user does, and log in for the first time.

  python tools/test_package_install.py --input DIR --target SLUG --revision SHA

DIR holds the archive and its artifact record (tools/package_release.py).
Follows docs/GUIDE.md "Authenticated persistent server" with nothing but the
package: unpack the archive, create a verifier with the packaged helper, start
the packaged server on a new data file, log in with psycopg (libpq), write,
stop it, start it again without --create-data and read the rows back. A wrong
password must be refused, and the packaged version must be the source's.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_release import sha256, verify_package  # noqa: E402
from release_matrix import source_version, target  # noqa: E402

WINDOWS = os.name == "nt"
PASSWORD = "first-login-test-only"
ROWS = [(1, "sensor-a"), (2, None), (3, "h\u00e9llo")]
assertions = 0


def check(ok, message):
    global assertions
    assertions += 1
    if not ok:
        raise AssertionError(message)


def unpack(archive, directory):
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as source:
            source.extractall(directory)
    else:
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(directory, filter="data")
    roots = list(directory.iterdir())
    check(len(roots) == 1 and roots[0].is_dir(), f"the archive must hold one directory: {roots}")
    return roots[0]


class Server:
    """The packaged server on an OS-assigned port, started as the guide says."""

    def __init__(self, program, folder, *extra):
        self.command = [str(program), "--data", "ramsql.wal", *extra, "--rows", "4096", "--versions", "8192",
                        "--auth-user", "postgres", "--auth-verifier-file", "postgres.verifier", "--port", "0"]
        self.folder = folder
        self.errors = []

    def __enter__(self):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
        self.process = subprocess.Popen(self.command, cwd=self.folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                        creationflags=flags)
        lines = queue.Queue()

        def output():
            for line in self.process.stdout:
                lines.put(line)
            lines.put(None)
        self.readers = [threading.Thread(target=output, daemon=True),
                        threading.Thread(target=lambda: self.errors.extend(self.process.stderr), daemon=True)]
        for reader in self.readers:
            reader.start()
        try:
            line = lines.get(timeout=60)
            match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line or "")
            check(match is not None, f"the packaged server did not start: {line!r} {self.errors!r}")
            self.port = int(match.group(1))
        except BaseException:
            self.kill()
            raise
        return self

    def stop(self):
        if WINDOWS:
            os.kill(self.process.pid, signal.CTRL_BREAK_EVENT)
        else:
            self.process.send_signal(signal.SIGTERM)
        status = self.process.wait(timeout=60)
        check(status == 0, f"the server stopped with status {status}: {self.errors!r}")

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=30)
        for reader in self.readers:
            reader.join(timeout=5)

    def __exit__(self, *exc):
        self.kill()


def login(psycopg, port, password=PASSWORD):
    return psycopg.connect(host="127.0.0.1", port=port, user="postgres", password=password, dbname="ramsql",
                           sslmode="disable", connect_timeout=30, autocommit=True)


def install_and_log_in(psycopg, archive, entry, work):
    folder = unpack(archive, work)
    program = folder / entry["binary"]
    version = subprocess.check_output([str(program), "--version"], text=True, timeout=60).strip()
    check(version == f"ramsql {source_version()}", f"the package says {version!r}, the source is {source_version()}")
    json.loads(subprocess.check_output([str(program), "--capabilities"], text=True, timeout=60))
    created = subprocess.run([sys.executable, "create_verifier.py", "--output", "postgres.verifier", "--password-stdin"],
                             cwd=folder, input=PASSWORD + "\n", text=True, capture_output=True, timeout=60)
    check(created.returncode == 0, f"create_verifier.py failed: {created.stderr}")
    with Server(program, folder, "--create-data") as server:
        with login(psycopg, server.port) as db:
            db.execute("CREATE TABLE readings (id INT PRIMARY KEY, label TEXT)")
            for row in ROWS:
                db.execute("INSERT INTO readings VALUES (%s, %s)", row)
            check(db.execute("SELECT id, label FROM readings ORDER BY id").fetchall() == ROWS, "wrong rows after the first login")
        try:
            login(psycopg, server.port, "not the password").close()
        except psycopg.OperationalError as error:
            check("password authentication failed" in str(error), f"unexpected refusal: {error}")
        else:
            raise AssertionError("a wrong password was accepted")
        server.stop()
    with Server(program, folder) as server:
        with login(psycopg, server.port) as db:
            check(db.execute("SELECT id, label FROM readings ORDER BY id").fetchall() == ROWS, "the rows did not survive a restart")
        server.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    import psycopg
    entry = target(args.target)
    if entry["kind"] != "hosted":
        parser.error("only hosted packages install on this system")
    checked = verify_package(args.input, args.target, args.revision)
    archive = args.input / checked["archive"]
    with tempfile.TemporaryDirectory(prefix="ramsql-install-", ignore_cleanup_errors=True) as directory:
        install_and_log_in(psycopg, archive.resolve(), entry, Path(directory))
    result = {"suite": "package-install", "passed": True, "target": args.target, "assertions": assertions,
              "archive_sha256": sha256(archive.read_bytes()), "image_sha256": sha256(checked["binary"])}
    print(json.dumps(result))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
