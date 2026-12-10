"""Kill and reopen RAMSQL on both sides of a live checkpoint cut."""
import argparse
import json
import os
from pathlib import Path
import queue
import struct
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from test_persistence import DurableServer
from test_server import errors, rows
from postgres_profile import options as postgres_profile_options


# Every boundary of a phased rotation, with commits after the cut, between
# image rows and after the tail catch-up (tests/checkpoint_startup.sig).
PHASES = ("cut", "image_published", "staged", "tail_copied", "before_selection", "after_selection", "after_handoff")
IDENTITY = "00112233445566778899aabbccddeeff"
# Superseded generations stay (retirement is tested in test_checkpoint_backup.py).
KEEP_ALL = ("--checkpoint-keep", "0")


class CheckpointServer(DurableServer):
    def command(self):
        return [str(self.binary), "--serve", "--insecure-local", "--port", "0",
                "--checkpoint-stem", str(self.wal), "--checkpoint-id", IDENTITY,
                *postgres_profile_options(), *self.storage_options]


def execute(server, sql, rows=None):
    pg = server.connect()
    try:
        pg.ok(sql, rows)
    finally:
        pg.close()


def selector(stem):
    # Windows: a read that meets the server's atomic replace of the
    # manifest fails with a sharing violation; read it again.
    deadline = time.monotonic() + 5
    while True:
        try:
            data = stem.with_suffix(".manifest").read_bytes()
            break
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.005)
    assert len(data) == 160 and data[:8] == b"RAMSQLM1", data[:8]
    return struct.unpack_from("<Q", data, 48)[0]


def server_crashes(binary, root):
    original = root / "before.wal"
    stem = root / "checkpoint"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        execute(server, "CREATE TABLE journal (id INTEGER PRIMARY KEY)")
        execute(server, "INSERT INTO journal VALUES (1)")
    original_bytes = original.read_bytes()
    bootstrap = [str(binary), "--data", str(original), "--bootstrap-checkpoint",
                 "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY]
    created = subprocess.run(bootstrap, capture_output=True, text=True, timeout=40)
    assert created.returncode == 0, created.stderr
    assert selector(stem) == 1 and original.read_bytes() == original_bytes
    again = subprocess.run(bootstrap, capture_output=True, text=True, timeout=40)
    assert again.returncode != 0 and "CheckpointAlreadyExists" in again.stderr, again.stderr
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL)) as server:
        execute(server, "INSERT INTO journal VALUES (2)")
        assert selector(stem) == 1
    before = stem.with_suffix(".g1.wal")
    before_cut = before.read_bytes()
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL, "--checkpoint-every", "1")) as server:
        execute(server, "SELECT id FROM journal ORDER BY id", [["1"], ["2"]])
        busy = subprocess.run(CheckpointServer(binary, stem).command(), capture_output=True, text=True, timeout=40)
        assert busy.returncode != 0 and "DataDirectoryBusy" in busy.stderr and "RAMSQL postgres" not in busy.stdout
        execute(server, "INSERT INTO journal VALUES (3)")
        assert selector(stem) == 2
        old_wal = before.read_bytes()
        assert len(old_wal) > len(before_cut) and old_wal.startswith(before_cut)
        execute(server, "INSERT INTO journal VALUES (4)")
        assert selector(stem) == 3
    assert before.read_bytes() == old_wal
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL)) as server:
        execute(server, "SELECT id FROM journal ORDER BY id", [["1"], ["2"], ["3"], ["4"]])
        execute(server, "INSERT INTO journal VALUES (5)")
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL)) as server:
        execute(server, "SELECT id FROM journal ORDER BY id", [["1"], ["2"], ["3"], ["4"], ["5"]])

    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL, "--checkpoint-every", "1")) as server:
        # Tables that reference each other: the image adds the foreign key
        # that closes the cycle after both tables, so the commit publishes.
        execute(server, "BEGIN; CREATE TABLE cycle_a (id INT PRIMARY KEY, b INT); "
                        "CREATE TABLE cycle_b (id INT PRIMARY KEY, a INT REFERENCES cycle_a(id)); "
                        "ALTER TABLE cycle_a ADD CONSTRAINT cycle FOREIGN KEY (b) REFERENCES cycle_b(id); COMMIT")
        assert selector(stem) == 4
        execute(server, "BEGIN; INSERT INTO cycle_a VALUES (1, NULL); INSERT INTO cycle_b VALUES (10, 1); "
                        "UPDATE cycle_a SET b = 10 WHERE id = 1; COMMIT")
        assert selector(stem) == 5
        execute(server, "INSERT INTO journal VALUES (6)")
        assert selector(stem) == 6
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *KEEP_ALL)) as server:
        execute(server, "SELECT id FROM journal ORDER BY id", [[str(i)] for i in range(1, 7)])
        execute(server, "SELECT a.id, a.b, b.a FROM cycle_a a JOIN cycle_b b ON b.id = a.b", [["1", "10", "1"]])
        execute(server, "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'cycle'",
                [["cycle", "FOREIGN KEY (b) REFERENCES cycle_b(id)"]])
        pg = server.connect()
        try:
            assert errors(pg.query("INSERT INTO cycle_a VALUES (2, 99)")), "restored cycle key lost"
        finally:
            pg.close()

    manifest = stem.with_suffix(".manifest")
    manifest.rename(stem.with_suffix(".manifest.hidden"))
    missed = subprocess.run(CheckpointServer(binary, stem).command(), capture_output=True, text=True, timeout=40)
    assert missed.returncode != 0 and "FileNotFound" in missed.stderr and "RAMSQL postgres" not in missed.stdout
    assert original.read_bytes() == original_bytes and before.read_bytes() == old_wal


