# Consolidated SQL wave qualification

## 1 December follow-up

Source [46498718147](https://github.com/SB0LTD/ramsql/actions/runs/46498718147)
and full release [46498718075](https://github.com/SB0LTD/ramsql/actions/runs/46498718075)
passed for `5d415591` / ZPM `e9cd2290`, including all native jobs, six hosted
artifacts with 19 programs each, native SB0, four exact PG16/18 lanes, COPY,
benchmark and attestation. The 29-asset prerelease was published. A subsequent
ZPM platform safety contract exposed missing macOS recursion guards; the release
notes disclose it. The candidate pins the allocator-free fix `ceebd136` (archive
SHA256 `37bbd50989bb212feb44d961abb87312a90a2449790d017c76fe57fe985da8fc`)
and requires fresh complete qualification. Windows/Linux Debug and ReleaseSafe
safety contracts pass locally, including actual Linux 4 MiB stacks. These are
correctness checks, not new benchmark measurements. The 14/16 decision below
still applies only to its recorded pins.

## Original combined candidate

Candidate source includes the team's planner, analytics and PK/read integration
through ZPM `1dafda72`, plus pending streaming, typed PG16/18 tooling profiles,
strict WAL corruption handling, temporary toast namespaces and CLI argument
ownership. The immutable dependency is ZPM `aa904f943e8a28e33b6f50b441dd389b025d3429`
(archive SHA256 `9b9b85fd4bab2e98e06463e65b8a4fef40e50ca12387af9f81a857bb95535500`).
Reusable runtime code stays allocator-free Sig in ZPM; reactor policy, capacity
selection and independent client qualification stay in RamSQL.

## Verified locally on Sig 0.6.6

- Debug and ReleaseSafe contracts pass: PostgreSQL 17,128 assertions, PK path
  4,022, narrow scans 521,370, read diagnostics 159, temporary namespaces 721,
  equivalent forms 551, decorrelation 475, bounded wire streams 7,198, core
  streams 854 and existing stream integration 924. ReleaseSafe additionally
  passes store 3,280 and WAL 11,019 assertions.
- Linux runs PostgreSQL, streaming and temporary-namespace executables on a
  **4 MiB stack in both Debug and ReleaseSafe**, with all assertions executed.
- CLI checks pass. Real socket server checks pass 21 cases / 6,184 assertions.
- Real libpq/raw-wire streaming passes with one and four workers: 10K rows,
  a three-row result buffer, four-row workspace, text/binary results, stable
  snapshots during writes, and stalled-peer cancel/timeout/disconnect cleanup.
- PG16/PG18 profile presentation and prepared text/binary queries pass with
  one/four workers, including TypeInfo in a read-only transaction.
- Durability passes **90 cases / 3,150 assertions / five forced-crash cycles**,
  including out-of-line values and complete final-frame corruption refusal.

The first merged persistence test run failed because a newer fixture expected
recovery to discard a damaged acknowledged final record. That report remains
in the workspace. The server retains the required fail-closed policy; the
expanded test now requires startup/backup refusal without changing source bytes.
Physically incomplete final appends still repair at the existing cut points.

The reactor's cached wait-set optimization excludes unfinished streaming
responses. Fully flushed intermediate batches schedule further progress without
waiting for a new frontend request. Lazy/eager blocks retain the same statement
snapshot and cleanup rules. PostgreSQL archive harnesses select the requested
major profile, and a newer-server refusal fails qualification instead of being
counted as a completed round trip.

## Completed CI reports on Sig 0.6.6

[Source CI 46465790931](https://github.com/SB0LTD/ramsql/actions/runs/46465790931)
passes all four PG16/PG18 memory/durable lanes. Each durable lane completes
50 stock tooling, 10 large-object archive and 13 file/permission checks, with
actual plain/custom archive round trips both directions. No newer-server
refusal is counted as a success. Binary hashes agree within each lane.
The [strict inventory](https://github.com/SB0LTD/ramsql/actions/runs/46465790154)
is also green. The native OS suites and full release matrix are still pending.

[dbMeter 46464531096](https://github.com/benor1470/dbMeter/actions/runs/46464531096)
passes the original JDBC checks and all six complete fetch-all datasets through
1M on RAMSQL, PostgreSQL and IRDB. Every value, unique ID and exact row count
is checked at unchanged workspace/result budgets. The complete timed decision is **14/16**, so the benchmark PR remains
unmerged. This campaign uses runtime-identical `c929d974`; `35df4dd1` changes only
the stock-tool fixture's duplicate native-table creation.

Both original sales datasets now complete every check on all three engines.
All four sales advantage cases pass, including latency and separated trial
ranges: 3.16x/3.19x the faster reference for the 1M subset at one/eight clients,
and 3.96x/3.84x for the full 5M dataset. IRDB is the faster reference in all four.
The complete decision is 14/16. Eight-client PK misses the 2x target (100K
1.83x, 1M 1.50x); single-client PK passes at 2.07x/2.55x, alongside all filters,
top-N and sales cases. This is not an all-workload win.
The [report index](qualified-report-index.json) records source and report hashes;
the retained JSON files come from those completed CI artifacts.

Additional local checks on the same ReleaseSafe binary pass lazy transaction
blocks (7,927 assertions), statement reuse (11,537), PK requests (4,224), response
framing (805,324) and abandoned-peer cleanup. These verify implementation paths
and returned values; they do not qualify comparative performance.

An early API check runs all 14 ZPM CLI build/test steps and real Unicode/quoting/
child-exit forwarding with the merged Sig 0.6.7 runtime sources. Its 562 standard
library files match the installed 0.6.6 SDK byte-for-byte. The compiler used is
still published 0.6.6, so this does not qualify the future 0.6.7 SDK binaries.

The CI qualification follow-up also adds the focused retained-plan/lazy-block/read-response/
abandoned-peer checks to native CI and every exact hosted release artifact.
Bounded result streaming will execute with one/four workers on all hosted OSes,
including macOS. The runtime evidence list now requires all 19 integration
programs. Packaging and publication contracts pass locally; fresh CI must execute
the added gates before merging that follow-up.

Follow-up `f37cf7e` passes every native OS lane of the release workflow and all
four source PostgreSQL lanes. Source macOS and exact-artifact macOS ARM64 jobs
also retain runner-acquisition cancellations, so the full matrix is incomplete.
Windows ARM64 exposed a wrong diagnostic assertion: 202 correct responses used
202 sends, but 227 reactor visits included idle maintenance. `turns` cannot count
productive query work. The response test now records that counter, retains its
single-send/framing checks, checks every value on every exchange, and deliberately
idles between two exchanges. The local regression passes 1,203,322 assertions with
one send per response and extra idle visits. Fresh CI must qualify this test fix;
the 16-case dbMeter throughput, p99 and trial-separation criteria are unchanged.

The follow-up advances ZPM from `aa904f94` to `e9cd2290` (archive SHA256
`25af5f2fa8dafd7a104fd381c649eabcb32ef80f937718c8c7c1a29360f3bcbd`).
Its engine source is identical; only ReleaseSafe contract debug stripping and the
TDD record change. The product Windows source job hit its 75-minute ceiling
while compiling remaining tools after the main checks passed. Native jobs now
have 105 minutes, retaining all assertions. The preceding full release matrix
already passes all six hosted artifact executions, native SB0X/SB0K, COPY and
exact Linux PG16/PG18 qualification; its full native gate is incomplete. Fresh
complete CI must qualify the new source. The report index keeps the actual
original source identities and hashes rather than relabeling earlier reports.

## Remaining qualification

Do not merge based on predecessor or diagnostic runs. Require the combined
source/native OS matrix, real PG16/18 plain/custom archives in both directions,
large objects, privileges, recovery, COPY, exact release artifacts and native
SB0X/SB0K. Source 0.6.7 is consolidated in Sig; its release cycle follows the
remaining merges. Repin the verified released SDK and requalify downstream use.

dbMeter keeps all 119 original reviewer inputs, its legacy checks, six complete
fetch-all datasets through 1M on all three engines, original size/capacity
checks and real 1M/5M sales suites. All 16 timed cases retain three original
duration trials, >=2x the faster reference median, separated trial ranges,
p99 within 10% of either reference, zero errors and same-run provenance.
RAMSQL's application read cache stays disabled; IRDB's vendor cache remains
enabled and disclosed. The latest completed pre-wave campaign was still 7/16;
selected-query diagnostics do not qualify this candidate or a README claim.

General resumable filtered/sorted/joined/expression results, full PostgreSQL
conformance and broader production qualification remain open. No unlimited
resource or universal performance claim follows from this report.
