# RAMSQL roadmap

The destination is an allocator-free RAM database with PostgreSQL as the default
interface, broad SQL dialect support and strong measured performance. Completion
requires executable evidence, not a version label. No dates are promised here.

## Releases

**0.5.2: shipped.** Built with Sig 0.7.1. Reads no longer queue behind a
waiting write, MySQL and T-SQL dialects of their own (experimental), column
compression on request and less memory per large table
([changes](CHANGELOG.md)). All nine [release gates](compatibility/release-gates.json)
passed. [Downloads](https://github.com/SB0LTD/ramsql/releases/tag/v0.5.2).

**0.5.1: shipped.** Built with Sig 0.6.15. All nine
[release gates](compatibility/release-gates.json) passed, including the two
deferred from 0.5.0: `postgres_compatibility` (all 179 in-scope files of
PostgreSQL 18.7's regression suite match) and `matched_performance` (the gated
read workloads; writes are measured, not gated).
[Downloads](https://github.com/SB0LTD/ramsql/releases/tag/v0.5.1).

**0.5.0: shipped.** The first full release (not a prerelease), built with Sig
0.6.12. Seven of the nine gates passed: implemented-subset durability,
authentication, transport security, capacity and concurrency, backup and
restore, operations (including native SB0 hosted-feature parity: the full server
ships as the SB0X Galaxy app) and storage power failure.
[Downloads](https://github.com/SB0LTD/ramsql/releases/tag/v0.5.0).

## Stages

The scale target is **100M rows per table across multiple tables**, with
machine-derived memory/core planning, compact storage and complex join/aggregate
workloads. The [capacity and execution plan](compatibility/MACHINE_CAPACITY_AND_100M_PLAN.md)
defines ownership, layers, tests and measurable acceptance. The 0.5.0
capacity gate qualified two 100M-row packed tables with COPY, joins, aggregates
and crash replay in dbMeter.

| Stage | Work and owner | Exit evidence |
| --- | --- | --- |
| Beta.1: reviewable baseline | RAMSQL: real server, SCRAM/WAL, transparent profiles, onboarding, docs and releases; ZPM: MVCC/typed SQL/compact scans | Every supported artifact executes; independent clients and crash/recovery tests pass; limits and benchmark losses are published |
| Beta.2: reviewer blockers | ZPM: runtime query/result storage, per-table banks, early safe inner-join filtering, runtime PK masks and recoverable oversized PG frames; RAMSQL: runtime budgets, admission errors, experimental native socket reactors | Published 2026-10-27 after hosted/native qualification; eight target packages and 28 checksummed files verified after download. True parallel SQL and compact storage remain open |
| Beta operations | ZPM: TLS/channel binding, protocol credentials and privilege/session primitives; RAMSQL: roles policy, lifecycle/health/metrics, safe service configuration | Authenticated encrypted clients on every hosted OS; failed credentials/privileges cannot mutate data; drain/restart/cancel tests |
| Storage and sustained load | ZPM: caller-budgeted page/value storage, version reclamation, row-slot reuse, bounded result/query streaming, checkpoint/change-log primitives; RAMSQL: admission and checkpoint/backup lifecycle | Long-running mixed/churn/large-result tests under memory budgets; snapshot correctness and atomic failure; bounded WAL/recovery time; crash-safe checkpoint/restore |
| PostgreSQL application compatibility | ZPM: constraints/indexes, types/functions/catalogs, planner/execution, isolation/locks; RAMSQL: real app/ORM/utility qualification | Published supported-version matrix; upstream regression coverage and independent application suites; no silent success for unsupported features |
| MySQL dialect | ZPM: native type metadata, grammar/semantics, binary prepared protocol, auth and transaction behavior; RAMSQL: credential/deployment policy | Independent MySQL clients, server differential tests, schema migration and transaction/error compatibility |
| SQL Server dialect | ZPM: broader T-SQL/types/RPC/prepared/bulk/TDS behavior and cancellation; RAMSQL: deployment policy | Independent SQL Server clients, true type/error metadata, cancellation and transaction differential tests |
| Additional common dialects | Define explicit targets (SQLite SQL, Oracle SQL, others), semantics and interfaces before implementation; shared grammar/type features stay in ZPM | Each advertised dialect has an exact feature/client/test matrix; no generic 'all SQL supported' badge |
| Multi-core and efficiency | ZPM: allocator-free partition/index/vector/aggregate/join primitives with ownership rules; RAMSQL: scheduling/admission/backpressure | Equivalent-semantics, durability and concurrency measurements; raw data, tails, memory/import/write costs, failures and reference tuning retained |
| Native SB0 hosted-feature parity | Sig/platform ABI primitives, then ZPM TCP/files/entropy/barriers, then RAMSQL integration | Done in 0.5.0: the SB0X Galaxy app runs the full server (TCP, SCRAM, TLS, durable WAL, CHECKPOINT, backup) and passes `tools/test_sb0_server.py` on Galaxy, including hard kill and reboot. CI cannot boot Galaxy, so that evidence is a local run |

## Shipped in 0.5.0

PostgreSQL TLS 1.3 with channel binding, encrypted cancellation and key
updates is qualified with stock clients on every hosted OS
([transport security](compatibility/release-gates.json)). Durable mode has
full catalog images, online backup, automatic retirement of old generations,
bounded checkpoint write stalls and power-cut replay on ext4 and xfs
([checkpoints and backup](OPERATIONS.md#live-checkpoint-generations)).

## Production graduation gates

Before RamSQL can be called a production PostgreSQL drop-in:

1. Close the remaining machine-checked `compatibility/release-gates.json`
   requirements (`postgres_compatibility`, `matched_performance`) with linked
   evidence.
2. Publish an exact SQL/dialect/client/version compatibility matrix, migration
   policy and tested operational envelope. Meet real application requirements.
3. Remove production-blocking fixed-profile behavior through bounded streaming,
   admission and owned storage—not hidden allocation. Explicit budgets remain
   legitimate, but ordinary large queries must not fail at demo-scale defaults.
4. Provide TLS, roles/authorization and authenticated non-PG adapters before
   network deployment beyond trusted local testing.
5. Qualify sustained concurrency, version pressure, OOM/disk-full/sync failure,
   process loss, physical power loss where applicable, restore and upgrade.
6. Demonstrate performance on identical semantics and deployment boundaries.
   Beat reference workloads without dropping errors, shortening only one engine's
   work or hiding memory/write/recovery costs. No universal speed claim follows
   from the current finite read benchmark wins.

The [usability audit](compatibility/BETA_USABILITY.md) identifies current blockers;
the older [gap-closing plan](compatibility/GAP_CLOSING_PLAN.md) retains design
history. Update evidence/status when a gate is actually closed, not to bypass a
release command. Fixed capacities and production gaps remain explicitly open.
