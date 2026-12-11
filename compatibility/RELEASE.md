# RAMSQL 0.5.0

RamSQL 0.5.0 (PostgreSQL 18.7 protocol) is a full release. PostgreSQL is the
default protocol. The allocator-free Sig runtime includes shared SQL, MVCC, WAL
and SCRAM, and every memory budget is planned at startup. MySQL and SQL
Server/TDS remain experimental. Built with Sig 0.6.12.

Full list of changes: [CHANGELOG.md](../CHANGELOG.md#050-2026-12-10).

## Release gates

These gates in [release-gates.json](release-gates.json) pass, each with linked
CI evidence: implemented-subset durability, authentication, transport security,
capacity and concurrency, backup and restore, operations, and storage power
failure.

Two gates are deferred to 0.5.1, so 0.5.0 makes neither claim:

- **PostgreSQL compatibility.** RamSQL is not yet a complete drop-in replacement
  for PostgreSQL. 100 of 118 core conformance programs pass, and stock
  PostgreSQL 16 and 18 tools round-trip, but catalogs, dialect and application
  gaps remain in the compatibility inventory.
- **Matched performance.** Published dbMeter runs measure specific workloads
  (see [ramsql.com/benchmarks](https://ramsql.com/benchmarks), which names the
  binary each run measured). There is no general claim that RamSQL is faster than
  PostgreSQL.

`python tools/release_gate.py` reports passed, deferred and blocked gates.

## Highlights

- **Operations:** graceful shutdown under systemd, launchd and the Windows
  service manager; `--health`; structured logs and periodic statistics;
  IPv4/IPv6 listeners with authentication timeouts.
- **Backup and recovery:** online backup of a running server, checkpoint
  generations with bounded writer stalls, and recovery from power cuts.
- **Capacity:** no hidden limits. Tables, columns, transactions and work areas
  are sized at startup from the machine budget; `--capabilities` and
  [CAPACITY.md](../CAPACITY.md) list every limit.
- **PostgreSQL SQL:** many new types, schema objects, query forms, routines,
  triggers, roles and row-level security, JSON, windows, LISTEN/NOTIFY and
  secondary indexes.
- **SB0:** the native SB0X target is now the full server as a Galaxy app:
  PostgreSQL over TCP with SCRAM and optional TLS, durable WAL, CHECKPOINT and
  online backup, in a smaller memory profile (about 5 clients). CI cannot boot
  Galaxy, so the release checks that its image matches one that passed
  `tools/test_sb0_server.py` on Galaxy locally. SB0K remains the memory-only
  UART session.

## What to try

Download your native archive, verify `SHA256SUMS.txt`, read `CAPACITY.md` and run
`ramsql --capabilities`. Follow the README's SQL example, then use the packaged
`create_verifier.py` for authenticated WAL, restart and backup tests.
`ramsql --machine-capacity` shows the current host and storage plan.
Try your own client, schema and workload on copies of your data.

## Scope and limitations

- Use the published binary's `--capabilities` report for its compiled profile
  and runtime budgets.
- Six hosted x86_64/AArch64 Linux/macOS/Windows targets have TCP, TLS, SCRAM
  and WAL. The experimental direct loopback path uses plaintext and a dedicated
  cgroup.
- Replication and clustering for high availability are not included.
- CREATE INDEX serves equality probes; serializable isolation is relation-level
  and raises more 40001 errors than PostgreSQL.

## Current durability contract

An acknowledged committed batch has been fully written and synchronously flushed
through native Windows/Linux/macOS file APIs before in-memory publication. Recovery
validates checksums, framing, record versions and typed changes before listening.
Only a physically incomplete final record is repairable. Complete corruption and
semantic failure abort startup. A storage error rejects subsequent writes until
restart/recovery; an unsuccessful COMMIT can still have reached durable storage,
as with other database connection/storage failures, so clients must reconcile it.

New records contain versioned typed changes, not SQL or native struct images.
Legacy SQL records use only the frozen alpha grammar. Older alpha binaries cannot
read kind 3. Files written by 0.4.9 open in 0.5.0 (`tools/test_upgrade.py`);
downgrades are not supported.
Restore needs compatible format/schema semantics and enough
capacity for historical peak states and transactions. Standalone WAL mode and
live checkpoint generations have distinct recovery procedures. See
[Operations](../OPERATIONS.md#live-checkpoint-generations) for rotation and restore.

Power cuts are replayed at every flush point with dm-log-writes and dm-flakey on
ext4 and xfs (`tools/test_power_failure.py`); that is not a test of physical
hardware. OS flush guarantees also depend on the filesystem and device.

References: [PostgreSQL regression tests](https://www.postgresql.org/docs/current/regress.html),
[transaction isolation](https://www.postgresql.org/docs/current/transaction-iso.html),
and [WAL reliability](https://www.postgresql.org/docs/current/wal-reliability.html).
