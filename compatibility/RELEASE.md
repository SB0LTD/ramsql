# RAMSQL 0.5.1

RamSQL 0.5.1 (PostgreSQL 18.7 protocol) is a full release. PostgreSQL is the
default protocol. The allocator-free Sig runtime includes shared SQL, MVCC, WAL
and SCRAM, and every memory budget is planned at startup. MySQL and SQL
Server/TDS remain experimental. Built with Sig 0.6.15.

Full list of changes: [CHANGELOG.md](../CHANGELOG.md#051-2026-12-27).

## Release gates

Every gate in [release-gates.json](release-gates.json) passes, each with linked
evidence: PostgreSQL compatibility, implemented-subset durability,
authentication, transport security, capacity and concurrency, backup and
restore, matched performance, operations, and storage power failure.

- **PostgreSQL compatibility:** all 179 in-scope files of PostgreSQL 18.7's own
  regression suite match. [regress-scope.json](regress-scope.json) lists the
  files out of scope and every difference RamSQL keeps on purpose, each with its
  reason. Stock PostgreSQL 16 and 18 tools dump and restore in both directions.
- **Matched performance:** the gated read workloads, measured against PostgreSQL
  and IRDB on the same machines. Write throughput is measured, not gated.

`python tools/release_gate.py` reports passed, deferred and blocked gates.

## Highlights

- **PostgreSQL SQL:** SQL/JSON, `MERGE`, updatable views, rules, row-level
  security, ranges over any type, composite types that change while in use, and
  system catalogs that answer from what the server holds.
- **Locks:** adding a foreign key, renaming an index or changing `fillfactor`
  lets readers of the table go on.
- **Databases:** cluster mode has `CREATE`, `ALTER` and `DROP DATABASE` with
  owners and shared roles.
- **Fixed from 0.5.0:** a database could fail to open again after
  `DROP SCHEMA ... CASCADE` of a schema holding a table with a trigger and the
  trigger's function. Logs 0.5.0 wrote in that state open in 0.5.1.
- **SB0:** the SB0X server image is about 42 MB and needs a Galaxy that loads
  apps of up to 64 MiB. CI cannot boot Galaxy, so the release checks that its
  image matches one that passed `tools/test_sb0_server.py` on Galaxy locally.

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
read kind 3. Files written by 0.4.9 and 0.5.0 open in 0.5.1 (`tools/test_upgrade.py`);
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
