# Analytics efficiency: the model, the floor and how it is measured

This note states what bounds RAMSQL's scan-dominated reads (dbMeter's
`s1000000_filter`, `sales-agg-subset` and `sales-agg` cases), what the engine
does about each bound, and the tools that measure how close it gets.

## The model

- With 8 clients on N vCPUs every statement runs on one core (scan lanes stay
  off once half of the CPU budget is busy), so throughput is
  `N / (mean single-thread CPU per statement)`.
- A scan that streams more than the caches hold is also bounded by memory:
  `throughput <= bandwidth / (bytes read per statement)`.
- With one client, scan lanes split each large scan over the idle CPUs, so the
  same two bounds apply to one statement at a time.

The floor of a scan is therefore its bytes per row at the information minimum
and the cost per row of a tight loop over them.

## Bytes per row

ZPM's committed scan projection stores every integral column at the narrowest
width its committed values need (`u8`, `u16`, `u32`, raw `i64`) as offsets from
the column's minimum, inside the region the `i64` projection always had
(ZPM docs/SQL_NARROW_SCAN.md). On the reviewer's sales table that is 13 bytes
per fact row instead of 56 (product 2, store 1, customer 2, date 2, quantity 1,
discount 1, amount 4); `grp` and `val` of the size-scaling table take 1 and 4
bytes instead of 16. TEXT columns of larger dimension tables keep dictionary
codes, so dimension maps are built from a sequential pass over the dimension's
projection instead of a version-row probe per fact key.

No capacity changes: the narrow form lives inside the existing
`8 x rows` bytes per column, so `--table-rows`, `--table-versions`,
`--table-integral-words`, `backing_bytes` and the memory ledger are unchanged.

## Tools

Both are `sig build` steps; neither is part of the default build.

- `sig build ramsql-scan-bandwidth` (`src/scan_bandwidth.sig`): the machine's
  streaming read bound, sequential 64-bit sums over 1 GiB on 1, 2, 4 and 8
  joined workers (best of three passes).
- `sig build ramsql-scan-oracle` (`src/scan_oracle.sig`): loads the reviewer's
  star schema (1M or 5M facts) or the 1M size-scaling table with the
  reviewer's generator formulas, runs each dbMeter query through the executor
  on one thread, runs a hand-written loop over the same committed narrow
  columns (width-typed, no decode buffer, no SQL machinery), checks both give
  the same answer, and prints ns/row, scan bytes/row and their ratio:
  `ramsql-scan-oracle subset|full|filter [repeat] [query|all] [rows|batch]`.
  The last argument keeps every fold row by row or a zone at a time (ZPM
  `docs/SQL_BATCH_FOLDS.md`); without it the table's size decides. The filter mode
  also times the size suite's top-N and the result path in process (a wire
  session without sockets: server and DataRow-encode nanoseconds per
  returned row). A query name runs that query alone, for profiles.

ZPM's `contract-sql-narrow-scan` asserts the deterministic counters: each
dense kernel reads exactly `rows x (sum of its narrow widths)` bytes of scan
columns and visits every row once, the dense DISTINCT fold runs in per-lane
compact arrays, the top-K reads `rows x width`, a projected filter writes 16
bytes per returned cell, and the oracle answers equal the SQL answers before
and after deletes.

The diagnostic hosted workflow (bench branches only) runs these tools, a
round-1/candidate/PostgreSQL rotation with dbMeter's unchanged client and
server arguments, per-query perf profiles, the oracle at x86-64 baseline,
v3 and v4, and a transparent-huge-page rerun on the same runner.
