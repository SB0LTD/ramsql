"""Online backup, CHECKPOINT and retirement of checkpoint generations.

  python tools/test_checkpoint_backup.py [--binary PATH] [--fixture PATH]

Online backup: `ramsql --checkpoint-stem STEM --checkpoint-id HEX --backup-to
NEW_STEM` copies the selected image and the complete WAL records of a running
server into a new stem. A single writer inserts consecutive ids while backups
run against generations that rotate (and are retired) underneath them: every
restore must reopen to exactly a prefix of the ids, at least those acknowledged
before the backup started and at most those sent before it finished.

Retirement: superseded generations are removed after each durable selection
and at startup, keeping --checkpoint-keep (default 2). --fixture kills
contract-checkpoint-startup at every retirement boundary (after the scan and
after each removed file) and verifies the reopened database and the files.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
import time

from test_persistence import DurableServer, wal_bytes
from test_server import errors, rows
from test_checkpoint_runtime import CheckpointServer, IDENTITY, selector

RETIRE_EVENTS = 8  # the scan, then seven files of the fixture's generations


def execute(server, sql, expected=None):
    pg = server.connect()
    try:
        return rows(pg.ok(sql, expected))
    finally:
        pg.close()


def generations(stem):
    """Generation numbers with any file of the stem, and temporaries."""
    found = {}
    for path in stem.parent.iterdir():
        match = re.fullmatch(re.escape(stem.name) + r"\.g(\d+)\.(image|wal|manifest)(\.pending)?", path.name)
        if match:
            found.setdefault(int(match.group(1)), set()).add(match.group(2) + (match.group(3) or ""))
    return found


def bootstrap(binary, root, name, statements):
    original = root / f"{name}.wal"
    stem = root / name
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        for sql in statements:
            execute(server, sql)
    created = subprocess.run([str(binary), "--data", str(original), "--bootstrap-checkpoint",
                              "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
                             capture_output=True, text=True, timeout=60)
    assert created.returncode == 0, created.stderr
    return stem


def backup(binary, stem, target):
    result = subprocess.run([str(binary), "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY,
                             "--backup-to", str(target)], capture_output=True, text=True, timeout=120)
    match = re.search(r"RAMSQL online backup complete \(generation (\d+), sequence (\d+)\)", result.stdout)
    return result, match


def online_backup(binary, root):
    stem = bootstrap(binary, root, "online", ("CREATE TABLE journal (id INT PRIMARY KEY, note TEXT)",))
    sent = [0]
    acknowledged = [0]
    stop = threading.Event()
    failure = []

    def writer(server):
        pg = server.connect()
        try:
            while not stop.is_set():
                value = sent[0] + 1
                sent[0] = value
                messages = pg.query(f"INSERT INTO journal VALUES ({value}, repeat('x', {value % 97}))")
                if errors(messages):
                    failure.append(errors(messages))
                    return
                acknowledged[0] = value
        finally:
            pg.close()

    results = []
    # Rotate every 5 commits and keep only the selected generation, so
    # generations rotate and are retired while each backup copies them.
    options = ("--workers", "2", "--checkpoint-every", "5", "--checkpoint-keep", "1")
    with CheckpointServer(binary, stem, storage_options=options) as server:
        thread = threading.Thread(target=writer, args=(server,), daemon=True)
        thread.start()
        try:
            for attempt in range(6):
                time.sleep(0.2)
                before = acknowledged[0]
                target = root / f"online-backup-{attempt}"
                result, match = backup(binary, stem, target)
                after = sent[0]
                assert result.returncode == 0 and match, (result.stdout, result.stderr)
                results.append((target, before, after, int(match.group(1)), int(match.group(2))))
                assert not failure, failure
        finally:
            stop.set()
            thread.join(timeout=30)
        assert not failure, failure
        # The source keeps working, and its own selection is unaffected.
        execute(server, "SELECT count(*) > 0 FROM journal", [["t"]])
        live_generation = selector(stem)
    total = acknowledged[0]
    assert live_generation >= 3, live_generation
    for target, before, after, generation, sequence in results:
        assert selector(target) == generation
        with CheckpointServer(binary, target, storage_options=("--workers", "1", "--checkpoint-keep", "0")) as server:
            ids = [int(row[0]) for row in execute(server, "SELECT id FROM journal ORDER BY id")]
            assert ids == list(range(1, len(ids) + 1)), f"{target.name}: not a prefix of the commit order"
            assert before <= len(ids) <= after, (target.name, before, len(ids), after)
            execute(server, f"SELECT count(*) FROM journal WHERE note <> repeat('x', id % 97)", [["0"]])
            # The copy is an independent database at that point.
            execute(server, "INSERT INTO journal VALUES (-1, 'restored')")
        with CheckpointServer(binary, target, storage_options=("--workers", "1")) as server:
            execute(server, "SELECT count(*) FROM journal", [[str(len(ids) + 1)]])
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, "SELECT count(*), max(id) FROM journal", [[str(total), str(total)]])
    return {"backups": len(results), "rows_written": total, "source_generation": live_generation,
            "backup_windows": [[r[1], r[2]] for r in results]}


def offline_and_refusals(binary, root):
    stem = bootstrap(binary, root, "stopped", ("CREATE TABLE t (id INT PRIMARY KEY)", "INSERT INTO t VALUES (1)"))
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, "INSERT INTO t VALUES (2)")
    files = {path.name: path.read_bytes() for path in root.iterdir() if path.name.startswith("stopped.")}
    target = root / "stopped-copy"
    result, match = backup(binary, stem, target)
    assert result.returncode == 0 and match and match.group(1) == "1", result.stderr
    # A backup never changes the source.
    assert files == {path.name: path.read_bytes() for path in root.iterdir() if path.name.startswith("stopped.")}
    assert target.with_suffix(".g1.image").read_bytes() == stem.with_suffix(".g1.image").read_bytes()
    # The backup copies the records; a killed server leaves its zero WAL reserve.
    assert wal_bytes(target.with_suffix(".g1.wal")) == wal_bytes(stem.with_suffix(".g1.wal"))
    with CheckpointServer(binary, target, storage_options=("--workers", "1")) as server:
        execute(server, "SELECT id FROM t ORDER BY id", [["1"], ["2"]])
    again, _ = backup(binary, stem, target)
    assert again.returncode != 0 and "BackupTargetExists" in again.stderr, again.stderr
    same, _ = backup(binary, stem, stem)
    assert same.returncode != 0
    wrong = subprocess.run([str(binary), "--checkpoint-stem", str(stem), "--checkpoint-id", "ff" * 16,
                            "--backup-to", str(root / "wrong-copy")], capture_output=True, text=True, timeout=60)
    assert wrong.returncode != 0 and "CheckpointDatabaseMismatch" in wrong.stderr, wrong.stderr
    assert not any(path.name.startswith("wrong-copy") for path in root.iterdir())
    return {"refusals": 3}


def checkpoint_and_retirement(binary, root):
    stem = bootstrap(binary, root, "retire", ("CREATE TABLE t (id INT PRIMARY KEY)",))
    keep_all = ("--workers", "1", "--checkpoint-keep", "0")
    with CheckpointServer(binary, stem, storage_options=keep_all) as server:
        execute(server, "CHECKPOINT")
        assert selector(stem) == 1  # nothing logged since generation 1
        for value in range(1, 5):
            execute(server, f"INSERT INTO t VALUES ({value})")
            execute(server, "CHECKPOINT")
            assert selector(stem) == value + 1
        execute(server, "CHECKPOINT")
        assert selector(stem) == 5
    assert sorted(generations(stem)) == [1, 2, 3, 4, 5]
    # Startup retires what an earlier run (or a killed one) left.
    (root / "retire.g2.wal.pending").write_bytes(b"")
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        assert generations(stem) == {4: {"image", "wal"}, 5: {"image", "wal"}}
        execute(server, "INSERT INTO t VALUES (5)")
        execute(server, "CHECKPOINT")
        assert selector(stem) == 6
        assert generations(stem) == {5: {"image", "wal"}, 6: {"image", "wal"}}
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-keep", "3",
                                                         "--checkpoint-every", "1")) as server:
        for value in range(6, 9):
            execute(server, f"INSERT INTO t VALUES ({value})")
        assert selector(stem) == 9
        assert sorted(generations(stem)) == [7, 8, 9]
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-keep", "1")) as server:
        assert sorted(generations(stem)) == [9]
        execute(server, "SELECT id FROM t ORDER BY id", [[str(i)] for i in range(1, 9)])
    bad = subprocess.run([str(binary), "--serve", "--insecure-local", "--port", "0", "--checkpoint-stem", str(stem),
                          "--checkpoint-id", IDENTITY, "--checkpoint-keep", "65"], capture_output=True, text=True, timeout=30)
    assert bad.returncode != 0 and "RAMSQL postgres" not in bad.stdout
    return {"checkpoint_statements": 7}


def retirement_kills(fixture, root):
    for boundary in range(1, RETIRE_EVENTS + 1):
        stem = root / f"retire-kill-{boundary}"
        seeded = subprocess.run([str(fixture), "retire_seed", str(stem), "0"], capture_output=True, text=True, timeout=60)
        assert seeded.returncode == 0, seeded.stderr
        assert selector(stem) == 4
        with subprocess.Popen([str(fixture), "retire_fault", str(stem), str(boundary)],
                              stderr=subprocess.PIPE, text=True) as process:
            result = queue.Queue()
            reader = threading.Thread(target=lambda: result.put(process.stderr.readline()), daemon=True)
            reader.start()
            try:
                line = result.get(timeout=30).strip()
                assert line.startswith(f"CHECKPOINT_RETIRE_BOUNDARY {boundary} "), line
                assert process.poll() is None
            finally:
                process.kill()
                process.wait(timeout=10)
                reader.join(timeout=2)
        verified = subprocess.run([str(fixture), "retire_verify", str(stem), str(boundary)],
                                  capture_output=True, text=True, timeout=60)
        assert verified.returncode == 0, verified.stderr
        assert f"CHECKPOINT_RETIRE_RECOVERED {boundary} " in verified.stderr, verified.stderr
        assert selector(stem) == 5
    # No ninth boundary: the fixture's retirement has exactly eight.
    stem = root / "retire-kill-none"
    seeded = subprocess.run([str(fixture), "retire_seed", str(stem), "0"], capture_output=True, text=True, timeout=60)
    assert seeded.returncode == 0, seeded.stderr
    unreached = subprocess.run([str(fixture), "retire_fault", str(stem), str(RETIRE_EVENTS + 1)],
                               capture_output=True, text=True, timeout=60)
    assert unreached.returncode != 0 and "CrashBoundaryNotReached" in unreached.stderr, unreached.stderr
    return RETIRE_EVENTS


def main():
    args = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1] / "sig-out" / "bin"
    suffix = ".exe" if os.name == "nt" else ""
    args.add_argument("--binary", type=Path, default=root / ("ramsql" + suffix))
    args.add_argument("--fixture", type=Path)
    options = args.parse_args()
    binary = options.binary.resolve()
    output = Path(tempfile.mkdtemp(prefix="ramsql-checkpoint-backup-"))
    report = {"suite": "checkpoint_backup", "evidence_directory": str(output)}
    report["online"] = online_backup(binary, output)
    report["offline"] = offline_and_refusals(binary, output)
    report["retirement"] = checkpoint_and_retirement(binary, output)
    report["retirement_kill_boundaries"] = retirement_kills(options.fixture.resolve(), output) if options.fixture else 0
    report["pass"] = True
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
