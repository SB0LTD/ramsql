# RAMSQL 0.4.9

RAMSQL 0.4.9 is a prerelease for controlled testing, benchmarking and review.
PostgreSQL is the default. The allocator-free Sig runtime includes shared SQL,
MVCC, WAL and SCRAM. MySQL and SQL Server/TDS remain experimental.

The x86-64 Linux archive includes the experimental local PostgreSQL launcher.
Eligible prepared reads can encode multiple columns, including binary integers,
variable-length text and NULL, from the same committed rows as the server.
RamSQL admits a connection automatically once it has completed the qualifying
request. The README documents the dedicated plaintext loopback setup.

Star groups: a fact table joined to several filtered dimensions, including
snowflake chains, groups in one compact parallel fact scan with dimension
maps, key-range pushdown and linear aggregate programs. On the cache-proof
BI suites, where every execution gets new parameters and a verified answer,
RAMSQL qualified at 2.4 to 4.5 times the faster of PostgreSQL and IRDB.
[ZPM implementation](https://github.com/SB0LTD/zpm/pull/415)

Eligible filtered aggregates and grouped two- and three-table joins reuse
exact committed group totals. A fact group joins to its visible dimension rows
once, and the executor combines the stored counts and integral totals by the
dimension labels. The hosted builds hold up to 256 groups per supported
column. Queries use ordinary execution when their shape, snapshot or group
count requires it. [ZPM implementation](https://github.com/SB0LTD/zpm/pull/402)

The compact aggregation path handles tuples of dimension columns, including
grouped integer `COUNT(DISTINCT)`. A comparison on a committed integer fact
column can use the unfiltered aggregation path when the statement snapshot's
metadata proves the predicate true for every visible row.

Grouped joins across independent dimensions can read compact fact columns
and aggregate directly by dimension group. Selective date and key predicates
skip nonmatching rows before decoding measures. Conditional sums use masks
computed from the joined dimension keys, and exact distinct membership is
shared across the matching rows of each output group.
Ranked aggregates can defer distinct counts until they know which groups will be returned.

The opt-in hosted read cache can reuse analytical results across changes to
integer exclusions that the committed snapshot proves cannot filter any rows.
For the tested two-query BI mix, enable it with `--workers 4 --read-cache-bytes 67108864`.
[Focused dbMeter comparison](https://github.com/benor1470/dbMeter/actions/runs/47771435058)

## What to try

Download your native archive, verify `SHA256SUMS.txt`, read `CAPACITY.md` and run
`ramsql --capabilities`. Follow the README's disposable SQL example, then use the
packaged `create_verifier.py` for authenticated WAL/restart/backup tests.
Use disposable copies of data and your actual client/schema/workload.

Use `ramsql --machine-capacity` to inspect the current host and storage plan.
Hosted row and version storage are sized at runtime within the machine budget.
The bundle records exact-image PostgreSQL qualification and durable benchmarks.

## Scope and limitations

- Use the published binary’s `--capabilities` report for its compiled profile
  and runtime budgets. PostgreSQL catalog, dialect and operational gaps remain
  tracked in the compatibility inventory.
- PostgreSQL accepts loopback TCP with optional TLS and SCRAM. The experimental
  direct path uses plaintext and a dedicated cgroup.
- Hosted PostgreSQL supports multiple read workers, bounded projection
  streaming and opt-in checkpoint publication with WAL rotation. General
  migration, replication and power-loss qualification remain open.
- Six hosted x86_64/AArch64 Linux/macOS/Windows targets have TCP/WAL/SCRAM.
  The native SB0X target is the same server as a Galaxy app: PostgreSQL over
  TCP with SCRAM and optional TLS, cancel, concurrent clients, durable WAL,
  CHECKPOINT and online backup, verified by tools/test_sb0_server.py booting
  Galaxy in QEMU (a local run of the exact image; release CI checks the image
  header and Galaxy's limits and that the image matches that run). The SB0K
  target is the trusted memory-only UART session, run under QEMU in CI.

The README, CHANGELOG, ROADMAP, OPERATIONS, CAPACITY, SQL_REFERENCE and
BETA_USABILITY documents ship in each package. Beta publication requires real
exact-artifact execution and the complete platform qualification pipeline;
synthetic packaging fixtures do not qualify binaries. Stable production gates
remain closed and are not relaxed for this prerelease.

## Production release requirements

The accepted target is a more efficient drop-in replacement for native PostgreSQL,
including the normal PostgreSQL application and operational behavior. The current
code is development work and does not meet that target. No production tag or
production-ready claim is authorized by the evidence in this repository.

Run `python tools/test_postgres_compat.py` against the actual native reference.
The checked-in finite reports match all 37 probes against PostgreSQL 18 and 16.
This small suite does not replace PostgreSQL's upstream regression suites,
independent application/ORM/tooling suites, concurrency verification, long-running
load, and deployment fault tests. A successful subset test is not PostgreSQL parity.

Run `python tools/release_gate.py` before preparing any production release. It
returns nonzero while any requirement in `release-gates.json` remains failed,
partial, unverified or unproven. Review evidence before changing a gate; do not
change statuses merely to make a release command pass.

## Known blocking work

The [detailed gap-closing plan](GAP_CLOSING_PLAN.md) breaks these requirements
into individual review items, implementation tasks and closing evidence.

- Remaining PostgreSQL types/functions, complete catalogs/schema constraints,
  window functions, broader COPY/dialect behavior and real application/tool compatibility.
- Compact page/value storage, streamed results, resumable execution, additional
  isolation/lock modes and scalable worker scheduling. Fixed profiles remain a limit.
- Broader TLS/channel binding and authorization qualification, plus authenticated MySQL/TDS listeners.
- Checkpoint/WAL coverage, online backup, upgrade/migration policy, monitoring,
  complete lifecycle cancellation and documented recovery under full storage failures.
- Matched efficiency evidence on equivalent semantics, operating systems and
  storage; complete supported-platform CI and real hardware power-loss testing.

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
read kind 3; a general release upgrade/downgrade matrix is still missing.
Restore needs compatible format/schema semantics and enough
capacity for historical peak states and transactions. Standalone WAL mode and
live checkpoint generations have distinct recovery procedures. See
[Operations](../OPERATIONS.md#live-checkpoint-generations) for rotation and restore.

Process-kill and injected short-write/sync-failure tests are distinct from physical
power-loss testing. OS flush guarantees also depend on the filesystem and device.

References: [PostgreSQL regression tests](https://www.postgresql.org/docs/current/regress.html),
[transaction isolation](https://www.postgresql.org/docs/current/transaction-iso.html),
and [WAL reliability](https://www.postgresql.org/docs/current/wal-reliability.html).
