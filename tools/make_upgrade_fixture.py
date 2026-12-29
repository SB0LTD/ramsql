"""Produce the 0.4.9 upgrade fixture with the published 0.4.9 binary.

  python tools/make_upgrade_fixture.py --binary PATH/TO/0.4.9/ramsql --output tests/fixtures/upgrade-0.4.9

Writes, with the old binary only:
  plain.wal          an ordinary durable WAL (catalog, data, updates, deletes)
  backup.wal         its offline --backup-to copy
  stem.*             a checkpoint stem: bootstrapped from the same history, then
                     live generations published by --checkpoint-every with WAL
                     suffixes after the last image (0.4.9 never retires files)
  expected.json      the probes' rows as 0.4.9 answers them, plus provenance

tools/test_upgrade.py opens copies of these with the current binary and
requires identical answers, then writes and reopens.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_persistence import DurableServer  # noqa: E402
from test_server import rows  # noqa: E402

IDENTITY = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"

SETUP = (
    "CREATE ROLE reader",
    "CREATE SCHEMA ledger",
    "CREATE TABLE ledger.accounts (id INT PRIMARY KEY, name TEXT NOT NULL UNIQUE, opened DATE, balance NUMERIC(12,2) DEFAULT 0)",
    "CREATE TABLE ledger.entries (id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, account INT REFERENCES ledger.accounts(id), "
    "amount NUMERIC(12,2) NOT NULL, memo TEXT, tags JSONB, at TIMESTAMP)",
    "CREATE INDEX entries_account ON ledger.entries (account, at)",
    "CREATE VIEW ledger.totals AS SELECT account, sum(amount) AS total, count(*) AS n FROM ledger.entries GROUP BY account",
    "CREATE SEQUENCE ledger.receipts START 1000 INCREMENT 5",
    "COMMENT ON TABLE ledger.accounts IS 'upgrade fixture'",
    "GRANT USAGE ON SCHEMA ledger TO reader",
    "GRANT SELECT ON ledger.accounts TO reader",
    "INSERT INTO ledger.accounts VALUES (1,'alpha','2026-01-02',10.50),(2,'beta',NULL,-3.25),(3,'gamma; semicolon','2026-12-31',0)",
    "INSERT INTO ledger.entries (account, amount, memo, tags, at) VALUES "
    "(1, 10.50, 'open', '{\"k\": [1, 2]}', '2026-01-02 03:04:05'), (2, -3.25, NULL, NULL, '2026-02-03 04:05:06')",
    "SELECT nextval('ledger.receipts')",
    "BEGIN; UPDATE ledger.accounts SET balance = balance + 1 WHERE id = 1; "
    "INSERT INTO ledger.entries (account, amount, memo) VALUES (1, 1, 'tx'); COMMIT",
    "INSERT INTO ledger.accounts VALUES (4, 'deleted', NULL, 0)",
    "DELETE FROM ledger.accounts WHERE id = 4",
)
SUFFIX = (
    "INSERT INTO ledger.entries (account, amount, memo) VALUES (3, 7.77, 'suffix one')",
    "SELECT nextval('ledger.receipts')",
    "UPDATE ledger.accounts SET name = 'gamma' WHERE id = 3",
    "INSERT INTO ledger.entries (account, amount, memo) VALUES (2, 0.01, 'suffix two')",
    "INSERT INTO ledger.entries (account, amount, memo) VALUES (1, -0.5, 'after the last image')",
)
PROBES = (
    "SELECT id, name, opened::text, balance::text FROM ledger.accounts ORDER BY id",
    "SELECT id::text, account, amount::text, memo, tags::text, at::text FROM ledger.entries ORDER BY id",
    "SELECT account, total::text, n FROM ledger.totals ORDER BY account",
    "SELECT nextval('ledger.receipts')",
    "SELECT obj_description('ledger.accounts'::regclass, 'pg_class')",
    "SELECT has_table_privilege('reader', 'ledger.accounts', 'SELECT'), has_table_privilege('reader', 'ledger.entries', 'SELECT')",
    "SELECT indexname FROM pg_indexes WHERE schemaname = 'ledger' ORDER BY 1",
    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'ledger'::regnamespace ORDER BY 1",
)

# 0.4.9 images hold only plain tables, sequences and their data (no
# indexes, keys between tables, comments, roles or schemas): the stem's
# history stays inside what that release could bootstrap and publish.
STEM_SETUP = (
    "CREATE TABLE accounts (id INT PRIMARY KEY, name TEXT NOT NULL, opened DATE, balance NUMERIC(12,2) DEFAULT 0)",
    "CREATE TABLE entries (id INT PRIMARY KEY, account INT, amount NUMERIC(12,2) NOT NULL, memo TEXT, at TIMESTAMP)",
    "CREATE SEQUENCE receipts START 1000 INCREMENT 5",
    "INSERT INTO accounts VALUES (1,'alpha','2026-01-02',10.50),(2,'beta',NULL,-3.25),(3,'gamma; semicolon','2026-12-31',0)",
    "INSERT INTO entries VALUES (1, 1, 10.50, 'open', '2026-01-02 03:04:05'), (2, 2, -3.25, NULL, '2026-02-03 04:05:06')",
    "SELECT nextval('receipts')",
    "BEGIN; UPDATE accounts SET balance = balance + 1 WHERE id = 1; INSERT INTO entries VALUES (3, 1, 1, 'tx', NULL); COMMIT",
    "INSERT INTO accounts VALUES (4, 'deleted', NULL, 0)",
    "DELETE FROM accounts WHERE id = 4",
)
STEM_SUFFIX = (
    "INSERT INTO entries VALUES (4, 3, 7.77, 'suffix one', NULL)",
    "SELECT nextval('receipts')",
    "UPDATE accounts SET name = 'gamma' WHERE id = 3",
    "INSERT INTO entries VALUES (5, 2, 0.01, 'suffix two', '2026-03-04 05:06:07')",
    "INSERT INTO entries VALUES (6, 1, -0.5, 'after the last image', NULL)",
)
STEM_PROBES = (
    "SELECT id, name, opened::text, balance::text FROM accounts ORDER BY id",
    "SELECT id, account, amount::text, memo, at::text FROM entries ORDER BY id",
    "SELECT nextval('receipts')",
)


def run(server, statements):
    for sql in statements:
        pg = server.connect()
        try:
            pg.ok(sql)
        finally:
            pg.close()


def answers(server, probes=PROBES):
    out = []
    for sql in probes:
        pg = server.connect()
        try:
            out.append(rows(pg.ok(sql)))
        finally:
            pg.close()
    return out


class OldCheckpointServer(DurableServer):
    def command(self):
        return [str(self.binary), "--serve", "--insecure-local", "--port", "0", "--checkpoint-stem", str(self.wal),
                "--checkpoint-id", IDENTITY, *self.storage_options]


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--binary", type=Path, required=True)
    args.add_argument("--output", type=Path, required=True)
    options = args.parse_args()
    binary = options.binary.resolve()
    version = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    work = Path(tempfile.mkdtemp(prefix="ramsql-upgrade-fixture-"))
    plain = work / "plain.wal"
    with DurableServer(binary, plain, create=True, storage_options=("--workers", "1")) as server:
        run(server, SETUP)
    seed = work / "seed.wal"
    with DurableServer(binary, seed, create=True, storage_options=("--workers", "1")) as server:
        run(server, STEM_SETUP)
    with DurableServer(binary, plain, storage_options=("--workers", "1")) as server:
        run(server, SUFFIX)
    # Probes advance the sequence (a WAL record): answer from copies so the
    # fixture keeps the state before them.
    shutil.copyfile(plain, work / "probe.wal")
    with DurableServer(binary, work / "probe.wal", storage_options=("--workers", "1")) as server:
        plain_answers = answers(server)
    backup = work / "backup.wal"
    made = subprocess.run([str(binary), "--data", str(plain), "--backup-to", str(backup)], capture_output=True, text=True, timeout=60)
    assert made.returncode == 0, made.stderr
    stem = work / "stem"
    made = subprocess.run([str(binary), "--data", str(seed), "--bootstrap-checkpoint", "--checkpoint-stem", str(stem),
                           "--checkpoint-id", IDENTITY], capture_output=True, text=True, timeout=60)
    assert made.returncode == 0, made.stderr
    with OldCheckpointServer(binary, stem, storage_options=("--workers", "1", "--checkpoint-every", "2")) as server:
        run(server, STEM_SUFFIX)
    output = options.output
    output.mkdir(parents=True, exist_ok=True)
    files = ["plain.wal", "backup.wal"] + sorted(p.name for p in work.iterdir() if p.name.startswith("stem."))
    for name in files:
        shutil.copyfile(work / name, output / name)
    for name in files[2:]:
        shutil.copyfile(work / name, work / ("probe" + name[len("stem"):]))
    with OldCheckpointServer(binary, work / "probe", storage_options=("--workers", "1")) as server:
        stem_answers = answers(server, STEM_PROBES)
    expected = {
        "producer": version,
        "producer_binary_sha256": sha256(binary),
        "checkpoint_id": IDENTITY,
        "setup": SETUP,
        "suffix": SUFFIX,
        "probes": PROBES,
        "stem_setup": STEM_SETUP,
        "stem_suffix": STEM_SUFFIX,
        "stem_probes": STEM_PROBES,
        "plain": plain_answers,
        "stem": stem_answers,
        "files": {name: sha256(output / name) for name in files},
        "purpose": "Durable WAL, offline backup and checkpoint stem (images and WAL suffix) written by the published "
                   f"{version.split()[-1]} binary; the current binary must open them with identical answers.",
    }
    (output / "expected.json").write_text(json.dumps(expected, indent=2) + "\n")
    print(json.dumps({"fixture": str(output), "files": files, "producer": version}))


if __name__ == "__main__":
    main()