def sequence_recovery(binary, root):
    original = root / "sequence.wal"
    stem = root / "sequence"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        execute(server, "CREATE SEQUENCE allocated START 10 INCREMENT 2 CACHE 4")
        execute(server, "SELECT nextval('allocated')", [["10"]])
        execute(server, "CREATE TABLE reservations (id INT PRIMARY KEY)")
        execute(server, "INSERT INTO reservations VALUES (10)")
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
        capture_output=True, text=True, timeout=40,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr

    with CheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-every", "1")) as server:
        execute(server, "INSERT INTO reservations SELECT nextval('allocated')::int4")
        assert selector(stem) >= 2
        execute(server, "INSERT INTO reservations SELECT nextval('allocated')::int4")
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, "SELECT count(*) = 3 AND max(id) > 16 FROM reservations", [["t"]])
        execute(server, "SELECT nextval('allocated') > (SELECT max(id) FROM reservations)", [["t"]])


def sequence_only_rotation(binary, root):
    original = root / "sequence-only.wal"
    stem = root / "sequence-only"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        execute(server, "CREATE SEQUENCE ticket START 20")
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
        capture_output=True, text=True, timeout=40,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-every", "1")) as server:
        execute(server, "SELECT nextval('ticket')", [["20"]])
        assert selector(stem) == 2
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, "SELECT nextval('ticket') > 20", [["t"]])


def owned_sequence_recovery(binary, root, *, named=False):
    fixture = "named-owned-sequence" if named else "owned-sequence"
    original = root / f"{fixture}.wal"
    stem = root / fixture
    schema = "archive" if named else "public"
    table = f"{schema}.orders"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        if named:
            execute(server, f"CREATE SCHEMA {schema}")
        execute(
            server, f"CREATE TABLE {table} "
            "(id INT GENERATED ALWAYS AS IDENTITY (START 7 CACHE 4) PRIMARY KEY, "
            "ordinal SERIAL, label TEXT DEFAULT 'ready')",
        )
        execute(server, f"INSERT INTO {table} DEFAULT VALUES RETURNING id,ordinal,label", [["7", "1", "ready"]])
        execute(server, f"SELECT setval('{table}_ordinal_seq',20,true)", [["20"]])
    original_bytes = original.read_bytes()
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
        capture_output=True, text=True, timeout=40,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    assert selector(stem) == 1 and original.read_bytes() == original_bytes
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-every", "1")) as server:
        execute(server, f"INSERT INTO {table} DEFAULT VALUES")
        assert selector(stem) == 2
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, f"SELECT count(*)=2 AND min(id)=7 AND max(ordinal)=21 FROM {table}", [["t"]])
        execute(server, f"INSERT INTO {table} DEFAULT VALUES")
        assert selector(stem) == 2
    with CheckpointServer(binary, stem, storage_options=("--workers", "1")) as server:
        execute(server, f"SELECT count(*)=3 AND count(DISTINCT ordinal)=3 FROM {table}", [["t"]])
        execute(server, f"SELECT pg_get_serial_sequence('{table}','id')", [[f"{table}_id_seq"]])
        execute(server, f"SELECT pg_get_serial_sequence('{table}','ordinal')", [[f"{table}_ordinal_seq"]])
        execute(server, f"INSERT INTO {table} DEFAULT VALUES")
        execute(server, f"SELECT count(*)=4 AND count(DISTINCT ordinal)=4 AND min(label)='ready' FROM {table}", [["t"]])


