"""Bounded write stalls while a checkpoint generation is written (0.5.0).

For each database size a checkpoint server holds one large table; a writer
commits single-row INSERTs on its own connection while CHECKPOINT publishes
a generation. The writer's longest statement during the rotation is its
stall. Each size rotates `--repeat` times on one server and keeps its
smallest stall: a stall that grows with the size shows in every rotation,
while scheduler and disk hiccups (WSL has many) do not repeat. With the
checkpoint worker (default) that stall must not grow with the database;
`--inline` measures the pre-0.5.0 behaviour (the whole image
written in the writers' turn, `--checkpoint-inline-rows` above the size)
for comparison and asserts nothing about it.

Afterwards every row and every acknowledged INSERT must survive a restart
from the new generation.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time  # perf_counter: monotonic, and finer than Windows' 15.6 ms monotonic()

from test_persistence import DurableServer
from test_checkpoint_runtime import CheckpointServer, IDENTITY, selector

BATCH = 50_000
# The stall bound: the largest size's stall may exceed the smallest's by at
# most this factor plus slack (scheduler noise), and never this absolute
# ceiling. An image written in the writers' turn breaks both by far.
GROWTH = 3.0
SLACK_S = 0.05
CEILING_S = 0.5


def capacity(rows):
    slots = rows + 100_000
    return ("--rows", str(slots), "--versions", str(slots + 100_000), "--work-rows", "8192", "--result-rows", "1024")


def load(binary, root, rows):
    wal = root / f"seed{rows}.wal"
    stem = root / f"stall{rows}"
    with DurableServer(binary, wal, create=True, storage_options=("--workers", "1", *capacity(rows))) as server:
        pg = server.connect()
        try:
            pg.ok("CREATE TABLE big (id INT PRIMARY KEY, grp INT NOT NULL, name TEXT NOT NULL)")
            pg.ok("CREATE TABLE hot (id INT PRIMARY KEY)")
            for start in range(1, rows + 1, BATCH):
                end = min(rows, start + BATCH - 1)
                pg.ok(f"INSERT INTO big SELECT i, i % 97, 'row-' || i FROM generate_series({start}, {end}) i")
        finally:
            pg.close()
    created = subprocess.run([str(binary), "--data", str(wal), "--bootstrap-checkpoint",
                              "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY, *capacity(rows)],
                             capture_output=True, text=True, timeout=600)
    assert created.returncode == 0, created.stderr
    wal.unlink()
    return stem


class Writer(threading.Thread):
    """Commits INSERT INTO hot until stopped; records (start, end) per statement."""

    def __init__(self, server):
        super().__init__(daemon=True)
        self.pg = server.connect()
        self.stop = threading.Event()
        self.spans = []
        self.next_id = 1
        self.failure = None

    def run(self):
        try:
            while not self.stop.is_set():
                started = time.perf_counter()
                self.pg.ok(f"INSERT INTO hot VALUES ({self.next_id})")
                self.spans.append((started, time.perf_counter()))
                self.next_id += 1
        except BaseException as error:  # reported by the main thread
            self.failure = error
        finally:
            self.pg.close()


def rotate(server, stem, writer):
    """One CHECKPOINT while the writer commits: (rotation seconds, writes
    overlapping it, its longest write)."""
    before = selector(stem)
    control = server.connect()
    try:
        started = time.perf_counter()
        control.ok("CHECKPOINT")
        deadline = started + 600
        while selector(stem) == before:
            assert time.perf_counter() < deadline, "no generation published"
            assert writer.failure is None, writer.failure
            time.sleep(0.002)
        published = time.perf_counter()
    finally:
        control.close()
    time.sleep(0.3)
    during = [end - begin for begin, end in list(writer.spans) if end >= started and begin <= published]
    assert during, "no write overlapped the rotation"
    return published - started, len(during), max(during)


def measure(binary, root, rows, inline, repeat):
    stem = load(binary, root, rows)
    options = ("--workers", "1", "--checkpoint-keep", "2", *capacity(rows))
    if inline:
        options += ("--checkpoint-inline-rows", str(rows * 2))
    with CheckpointServer(binary, stem, storage_options=options) as server:
        writer = Writer(server)
        writer.start()
        time.sleep(0.5)
        quiet = len(writer.spans)
        rotations = [rotate(server, stem, writer) for _ in range(repeat)]
        writer.stop.set()
        writer.join(timeout=60)
        assert writer.failure is None, writer.failure
        baseline = [end - begin for begin, end in writer.spans[:quiet]]
        committed = writer.next_id - 1
        pg = server.connect()
        try:
            pg.ok("SELECT count(*), sum(id) FROM big", [[str(rows), str(rows * (rows + 1) // 2)]])
        finally:
            pg.close()
    # Everything acknowledged is in the new generation and its WAL.
    with CheckpointServer(binary, stem, storage_options=("--workers", "1", *capacity(rows))) as server:
        pg = server.connect()
        try:
            pg.ok("SELECT count(*) FROM big", [[str(rows)]])
            pg.ok("SELECT count(*) FROM hot", [[str(committed)]])
        finally:
            pg.close()
    best = min(rotations, key=lambda rotation: rotation[2])
    return {
        "rows": rows, "inline": inline, "rotation_s": round(best[0], 4),
        "max_stall_ms": round(best[2] * 1000, 2), "writes_during": best[1],
        "stalls_ms": [round(rotation[2] * 1000, 2) for rotation in rotations],
        "quiet_max_ms": round(max(baseline) * 1000, 2) if baseline else None,
    }


def main():
    root_dir = Path(__file__).resolve().parents[1]
    suffix = ".exe" if os.name == "nt" else ""
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--binary", type=Path, default=root_dir / "sig-out" / "bin" / ("ramsql" + suffix))
    args.add_argument("--sizes", default="10000,100000", help="comma-separated row counts")
    args.add_argument("--inline", action="store_true", help="measure rotations in the writers' turn (no assertion)")
    args.add_argument("--repeat", type=int, default=3, help="rotations per size; the smallest stall counts")
    options = args.parse_args()
    sizes = [int(value) for value in options.sizes.split(",")]
    results = []
    with tempfile.TemporaryDirectory(prefix="ramsql-stall-") as directory:
        for rows in sizes:
            result = measure(options.binary.resolve(), Path(directory), rows, options.inline, options.repeat)
            print(json.dumps(result), flush=True)
            results.append(result)
    if options.inline:
        return
    smallest = results[0]["max_stall_ms"] / 1000
    for result in results:
        stall = result["max_stall_ms"] / 1000
        assert stall <= CEILING_S, f"{result['rows']} rows: writer stalled {stall:.3f} s"
        assert stall <= smallest * GROWTH + SLACK_S, f"stall grew with size: {results!r}"
    print("checkpoint write stalls bounded", flush=True)


if __name__ == "__main__":
    main()
