"""Compressed columns (COMPRESSION pglz | lz4) through a durable server.

Values of a column with a compression method are stored compressed and read
back whole: over the wire (also from parallel read workers), by COPY both
ways, after a kill and WAL replay, from an offline backup, and from a
checkpoint generation and what is logged after it. Columns without a method
are never compressed. docs/SQL_COMPRESSION.md in ZPM describes the design.

  python tools/test_compression.py [--binary PATH]
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

import test_server as wire
from test_checkpoint_runtime import IDENTITY, CheckpointServer, selector
from test_persistence import DurableServer
from test_server import check, errors, rows

WORKERS = ("--workers", "4")
LONG = "the same words again and again, "
STORED = ("SELECT id, pg_column_compression(body), pg_column_compression(data), pg_column_compression(plain) "
          "FROM docs WHERE id <= 4 ORDER BY id")
VALUES = "SELECT id, md5(body), md5(data::text), md5(plain), length(body) FROM docs ORDER BY id"
SETTINGS = ("SELECT attname, attcompression::text FROM pg_attribute "
            "WHERE attrelid = 'docs'::regclass AND attnum > 0 ORDER BY attnum")


def copy_in(pg, sql, data):
    """COPY FROM STDIN in messages of 7,000 bytes."""
    pg.sock.sendall(wire.query_packet(sql))
    tag, body = pg.message()
    check(tag == b"G", f"{sql!r}: {tag!r} {body!r}")
    for at in range(0, len(data), 7000):
        pg.sock.sendall(wire.packet(b"d", data[at:at + 7000]))
    pg.sock.sendall(wire.packet(b"c"))
    messages = pg.ready()
    check(not errors(messages), f"{sql!r}: {errors(messages)!r}")


def copy_out(pg, sql):
    messages = pg.query(sql)
    check(not errors(messages), f"{sql!r}: {errors(messages)!r}")
    return b"".join(bytes(body) for tag, body in messages if tag == b"d")


def one(pg, sql):
    return rows(pg.ok(sql))[0][0]


def state(server):
    """What every later copy of the database must show too."""
    pg = server.connect()
    try:
        return [rows(pg.ok(sql)) for sql in (STORED, VALUES, SETTINGS)]
    finally:
        pg.close()


def fill(server):
    pg = server.connect()
    try:
        pg.ok("CREATE TABLE docs (id INT PRIMARY KEY, body TEXT COMPRESSION pglz, data JSONB COMPRESSION lz4, plain TEXT)")
        pg.ok(f"INSERT INTO docs SELECT g, repeat('{LONG}' || g, 400), "
              f"('{{\"text\": \"' || repeat('{LONG}', 400) || '\"}}')::jsonb, repeat('{LONG}', 400) FROM generate_series(1, 4) g")
        pg.ok(STORED, [[str(row), "pglz", "lz4", None] for row in range(1, 5)])
        pg.ok("SELECT bool_and(pg_column_size(body) < 2000 AND pg_column_size(data) < 2000 AND pg_column_size(plain) > 12000) FROM docs", [["t"]])
        pg.ok(SETTINGS, [["id", ""], ["body", "p"], ["data", "l"], ["plain", ""]])
        # The value itself reaches the client.
        check(one(pg, "SELECT body FROM docs WHERE id = 2") == (LONG + "2") * 400, "wrong value")
        pg.ok(f"SELECT id FROM docs WHERE body LIKE '%{LONG}3%'", [["3"]])
        # COPY gives plain text and takes it back.
        data = copy_out(pg, "COPY docs (id, body, data) TO STDOUT")
        lines = data.splitlines(keepends=True)
        check(len(lines) == 4 and lines[0].split(b"\t")[1] == (LONG + "1").encode() * 400, "wrong COPY output")
        again = b"".join(str(10 + index).encode() + b"\t" + line.split(b"\t", 1)[1] for index, line in enumerate(lines))
        copy_in(pg, "COPY docs (id, body, data) FROM STDIN", again)
        pg.ok("SELECT count(*) FROM docs a JOIN docs b ON b.id = a.id + 9 AND a.body = b.body AND a.data = b.data", [["4"]])
        pg.ok("SELECT pg_column_compression(body), pg_column_compression(data) FROM docs WHERE id = 11", [["pglz", "lz4"]])
        # An aborted write leaves nothing behind.
        pg.ok("BEGIN", status=b"T")
        pg.ok("UPDATE docs SET body = body || 'lost'", status=b"T")
        pg.ok("ROLLBACK")
        pg.ok("SELECT count(*) FROM docs WHERE body LIKE '%lost'", [["0"]])
        pg.ok("UPDATE docs SET plain = 'n' WHERE id = 3")
        pg.ok("UPDATE docs SET body = body || '!' WHERE id = 4")
        pg.ok("SELECT right(body, 2), pg_column_compression(body) FROM docs WHERE id = 4", [["4!", "pglz"]])
        # Unsupported and unknown methods.
        wire.expect_error(pg.query("CREATE TABLE bad (n INT COMPRESSION pglz)"), "0A000")
        wire.expect_error(pg.query("ALTER TABLE docs ALTER COLUMN body SET COMPRESSION zstd"), "22023")
    finally:
        pg.close()


def replay(binary, root):
    wal = root / "docs.wal"
    with DurableServer(binary, wal, create=True, storage_options=WORKERS) as server:
        fill(server)
        before = state(server)
    # __exit__ kills the server: this start replays the log.
    with DurableServer(binary, wal, storage_options=WORKERS) as server:
        check(state(server) == before, "replay changed a value")
    return wal, before


def backup(binary, root, wal, before):
    copy = root / "copy.wal"
    done = subprocess.run([str(binary), "--data", str(wal), "--backup-to", str(copy)], capture_output=True, text=True, timeout=60)
    check(done.returncode == 0, done.stderr)
    with DurableServer(binary, copy, storage_options=WORKERS) as server:
        check(state(server) == before, "the backup differs")


def checkpoint(binary, root, wal, before):
    stem = root / "checkpoint"
    done = subprocess.run([str(binary), "--data", str(wal), "--bootstrap-checkpoint", "--checkpoint-stem", str(stem),
                           "--checkpoint-id", IDENTITY], capture_output=True, text=True, timeout=60)
    check(done.returncode == 0, done.stderr)
    with CheckpointServer(binary, stem, storage_options=WORKERS) as server:
        check(state(server) == before, "the checkpoint differs")
        pg = server.connect()
        try:
            pg.ok("ALTER TABLE docs ALTER COLUMN body SET COMPRESSION lz4")
            pg.ok("CHECKPOINT")
            pg.ok(f"INSERT INTO docs (id, body) VALUES (20, repeat('{LONG}', 400))")
            # A key over the column needs its plain values.
            pg.ok("CREATE INDEX docs_start ON docs (left(data->>'text', 10))")
            pg.ok("SELECT count(pg_column_compression(data)) FROM docs", [["0"]])
        finally:
            pg.close()
        check(selector(stem) == 2, "no generation was published")
        after = state(server)
    with CheckpointServer(binary, stem, storage_options=WORKERS) as server:
        check(state(server) == after, "values after the checkpoint differ")
        pg = server.connect()
        try:
            pg.ok("SELECT id, pg_column_compression(body) FROM docs WHERE id IN (1, 20) ORDER BY id", [["1", "pglz"], ["20", "lz4"]])
        finally:
            pg.close()


def main():
    args = argparse.ArgumentParser(description=__doc__)
    suffix = ".exe" if os.name == "nt" else ""
    args.add_argument("--binary", type=Path, default=Path(__file__).resolve().parents[1] / "sig-out" / "bin" / ("ramsql" + suffix))
    binary = args.parse_args().binary.resolve()
    with tempfile.TemporaryDirectory(prefix="ramsql-compression-") as name:
        root = Path(name)
        wal, before = replay(binary, root)
        backup(binary, root, wal, before)
        checkpoint(binary, root, wal, before)
    print(json.dumps({"suite": "compression", "pass": True}))


if __name__ == "__main__":
    main()