def concurrent_writers(binary, root):
    original = root / "workers.wal"
    stem = root / "workers"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        execute(server, "CREATE TABLE journal (id INTEGER PRIMARY KEY)")
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
        capture_output=True, text=True, timeout=40,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr

    def insert_partition(server, start):
        pg = server.connect()
        try:
            for row in range(start, start + 6):
                pg.ok(f"INSERT INTO journal VALUES ({row})")
        finally:
            pg.close()

    with CheckpointServer(binary, stem, storage_options=("--workers", "4", "--checkpoint-every", "8")) as server:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for result in [pool.submit(insert_partition, server, i) for i in range(1, 25, 6)]:
                result.result()
        assert selector(stem) == 4
    with CheckpointServer(binary, stem, storage_options=("--workers", "4")) as server:
        execute(server, "SELECT id FROM journal ORDER BY id", [[str(i)] for i in range(1, 25)])


def background_rotations(binary, root):
    """Rotations on the checkpoint worker (--checkpoint-inline-rows 0) while
    four connections commit, DDL interrupts an image, and the server is
    killed at varying points of a rotation: every acknowledged row recovers."""
    original = root / "background.wal"
    stem = root / "background"
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1")) as server:
        execute(server, "CREATE TABLE journal (id INTEGER PRIMARY KEY, pad TEXT)")
        execute(server, "BEGIN; CREATE TABLE ring_a (id INT PRIMARY KEY, b INT); "
                        "CREATE TABLE ring_b (id INT PRIMARY KEY, a INT REFERENCES ring_a(id)); "
                        "ALTER TABLE ring_a ADD CONSTRAINT ring FOREIGN KEY (b) REFERENCES ring_b(id); COMMIT")
        execute(server, "INSERT INTO journal SELECT i, repeat('x', 40) FROM generate_series(100000, 101999) i")
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
        capture_output=True, text=True, timeout=40,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    acknowledged = set()
    lock = threading.Lock()

    def insert_partition(server, start, count):
        # A crash may land before the connection is up: unacknowledged.
        pg = None
        try:
            pg = server.connect()
            for row in range(start, start + count):
                pg.ok(f"INSERT INTO journal VALUES ({row}, 'p')")
                with lock:
                    acknowledged.add(row)
        except Exception:  # the server was killed: unacknowledged
            pass
        finally:
            try:
                if pg is not None:
                    pg.close()
            except OSError:
                pass

    options = ("--workers", "4", "--checkpoint-every", "16", "--checkpoint-inline-rows", "0", *KEEP_ALL)
    with CheckpointServer(binary, stem, storage_options=options) as server:
        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs = [pool.submit(insert_partition, server, i, 60) for i in range(1, 241, 60)]
            # A table created while an image may be written ends that
            # image (deferred); a later rotation includes it.
            execute(server, "CREATE TABLE late (id INT PRIMARY KEY)")
            execute(server, "INSERT INTO late VALUES (1)")
            for job in jobs:
                job.result()
        execute(server, "CHECKPOINT")
        deadline = time.monotonic() + 30
        while selector(stem) < 3:
            assert time.monotonic() < deadline, "background rotations never selected"
            time.sleep(0.01)
    assert len(acknowledged) == 240
    for round_index in range(6):
        with CheckpointServer(binary, stem, storage_options=options) as server:
            base = 1000 * (round_index + 1)
            with ThreadPoolExecutor(max_workers=4) as pool:
                jobs = [pool.submit(insert_partition, server, base + i * 100, 100) for i in range(4)]
                execute(server, "CHECKPOINT")
                time.sleep(0.01 * (round_index * 7 % 11))
                server.crash()
                for job in jobs:
                    job.result()
    with CheckpointServer(binary, stem, storage_options=("--workers", "4", *KEEP_ALL)) as server:
        pg = server.connect()
        try:
            present = {int(row[0]) for row in rows(pg.ok("SELECT id FROM journal WHERE id < 100000"))}
            pg.ok("SELECT count(*) FROM journal WHERE id >= 100000", [["2000"]])
            pg.ok("SELECT id FROM late", [["1"]])
            pg.ok("SELECT conname FROM pg_constraint WHERE conname = 'ring'", [["ring"]])
        finally:
            pg.close()
    missing = acknowledged - present
    assert not missing, sorted(missing)[:20]


