# dbMeter requirement qualification

The current candidate adopts ZPM main `4a78bff9`, including the merged wave-5/6
SQL, planner, domains/routines, temporary-table, privilege and catalog work.
Reusable implementation remains pure Sig in ZPM. RAMSQL uses an immutable
commit archive and verified SHA256; no sibling dependency or runtime shim.

The preceding RAMSQL main `17f3301e` still used ZPM `61f24e5e`. Its completed
[reviewer CI run](https://github.com/benor1470/dbMeter/actions/runs/46082654438)
passed all original correctness and capacity checks, plus all six legacy JDBC
checks on both RAMSQL and native PostgreSQL. All 16 timed cases were scored;
**7/16 met the complete significant-advantage gate**. Prepared lookups, the
single-client million-row filter and both sales mixes still missed criteria.
This run disabled RAMSQL's application read cache and enabled the indexed IRDB
reference's vendor cache. Earlier cached or selected-query wins remain scoped
to their own pins and settings. The 2x target has not changed.

The new pin requires a fresh campaign. An older run or a passing SQL feature
probe cannot qualify a later source or prove a performance claim.

| Required boundary | Qualification |
| --- | --- |
| Original 500-row JDBC example | Six named checks on RAMSQL and native PostgreSQL, including affected rows and rollback. The obsolete aggregate-must-fail expectation is explicitly replaced with COUNT(*) = 500; original SQL/data/CSV/Java remain unchanged. |
| Size scaling | All six original tables, 100 through 1M rows; all 24 checks; 200-byte text, nine columns and twenty additional tables. |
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
and the legacy update mix are outside the established 16-case speed matrix;
correctness coverage of updates/rollback does not establish their speed.
Broader PostgreSQL parity and 100M production qualification remain separate
open gates. No production or universal-performance claim follows from this file.
