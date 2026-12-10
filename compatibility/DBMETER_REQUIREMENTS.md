# dbMeter requirement qualification

> **0.5.0 status.** The `matched_performance` gate is still unproven and is
> deferred to 0.5.1. No result below was measured on the 0.5.0 binary; each
> qualifies only the image and Sig version it names.

## Shipped consolidation

ZPM #391 and RamSQL #137 are merged to main. Complete ZPM platform/native CI
46643149461/46643149951 and RamSQL source/release CI 46644271103/46644271110 pass.
The [published 29-asset review image](https://github.com/SB0LTD/ramsql/releases/tag/ci-v0.3.0-beta.3-run.46644271110.1)
passes all six hosted runtime lanes (19 programs each), native SB0 and stock
PG16/PG18 memory/durable round trips both directions. Metadata hashes verify;
the published and merged source trees match. This closes the stack/sleep/JSON
qualification failures recorded below.

The original dbMeter result remains 14/16 on its recorded Sig 0.6.6 source pins.
Sig 0.6.7 has published from merged master; its actual downstream SDK use and
the resulting product image still require fresh qualification and the unchanged
reviewer campaign. No older score qualifies a later SDK or image.

The next candidate replaces shared per-query reader/execution RMWs with ZPM
reader slots and cold-path worker-activity observations. Native Windows/Linux
Debug/ReleaseSafe concurrency contracts pass, including writer intent and
cooperative reader handoff; production writer/WAL exclusion is preserved.
It is not yet a measured speed improvement. Existing spin campaign
[46399170121](https://github.com/SB0LTD/ramsql/actions/runs/46399170121) shows
eight-client server kernel CPU about 10–15 us/query versus 1–3 us user CPU,
so engine improvements alone cannot be assumed to close the end-to-end gap.
Use one combined actual-SDK/source qualification and original benchmark
campaign after this coherent change, without retesting spin-window variants.

Local Windows qualification also uses high-resolution `perf_counter` for sleep
duration assertions. The 1 ms tolerance is unchanged: 60 real 20 ms sleeps
measured at least 21.3 ms by QPC, while Python 3.11's coarse GetTickCount64 clock
falsely reported 12 below the bound. Actual published SDK hashes for Windows,
Linux x64 and Linux ARM verify, and all 562 Windows stdlib sources match the
pinned Sig 0.6.7 source. Full actual-SDK CI remains required.

The verified Sig 0.6.7 Windows SDK builds the complete server and passes its
22-case wire suite (6,934 assertions), simple/extended writer exclusion and
cancellation, 640 prepared binary reads, 800 durable updates/restart and 192
join/CTE reads. The PK path contract passes 4,224 assertions, retaining exactly
one receive/send per exchange with both zero and 200 us spin bounds. Native
worker/gate contracts pass on this actual SDK too. These are correctness checks,
not local comparative benchmarks; the unchanged CI speed gates remain open.

The latest native/source candidate completed
[46542578545](https://github.com/SB0LTD/ramsql/actions/runs/46542578545): all four
native OS suites and all four actual PG16/PG18 memory/durable lanes pass.
Each durable major records 50 stock, 10 large-object archive and 13 file checks,
including plain/custom round trips both directions. Exact-artifact release
[46542578486](https://github.com/SB0LTD/ramsql/actions/runs/46542578486) stops on a
Windows sleep completing after 188 ms instead of 200 ms; publication is blocked.
The current ZPM pin adds monotonic relative sleeps and production-worker JSON
qualification. Deterministic negative controls fail the old sleep implementation;
Linux Debug/ReleaseSafe pass 1,011 SQL-function, 3,285 Store and 8,051 JSON
assertions. The wire lower-bound check is tightened, not relaxed. Fresh complete
platform/product/release CI must qualify this newer runtime before merge.
The actual Windows ReleaseFast server also passes 219 repeated-sleep, timeout,
cancel and recovery assertions with one worker and another 219 with four workers.
These are local correctness checks, not CI throughput measurements.

The 1 December candidate pins pure-Sig ZPM `8df98c76` by immutable archive and
verified SHA256. It fixes macOS main/worker stack discovery and thread-local
recursion guards after complete sharded qualification exposed an RB-01 crash.
Windows and actual Linux 4 MiB Debug/ReleaseSafe safety executables each pass
358 assertions and replay 63 records. Mandatory macOS Debug/ReleaseSafe stack
tests, all 15 platform shards and fresh full product CI must qualify this fix.
The Linux follow-up conservatively reports worker depth below its initial
frame: procfs may merge the stack with adjacent readable mappings. The
existing safety floor and upper-bound assertion are preserved; Linux 4 MiB
Debug/ReleaseSafe reruns each pass 358 assertions/63 records. The initial
native CI failure remains recorded. The older PG16 source lane also records
a reference-only COMMIT timing failure; the new full lane must pass unchanged.
It combines the team's
planner, narrow analytics, PK/read path, capacity and locking work with bounded
PostgreSQL result streaming, strict complete-frame WAL recovery and explicit
PG16/PG18 tooling profiles. Shared implementation stays in ZPM; server policy
and independent integration qualification stay here.

[Source CI 46498718147](https://github.com/SB0LTD/ramsql/actions/runs/46498718147)
and [release CI 46498718075](https://github.com/SB0LTD/ramsql/actions/runs/46498718075)
pass the complete preceding candidate `5d415591`, including all four PG16/PG18
memory/durable lanes. Downloaded durable reports for
each major contain **50/50 stock tooling**, **10/10 large-object archives** and
**13/13 file/permission** checks. They perform plain/custom archives in both
directions, record a consistent binary hash within each lane, and contain no
newer-server refusal. All six exact hosted artifacts execute 19 integration
programs; native source, COPY, SB0X/SB0K and exact Linux PG16/18 gates pass.
The [29-asset prerelease](https://github.com/SB0LTD/ramsql/releases/tag/ci-v0.3.0-beta.3-run.46498718075.1)
is published with the subsequently discovered macOS issue in its notes.
These successes do not qualify the new dependency pin or imply full PostgreSQL
parity. Earlier timeout/provider/test failures remain recorded as failures.

[dbMeter campaign 46464531096](https://github.com/benor1470/dbMeter/actions/runs/46464531096)
uses runtime-identical source `c929d974`: the follow-up only corrects duplicate
native-table creation in the stock-tool test fixture. It passes all six full
fetch-all results on RAMSQL, PostgreSQL and IRDB at unchanged workspace/result
budgets, checking every value, unique ID and exact count through 1M. The original
500-row JDBC checks also pass with all 119 frozen inputs intact. Both original
1M/5M sales suites pass every check on every engine, and all four sales advantage
cases pass: 3.16x/3.19x the fastest reference for the subset at one/eight clients,
3.96x/3.84x for the full dataset. IRDB is the faster reference in these cases.
The complete unchanged advantage decision is **14/16**. Eight-client PK lookups
miss the 2x throughput gate (100K: 1.83x, 1M: 1.50x); their single-client cases
pass at 2.07x and 2.55x. All filters, top-N and four sales cases pass. Hosted SDK is checksum-verified Sig
0.6.6; release and requalification on Sig 0.6.7 remain required.

The latest completed predecessor campaign
[46292319728](https://github.com/benor1470/dbMeter/actions/runs/46292319728)
passed correctness but only **7/16 complete performance gates**. RAMSQL's
application read cache remains disabled; the indexed IRDB reference retains its
disclosed vendor cache. Neither older nor selected-query results qualify the
current source or an overall advantage claim. The 2x target has not changed.

| Required boundary | Qualification |
| --- | --- |
| Original 500-row JDBC example | Six named checks on RAMSQL and native PostgreSQL, including affected rows and rollback. The obsolete aggregate-must-fail expectation is explicitly replaced with COUNT(*) = 500; original SQL/data/CSV/Java remain unchanged. |
| Size scaling | All six original tables, 100 through 1M rows; all 24 checks; 200-byte text, nine columns and twenty additional tables. |
| Original fetch-all correctness | All six unmodified fetch-all queries must return their complete original row counts on every engine. Failure, missing evidence or a skipped job blocks the overall decision independently of timed results. |
| Sales subset and full data | Actual 1M and 5M facts with five dimensions, all seven checks per suite, independent totals and original expected CSVs. |
| All 16 performance cases | Original 100K/1M PK/filter/top-N at 1/8 clients, and both original six-query weighted sales mixes at 1/8 clients. |
| Unchanged decision | Three original-duration trials, zero errors, 2x the faster reference's median, separated trial ranges and p99 no more than 10% worse than either reference. |
| References and integrity | Native PostgreSQL and real IRDB, clustered primary keys saved/reloaded and verified, cache policy disclosed, 119 frozen original input files, exact pins, binary hashes and same CI run/attempt. |
| Product integration | Native Sig tests/platforms and stock PG16/18 dump/restore both directions, large objects, permissions and WAL recovery. |

The benchmark uses the hosted capacity profile (32 tables, nine columns,
200-byte inline cells, integral version banks), not a smaller build selected
to fit CI. It retains the full data and does not lower any threshold. A source
qualification does not establish an exact downloaded release's performance.

The [reviewer workflow PR](https://github.com/benor1470/dbMeter/pull/2) remains
unmerged until its complete advantage decision is green. Its
`ci/REQUIREMENTS.md` maps the individual requirements and exclusions. Fetch-all
and the legacy update mix are outside the established 16-case speed matrix.
Fetch-all has a separate mandatory correctness gate. The former
10K/100K/1M `54000 WorkspaceCapacity` failures are fixed for eligible direct
column projections by one pinned MVCC snapshot and bounded owned result/wire
batches. No original SQL is paginated and the normal 4096 workspace/2048 result
budgets are retained. General resumable filtered, sorted, joined and expression
results remain open, along with SQL cursor streaming and multiple simultaneous
streaming scans per connection. Existing finite limits remain documented.
Correctness coverage of updates/rollback does not establish their speed.
Broader PostgreSQL parity and 100M production qualification remain separate
open gates. No production or universal-performance claim follows from this file.