def banked_growth(binary, root):
    """Table banks under a worker image (--checkpoint-inline-rows 0): tables
    that start at --initial-rows 16 move to doubled blocks while the image
    is written, an unrelated DROP releases its storage during another one,
    and the reopened database holds exactly what was acknowledged."""
    original = root / "banked.wal"
    stem = root / "banked"
    # One table grows: size the region for it, not for every table at --rows,
    # and the query workspace for the largest result here (99,999 rows); the
    # defaults asked 3.25 GiB of a 3.19 GiB macOS runner.
    banks = ("--initial-rows", "16", "--rows", "200000", "--versions", "260000", "--table-memory", "1GiB",
             "--work-rows", "100000")
    with DurableServer(binary, original, create=True, storage_options=("--workers", "1", *banks)) as server:
        execute(server, "CREATE TABLE big (id INT PRIMARY KEY, v INT NOT NULL, pad TEXT)")
        for start in range(1, 100001, 50000):
            execute(server, f"INSERT INTO big SELECT i, i % 89, 'pad-' || i FROM generate_series({start}, {start + 49999}) i")
        execute(server, "CREATE TABLE doomed (id INT PRIMARY KEY, pad TEXT)")
        execute(server, "INSERT INTO doomed SELECT i, repeat('d', 64) FROM generate_series(1, 20000) i")
    bootstrap = subprocess.run(
        [str(binary), "--data", str(original), "--bootstrap-checkpoint",
         "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY, *banks],
        capture_output=True, text=True, timeout=300,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    options = ("--workers", "1", "--checkpoint-inline-rows", "0", *KEEP_ALL, *banks)
    acknowledged = {}
    during = 0
    with CheckpointServer(binary, stem, storage_options=options) as server:
        pg = server.connect()
        control = server.connect()
        try:
            for round_index, table in enumerate(("grow_a", "grow_b")):
                pg.ok(f"CREATE TABLE {table} (id INT PRIMARY KEY, v INT NOT NULL)")
                acknowledged[table] = []
                before = selector(stem)
                control.ok("CHECKPOINT")
                # Rows arrive in growing batches (16 -> 32 -> ... slots)
                # while the worker writes the 100,000-row image.
                next_id, batch = 1, 8
                while selector(stem) == before:
                    pg.ok(f"INSERT INTO {table} SELECT i, i * 7 FROM generate_series({next_id}, {next_id + batch - 1}) i")
                    acknowledged[table].extend(range(next_id, next_id + batch))
                    during += 1
                    next_id += batch
                    batch = min(batch * 2, 512)
                    if round_index == 1 and next_id > 64 and "doomed" not in acknowledged:
                        # Ends this image (deferred); its storage returns to
                        # the bank arena while the pinned image may read it.
                        pg.ok("DROP TABLE doomed")
                        acknowledged["doomed"] = None
                        control.ok("CHECKPOINT")
                    assert next_id < 90_000, "no generation selected"
                pg.ok(f"UPDATE {table} SET v = v + 1 WHERE id % 3 = 0 AND id <= 3000")
        finally:
            pg.close()
            control.close()
    # 16 slots doubled at least six times (1,024 rows) during each image.
    assert during >= 8 and len(acknowledged["grow_a"]) >= 1024 and len(acknowledged["grow_b"]) >= 1024, during
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *banks)) as server:
        pg = server.connect()
        try:
            pg.ok("SELECT count(*), sum(id), sum(v), sum(length(pad)) FROM big",
                  [["100000", str(100000 * 100001 // 2), str(sum(i % 89 for i in range(1, 100001))),
                    str(sum(len(f"pad-{i}") for i in range(1, 100001)))]])
            for table in ("grow_a", "grow_b"):
                ids = acknowledged[table]
                pg.ok(f"SELECT count(*), sum(id), sum(v) FROM {table}",
                      [[str(len(ids)), str(sum(ids)), str(sum(i * 7 + (1 if i % 3 == 0 and i <= 3000 else 0) for i in ids))]])
            assert errors(pg.query("SELECT 1 FROM doomed")), "dropped table came back"
        finally:
            pg.close()


def boundary_crashes(fixture, root):
    for phase in PHASES:
        stem = root / phase
        seeded = subprocess.run([str(fixture), "seed", str(stem), phase], capture_output=True, text=True, timeout=40)
        assert seeded.returncode == 0, seeded.stderr
        with subprocess.Popen([str(fixture), "fault", str(stem), phase],
                              stderr=subprocess.PIPE, text=True) as process:
            result = queue.Queue()
            reader = threading.Thread(target=lambda: result.put(process.stderr.readline()), daemon=True)
            reader.start()
            try:
                line = result.get(timeout=30).strip()
                assert line == "CHECKPOINT_CRASH_BOUNDARY " + phase, line
                assert process.poll() is None
            finally:
                process.kill()
                process.wait(timeout=10)
                reader.join(timeout=2)
        verified = subprocess.run([str(fixture), "verify", str(stem), phase],
                                  capture_output=True, text=True, timeout=40)
        assert verified.returncode == 0, verified.stderr
        assert "CHECKPOINT_CRASH_RECOVERED " + phase + " 15 assertions" in verified.stderr, verified.stderr
        # A kill at the cut left no generation 2 file to skip.
        assert selector(stem) == (2 if phase == "cut" else 3)


def selector_failure(fixture, root):
    stem = root / "selector_failure"
    for action in ("seed", "fail_selection", "verify_failed"):
        result = subprocess.run([str(fixture), action, str(stem), "before_selection"],
                                capture_output=True, text=True, timeout=40)
        assert result.returncode == 0, (action, result.stderr)
        assert selector(stem) == (3 if action == "verify_failed" else 1)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1] / "sig-out" / "bin"
    suffix = ".exe" if os.name == "nt" else ""
    args.add_argument("--binary", type=Path, default=root / ("ramsql" + suffix))
    args.add_argument("--fixture", type=Path)
    args.add_argument("--concurrent", action="store_true")
    options = args.parse_args()
    output = Path(tempfile.mkdtemp(prefix="ramsql-checkpoint-"))
    server_crashes(options.binary.resolve(), output)
    sequence_recovery(options.binary.resolve(), output)
    sequence_only_rotation(options.binary.resolve(), output)
    owned_sequence_recovery(options.binary.resolve(), output)
    owned_sequence_recovery(options.binary.resolve(), output, named=True)
    if options.concurrent:
        concurrent_writers(options.binary.resolve(), output)
        background_rotations(options.binary.resolve(), output)
        banked_growth(options.binary.resolve(), output)
    if options.fixture:
        boundary_crashes(options.fixture.resolve(), output)
        selector_failure(options.fixture.resolve(), output)
    print(json.dumps({"suite": "checkpoint_runtime", "pass": True, "server_crashes": 6,
                      "sequence_recovery_tested": True,
                      "owned_sequence_recovery_tested": True,
                      "named_schema_recovery_tested": True,
                      "publication_boundary_crashes": len(PHASES) if options.fixture else 0,
                      "concurrent_writers": 4 if options.concurrent else 0,
                      "background_rotation_kills": 6 if options.concurrent else 0,
                      "banked_growth_tested": options.concurrent,
                      "selector_failure_tested": options.fixture is not None,
                      "evidence_directory": str(output)}, sort_keys=True))


if __name__ == "__main__":
    main()
