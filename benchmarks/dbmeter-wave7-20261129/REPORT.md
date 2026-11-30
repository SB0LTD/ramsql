# Merged-wave and result-streaming qualification

This report separates completed evidence from the candidate being tested.
Local client checks establish correctness only; benchmark qualification runs
exclusively in GitHub Actions.

## Completed predecessor

[dbMeter run 46185212564](https://github.com/benor1470/dbMeter/actions/runs/46185212564)
tested product `608385af` and ZPM `64e996b6` with application read caching off.
Native PostgreSQL and IRDB used the pinned configurations, including IRDB's
verified clustered primary-key indexes and enabled vendor subquery cache.

- Original legacy JDBC checks pass on both RAMSQL and PostgreSQL.
- Original 24 size-scaling checks and capacity probes pass. Both original sales
  suites pass their seven correctness checks, including the 5M-row fact table.
- The independent complete-result checker passes all six original fetch-all
  queries on PostgreSQL and IRDB, including every generated value through 1M.
  RAMSQL fails at 10K, 100K and 1M with `54000 WorkspaceCapacity`.
- Seven of 16 timed cases satisfy every unchanged advantage criterion. The
  complete decision is red. This does not establish an all-workload lead.

## Candidate

The candidate combines merged ZPM main `fc47291b` (including the latest locking,
value storage, capacity, join and protocol changes) with streaming commit
`211aeee70e74aef8bb25c93352f93eb2fa71e93d` in
[ZPM PR391](https://github.com/SB0LTD/zpm/pull/391). Runtime implementation belongs
to pure Sig in ZPM. RAMSQL integrates continuation, detached-read handoff and
stalled-output interrupt polling.

The fix holds one MVCC statement snapshot and copies successive batches into
the existing owned result buffer. It does not paginate/rewrite the reviewer's
SQL, raise its normal workspace/result budgets or change benchmark inputs.
General sorts, filters, joins, aggregates and SQL cursors retain their existing
execution paths. Only one streaming database scan per connection is supported.

Both Debug and ReleaseSafe pass new core/wire tests (854 / 4,572 assertions),
existing stream/PostgreSQL/store tests (924 / 17,086 / 3,275 assertions). Cases
cover a three-row result/four-row workspace, MVCC reclamation, long values,
text/binary portals, suspension, abandonment and stalled-output interrupts.
The dbMeter harness passes 63 tests and verifies all 119 frozen reviewer inputs.

Independent local libpq/socket integration passes with one and four workers:
10K rows with three result rows/four workspace rows, text/binary formats,
snapshot stability during writes, and cancellation/timeout/disconnect with a
stalled reader. See `libpq-streaming.json` for the binary SHA and actual cases.

The real PostgreSQL JDBC driver passes all six original fetch-all queries through
1M at the unchanged 4,096 workspace/2,048 result-row budgets, with one and four
workers. Every generated value, unique ID and exact count is checked. Both
original 24-check size-scaling runs also pass. See `original-fetch-all.json` and
the four JUnit files. The local JVM uses UTC to match CI; Windows has no default
IANA timezone directory. An earlier local connection failure with the host's
Asia/Jerusalem setting is retained in the workspace and is not a query result.

Fresh full CI and stock PG16/18 archive round trips are pending. New CI evidence
must identify the final exact product pin; predecessor results do not qualify
this candidate. No release or README benchmark-lead claim follows from this
report.

## Required fresh decision

The [completed candidate campaign 46257946653](https://github.com/benor1470/dbMeter/actions/runs/46257946653)
qualifies all original correctness on product `e868cb6e` / ZPM `211aeee7`:
legacy JDBC, all original size/capacity and both sales suites, plus all six
complete fetch-all results on RAMSQL, PostgreSQL and IRDB. Every row/value through
1M is verified at unchanged 4,096 workspace / 2,048 result budgets. The complete
advantage decision is red: **7/16** cases meet every performance condition.
See `ci-46257946653/` for the actual decision and fetch-all provenance/counts.
Single-client sales mixes remain below IRDB (subset 0.57x, full 0.88x); PK
lookups remain below the 2x target. Sorting leads do not qualify other workloads.

Product CI for that pin separately fails detached extended-protocol idle timer
handling, read-only-transaction TypeInfo discovery and corrupt-final-WAL startup.
The follow-up candidate pins ZPM `a9ba1164`: admitted read-only transaction
Describe and explicit fail-closed corruption policies. RAMSQL shares command
cycle bookkeeping between detached/regular paths, selects fail-closed recovery
for ordinary/checkpoint/catalog WAL, and updates stale catalog fixtures to test
real row-type links and all native access-method rows. Full stock PG16/18 and
release CI must qualify the follow-up; earlier evidence does not transfer it.
Sig 0.6.6 upstream fixes address the old native compiler panic. The follow-up
selects hosted Sig 0.6.6 (manifest and all 562 stdlib sources verified) and
native source `385e9158`, whose compiler matches that release and whose native
probe workflow is green. Full product CI must still verify this combination.

Both actual native images now boot and pass protocol/SQL checks locally:
SB0X 20 tests/1,010 assertions and SB0K 17/996. Native startup additionally
required PL011 FIFO initialization in ZPM `65077f1d` and binary QEMU serial
transport on Windows, where terminal handling loses control bytes. The actual
UART, delegated traps, loader permissions, COPY and transaction paths execute.
Neither image provides TCP, WAL or SCRAM. See `boundary-followup/sb0*-066.json`.

Local stock PostgreSQL 18 tooling passes **49/49** checks on the recovery/Describe
follow-up, including archives in both directions. See `boundary-followup/stock-pg18.json`.
This used the hosted Sig 0.6.5 build; current 0.6.6 and PG16/18 CI qualification
remain separate requirements. The benchmark target and full performance losses
are unchanged.

The mandatory fetch-all job must consume all six original query results and
check every value, unique ID and exact count on all three engines. The 16 timed
cases keep three original-duration trials, a median throughput at least 2x the
faster reference, RAMSQL's minimum trial above both reference maxima, p99 within
10% of either reference and zero errors. Retain provenance, JUnit, JSON and
hardware/pressure evidence. Keep dbMeter PR2 unmerged until the entire decision
passes.

## Second complete campaign and final SDK follow-up

[Run 46277002165](https://github.com/benor1470/dbMeter/actions/runs/46277002165)
also passes every original correctness job, including all six fetch-all datasets
through 1M, on RAMSQL `8ca0b6c1` / ZPM `a9ba1164` with Sig 0.6.5. The complete
advantage decision remains **7/16**, so dbMeter PR2 remains unmerged. See
`ci-46277002165/` for exact decisions, provenance, JUnit and fetch-all values.

Product CI on that pin passes PG16/18 memory, PG18 durability/stock archives,
Windows native and all six hosted artifact executions. PG16 stock pg_dump
correctly refuses the advertised server major 18. The follow-up adds the
explicit `--postgres-compat 16|18` profile (PG18 default), coherently implemented
in pure Sig ZPM `83f1fbfd`, and requires unchanged stock archives in both
directions under the matching major profile. Source version presentation is
explicit; no dump rewriting or version-check bypass is allowed.

The Linux stalled-reader test was draining its artificially tiny receive window
long enough to hit normal connection idle expiry. With a 64 KiB receive budget,
it still proves a stable unread output window and a held SQL lock before each
interrupt. The actual CI Linux binary now passes cancel, timeout, disconnect,
connection reuse, text/binary results and MVCC snapshot checks with one and four
workers. Every interruption observes 98,304 unread bytes. See
`boundary-followup/linux-stream-64k.json`; this is functional WSL evidence and
does not measure performance. ARM native CI separately reported a runner
shutdown during compilation, requiring a fresh run.

Final qualification uses the verified Sig 0.6.6 SDK, ZPM `83f1fbfd` and native
compiler source `385e9158`. Local predecessor successes do not qualify that
combined pin; full source/release PG16/18 and native matrices remain required.

Sig 0.6.6 ReleaseSafe contracts pass on the `83f1fbfd` source: PostgreSQL
17,128 assertions / 1,295 packets / 4,096 fuzz inputs, store 3,275, WAL 11,019,
bounded wire streams 4,572, core scans 854 and existing stream integration 924.
The Debug PostgreSQL profile contract also passes 17,128 assertions. These
execute the version-profile branches and preserve the previous recovery and
bounded-stream regression checks; they do not replace stock-client CI.

The combined hosted build passes CLI validation and live psycopg profile checks
for PG16/PG18 with one and four workers: startup/settings/banner agreement,
prepared text/binary queries and TypeInfo in a read-only transaction. See
`boundary-followup/live-profiles-066.json` (binary SHA `1d97b43f59bea25f58b2943a0f32c5d077fdfd22b24d592c805db6c199f23332`).
Rebuilt native images with ZPM `83f1fbfd` also pass SB0K 17/996 and SB0X
20/1,010; see `boundary-followup/sb0*-066-final.json`. These use the published
SDK locally; the pinned native compiler bootstrap still requires full CI.
