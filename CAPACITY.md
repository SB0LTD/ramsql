# Capacity and admission planning

Every capacity of RAMSQL is fixed memory: a runtime budget chosen at startup,
or a build option compiled into the binary. Nothing grows on demand. Going
past a limit fails the statement with a SQLSTATE and changes nothing:

- **54000** (program_limit_exceeded): most catalog, text, column, session
  and pool limits.
- **54001** (statement_too_complex): parser depth, expression nodes, query
  blocks and CTEs, routine nesting.
- **53200** (out_of_memory): write sets, change records, row locks, version
  slots, transactions and savepoints.
- **53300** (too_many_connections): every client slot is taken.

The connection stays usable after any of these errors.

**The quickest start is `--capacity auto`.** It reads this machine's memory
(physical, cgroup v2 and Windows job limits) and CPU affinity, then sizes
every budget you did not set yourself: rows per table, query workspace rows,
clients and read workers. Options you pass explicitly always win, so
`--capacity auto --table-rows ...` keeps your per-table layout and sizes the
rest. Add `--capabilities` or `--machine-capacity` to see the plan without
starting a server; a starting server prints one line with the choice.

**Tables take memory for the columns they have.** In builds with typed
storage (every hosted release), each table's rows are packed by its own
schema: a SMALLINT takes 2 bytes, a DATE 4, a BIGINT 8, a UUID 16, and a
CHAR(n) or VARCHAR(n) column up to its declared length. A table's row memory
is charged to the memory budget at `CREATE TABLE` (rows x versions x packed
row size) and returned at `DROP TABLE` once no snapshot reads the table. A
table whose rows do not fit fails `CREATE TABLE` with 53200 and nothing else
changes. Startup no longer reserves row data for empty table slots.

Run `ramsql --capabilities` with the runtime options you deploy. It reports
every value below for that binary and those options without allocating the
database, opening a WAL or listening. It also reports the bytes each part
reserves: `backing_bytes`, `write_set_bytes`, `query_workspace_bytes`,
`result_bytes_per_client`, `output_bytes_per_client` and
`client_metadata_bytes`. `--machine-capacity` adds the machine's memory plan.
These reports describe the configuration. They are not an RSS forecast or a
guarantee that every statement fits.

## Runtime budgets (startup options)

| Option | Default | What it bounds | At the limit |
| --- | --- | --- | --- |
| `--rows N` | 4,096 | Stored rows per table (uniform). With table banks, the most rows one table grows to | 54000 (RowCapacity) |
| `--table-memory SIZE` | 8 tables at `--rows` plus every table slot at its first block (29.8 MB at the defaults) | Table banks: each database's table storage region. Tables take blocks from it at `CREATE TABLE`, move to larger blocks as they grow and return them at `DROP TABLE` | 53200 (VersionCapacity) |
| `--schema-memory SIZE` | room for every table slot with 16 columns on average (about 200 MB, resident only as used) | Table banks: each database's catalog and definition region: table definitions, column lists, view text and column summaries | 53200 (CatalogCapacity) |
| `--initial-rows N` | 16 (at most `--rows`) | Table banks: row slots a new table starts with; it moves to a block twice as large as it grows | none |
| `--storage-stats` | off | Prints one JSON line of table and schema memory in use whenever the server goes idle | none |
| `--table-rows n,...` | `--rows` | Stored rows per table slot, in CREATE order. With table banks, a plan: a table grows to the largest of `--rows` and the entries, and `--table-memory` defaults to the sum of the listed tables | 54000 |
| `--versions N` / `--table-versions n,...` | 2 x rows (8,192) | Row-version slots per table. Dead versions are reclaimed once no live snapshot can see them | 53200 (VersionCapacity) |
| `--work-rows N` | the largest table's rows (4,096 to 1,048,576) | Query workspace rows for sorts, groups, joins, DISTINCT, windows, CTEs and set operations (2 x columns cells each). Each read worker gets its own copy | 54000 (WorkspaceCapacity) |
| `--result-rows N` | 8,192 | Rows one statement returns (also cursors' and COPY TO's source) | 54000 (RowCapacity) |
| `--tx-writes N` | the largest table's versions (4,096 to 1,048,576) | Rows (and catalog entries) one transaction changes | 53200 (WriteSetCapacity) |
| `--bulk-write-sets N` | 2 | Transactions at once that change more than 4,096 rows (`-Dtx-writes`) | 53200 |
| `--transaction-bytes N` | 512 x `--tx-writes`, between 1 MiB and 64 MiB, and at least 2 x `--max-value-bytes` + 64 KiB | One transaction's encoded change record (including every out-of-line value it writes), and the WAL recovery buffer | 53200 (TransactionLogCapacity) |
| `--value-heap-bytes N` | 64 MiB (0 turns out-of-line values off) | Stored values longer than `-Dtext-bytes`, all tables of one database | 53200 ("value heap exhausted"; the statement rolls back) |
| `--max-value-bytes N` | 1 MiB (at most the heap) | One text, varchar, json, jsonb or bytea value, stored or computed; also one string literal | 54000 |
| `--value-scratch-bytes N` | 16 x `--max-value-bytes` | Out-of-line values one statement computes, kept until it ends (per database, and per read worker) | 54000 (WorkspaceCapacity) |
| `--cursor-rows N` | max(`-Dcursor-rows` 4,096, 2 x `--result-rows`) | The shared cursor pool of all sessions (DECLARE and PL/pgSQL FOR loops), in rows of 48 cells: N x 48 cells, each cursor's row taking its own column count, so a two-column cursor holds 24 x N rows and a 1,600-column one 48 x N / 1,600 (491 at the default 16,384). One cursor or loop query must also fit `--result-rows` | 54000 |
| `--max-clients N` | 16 (1..60, or 128 with `-Dhosted-client-ceiling=128`) | Connections | 53300 |
| `--workers auto\|N` | automatic | Socket reactors and concurrent PostgreSQL readers; writes share one SQL lane | startup error |
| `--large-object-pages N` | 0 | Committed 2 KiB large-object pages | 54000 |
| `--read-cache-bytes N` | 0 | Shared read-result cache | falls back to execution |
| `--max-query-work N` | 0 (unlimited) | Execution checkpoints per statement | 54000 (QueryWorkLimit) |
| `--idle-ms N` | 30,000 | Idle socket timeout | connection closed |
| `--reactor-spin-us N` | 200 (0..100,000; 0 always sleeps) | How long a parallel reactor keeps probing its sockets after traffic before sleeping (adaptive, see OPERATIONS.md) | startup error |
| `--no-huge-pages` | huge pages on (Linux) | Back the store (regions of 64 MiB or more whose budget covers them) with transparent huge pages via `MADV_HUGEPAGE`; this flag keeps 4 KiB pages | none |
| `--reactor-stats` | off | One JSON line of socket/request counters per parallel reactor when it becomes idle (diagnostics, contracts) | none |
| `--capacity auto\|manual` | manual | `auto` sizes `--rows`, `--work-rows`, `--max-clients`, `--workers` and `--value-heap-bytes` from the machine plan (see below); explicit options win | startup error |
| `--row-storage typed\|dense` | typed where the build has typed banks | `typed` packs each table's rows by its schema and charges them at CREATE TABLE; `dense` reserves rows of the compiled width for every slot at startup. Fixed banks (`--table-integral-words`) and shared table maps use dense | startup error |
| `--fact-summaries N` | `-Dfact-summaries` (32) | Exact fact-table summaries built on first use; slots are reserved address space charged to the memory budget only when built | startup error above the compiled ceiling |
| `--memory-budget`, `--os-headroom` | machine plan | Region admission | 53200 at accept; at startup a message naming the bytes needed and granted |

### Automatic capacity (`--capacity auto`)

The machine plan grants the server its available memory less an OS
headroom (`new_region_bytes` in `--machine-capacity`). Auto charges at most
nine tenths of that grant at the expanded peak, every client admitted and
every reader provisioned, and keeps the rest for large results, value
scratch and surplus grants:

1. **Clients:** up to the client ceiling, using at most 15% of the grant.
2. **Readers and workspace:** one reader per usable CPU, halved until each
   reader's query workspace can hold at least 32,768 rows within a quarter of
   the grant above the smallest plan. `--work-rows` is the largest that fits.
3. **Values:** an eighth of the grant (at least the 64 MiB default) becomes
   the value heap for stored values longer than `-Dtext-bytes`, unless
   `--value-heap-bytes` is set.
4. **Storage:** the largest uniform `--rows` (versions twice that) that keeps
   the whole charge inside nine tenths of the grant.

Every table slot gets the same rows because the schema is not known at
startup. When you know your large tables, pass `--table-rows` and let auto
size the rest: with a 7.7 GB grant, `--capacity auto --workers 4 --table-rows`
with one 1,000,000-row fact table chose 98,304 work rows and 60 clients.

**Startup admission.** Before mapping anything the server checks that its
startup regions fit the grant. The default headroom (a sixteenth of memory,
at most a quarter) is a policy, not a measurement: when only that default
stands in the way, the server keeps the minimum headroom (256 MiB or 1/64 of
memory) and prints a warning. An explicit `--os-headroom` is never lowered.
Otherwise startup fails with a message naming the bytes needed, the bytes
available and the options to change.

Write sets: every transaction slot owns `-Dtx-writes` (4,096) entries of 12
bytes. A transaction that changes more moves into one of `--bulk-write-sets`
shared slices of `--tx-writes` entries. It holds the slice until it commits
or rolls back. With the defaults, two transactions at once can each rewrite
the largest table. A third large one fails with 53200, while small
transactions are unaffected. `write_set_bytes` reports the region:
`transactions x 4,096 x 12 + bulk x tx_writes x 12`, which is 3.2 MB at the
stock `--rows 4096`. WAL replay validates each record against an overlay
sized for the largest record (`replay_overlay_bytes`: 48 bytes per entry, at
least four entries per row of `--tx-writes` or of the largest table, rounded
up to a power of two). Write sets, overlay and cursor rows are carved from the
storage region that `backing_bytes` reports. The overlay covers
`max(--tx-writes, min(largest table rows, --transaction-bytes / 8))` rows,
because a record never exceeds the change buffer and spends at least 8 bytes
per row. A `--memory` server replays nothing: it plans the smallest overlay (about
3 KB; at 32,000,000 rows the full one was 1.6 GB) and no pool for replayed
column definitions (20 MB). A transaction that writes
large-object pages stays within `-Dtx-writes` entries.

The change buffer must hold a transaction's whole encoded change record:
about two row images for each updated row. **Never restart with a smaller
`--transaction-bytes` than a WAL was written with.** Recovery needs the
largest record in the WAL. A smaller buffer refuses to start, and nothing is
lost.

### Out-of-line values

A text-like value (text, varchar, json, jsonb, bytea) of at most
`-Dtext-bytes` stays inside its cell. A longer one is stored out of line in
the database's value heap, built in the statement scratch and copied into
each client's result (ZPM value heap, `docs/SQL_VALUE_HEAP.md`). An UPDATE
that does not change a large column shares its bytes with the old version.
Heap blocks are reclaimed with the row versions that hold them: when an
allocation does not fit, dead versions no snapshot sees are vacuumed and
unreferenced blocks are swept. Values replay from the WAL into the heap.

The defaults are chosen for production JSON documents and text on a
modest host. One value up to 1 MiB covers documents and long text; values
still arrive inside one PostgreSQL message (64 KiB, see Fixed limits), so
larger ones are built on the server. The 64 MiB heap holds 64 maximum
values or tens of thousands of small documents. The statement scratch is
16 x `--max-value-bytes` (16 MiB): every step that builds a value (`||`, a
cast, `repeat`, an input function) keeps its result until the statement
ends, so composing one value takes several times its size (a 1 MB jsonb
document built from text takes about 9 MB). Heap and scratch add 80 MiB to
`backing_bytes` for each database, plus under 16 bytes of padding before
each: both start on a 16-byte boundary after the cursor pool, so growing an
earlier region (such as `--query-refs`, 4 bytes each) moves `backing_bytes`
in 16-byte steps. Each read worker reserves its own
scratch of the same size, charged to admission only while a statement uses
it, like client results (`read_context_payload_bytes_per_worker` includes
it). Every client's result region grows by `--max-value-bytes` and its
response buffer by twice that (text output of bytea is twice its size);
admission charges the bounded working set. Pages a connection keeps resident
beyond it are charged as a surplus grant while the connection is active, and
returned, with the grant, once it has been idle for 250 ms (OPERATIONS.md,
client memory admission). Each client and each read worker hold at most one
such grant, so the ledger has three slots per client and per worker. `--transaction-bytes` defaults to at least two
maximum values plus 64 KiB, because a change record carries every value a
transaction writes; with the stock profile its default (4 MiB) is already
larger. An explicit smaller `--transaction-bytes` lowers the default
maximum value to fit two of them. Raise the three value options together
for larger values; `--value-heap-bytes 0` keeps every value within
`-Dtext-bytes` (54000 TextCapacity), as before.

`--capabilities` reports `value_heap_bytes`, `value_scratch_bytes`,
`max_value_bytes` and `result_value_bytes_per_client`. Out of line today:
stored text, varchar, json, jsonb and bytea; computed `||`, `repeat`,
`upper`/`lower` and the other string functions, casts between text, json
and jsonb, text and bytea input, `string_agg`, `json_agg` and `jsonb_agg`
(ZPM `docs/SQL_VALUE_HEAP.md` lists them). Other producers (`format`,
`concat`, `encode`/`decode`, a bytea-to-text cast, regex functions, JSON
builders, `array_agg`) still return 54000 beyond `-Dtext-bytes`. Routine
variables and cursor rows keep values within `-Dtext-bytes`.

`--rows`, `--versions`, `--work-rows` and `--tx-writes` scale together by
default, up to 1,048,576 rows. Raising `--rows` alone lets one statement
sort, group or rewrite a whole table of that size. Beyond it, or to trade
capability for memory, set `--work-rows`, `--tx-writes` and
`--transaction-bytes` explicitly: each read worker holds a copy of the query
workspace, and a 1,048,576-row workspace of the hosted profile is about
4 GB. A rewrite of every row also needs about two row images per row in
`--transaction-bytes`.

## Build options

Hosted release archives use the defaults below, plus `-Dtext-bytes=200
-Dintegral-version-banks=true`. Change any of
them with `sig build -D<option>=N`. Every value appears in `--capabilities`.

### Tables, values and statements

| Option | Default | Bounds | At the limit |
| --- | --- | --- | --- |
| `-Dtable-banks` | true | Table and schema memory bound at startup (see [Table and schema memory](#table-and-schema-memory-table-banks)). `false` restores per-slot storage with the old limits below | |
| `-Dtables` | 4,096 with table banks (1..65,536); otherwise 8 (1..255) | Tables, views, materialized views, partitions and every session's temporary relations, together | 54000 (TableCapacity) |
| `-Dcolumns` | 1,600 with table banks (1..1,600, PostgreSQL's limit); otherwise 8 (1..255) | Stored columns per table, view, CTAS and VALUES row; ORDER BY / GROUP BY keys | 54000 (ColumnCapacity) |
| `-Dkey-columns` | 32 with table banks (at most `-Dcolumns`) | Columns of one primary key, unique constraint or index key (PostgreSQL: 32) | 54000 |
| `-Dview-dependencies` | 256 with table banks (at most `-Dtables`) | Relations one view depends on | 54000 |
| `-Dprojection-columns` | 1664 | SELECT result columns, up to 1664 (PostgreSQL's target-list limit). Result storage is sized at 48 cells a row; a wider row takes more of it | 54000 |
| `-Dtext-bytes` | 128 (hosted 200; 1..65,535) | Inline threshold: text, varchar, json, jsonb and bytea values up to this size stay in their cell; longer ones go out of line (see Out-of-line values). With `--value-heap-bytes 0`, and for arrays, records, ranges, xml and producers that do not spill yet, it bounds every value | 54000 (TextCapacity) |
| `-Drelations` | 16 | FROM items per query block | 54001 |
| `-Dsubqueries` | 256 (1..1,024) | Query blocks a statement binds to: the statement, every WITH query, derived table and subquery take one, a UNION branch two (so about 127 branches). A statement may be written in twice as many blocks (512), because identical uncorrelated subqueries share one. One expression still nests at most `-Dexpr-depth` deep: about 63 operands in one AND, OR or arithmetic chain, 31 nested scalar subqueries | 54001 (the message names the limit) |
| `-Dctes` | 64 (1..1,024) | WITH queries per statement | 54001 |
| `-Dpredicates` | 8 | Leaf predicates one compact-scan filter holds. WHERE, JOIN ON, MERGE ON and policy conditions take any number; a condition with more leaves uses general evaluation | none (slower) |
| `-Dexpr-nodes` | 65,534 (max: node handles are 16 bits) | Expression nodes per statement, all query blocks together; a multi-row VALUES of about 16,000 three-column rows | 54001 |
| `-Dexpr-depth` | 64 | Parser nesting depth | 54001 |
| `-Dexpansion-bytes` | 65,534 (max) | One view definition, and statement text plus every view expansion it reads | 54000 (TextCapacity) |
| `-Dcopy-line-bytes` | max(8,192, a full-width row escaped) | COPY FROM row bytes each connection holds inline. A longer row borrows pages for itself and its decoded fields (3 x the row, doubling as rows grow), charged to `--memory-budget` and returned when the COPY ends | 53200 when the budget cannot cover the row |
| `-Dnumeric-digits` | 64 (1..76) | NUMERIC significant digits; scale is at most 120 | 54000 |
| `-Djson-depth` | 128 | JSON nesting | 54001 |
| `-Djsonpath-nodes` / `-Djsonpath-items` | 512 / 512 | One jsonpath and its evaluation | 54001 / 54000 |
| `-Dlist-keys` | 64 | GROUP BY, ORDER BY, DISTINCT ON and WITH TIES keys of one query block, and the items of one ROLLUP/CUBE (GROUPING SETS keep their 64-key mask). Independent of `-Dcolumns` | 54000 |
| `-Dblock-aggregates` | 64 | Distinct aggregate calls of one query block (equal calls count once) | 54001 |
| `-Dwindows` / `-Dwindow-key-pool` | 64 / 1,024 | Window definitions of one statement and the PARTITION BY / ORDER BY keys they share | 54001 |
| `-Dwindow-keys` | 32 | Keys of one window | 54001 |
| `-Dblock-windows` / `-Dblock-window-keys` | 32 / 256 | Window functions of one query block and their keys | 54001 |

`-Dsubqueries`, `-Dctes` and `-Dexpr-nodes` size the statement workspace:
the parsed blocks, plans and expression nodes of the statement being run.
There is one per database and one in every read worker's context, so the
defaults are paid `1 + workers` times. With ZPM's reference configuration
(8 columns, 48 projection columns, 8 relations, 128-byte text, 8,192
expression nodes) a workspace is 2,368,832 bytes at 32 / 16 and 7,906,048
bytes at 256 / 64; one unit of `-Dsubqueries` is 23,776 bytes (two parsed
blocks, one plan and its share of the statement pools), one unit of `-Dctes`
3,888 bytes and one expression node 168 bytes (ZPM `docs/SQL_CAPACITY.md`).
Measured on the hosted profile (9 columns, 16 relations, 200-byte text):

| | bytes |
| --- | ---: |
| one unit of `-Dsubqueries` | 33,496 |
| one unit of `-Dctes` | 4,004 at 32 blocks, 4,900 at 256 |
| one expression node | 168 |
| `read_context_payload_bytes_per_worker` at 32 / 16 / 16,384 (the former defaults) | 40,200,752 |
| `read_context_payload_bytes_per_worker` at 256 / 64 / 32,768 | 50,691,568 |

So the defaults above add 10,490,816 bytes to every read worker's context
(charged to admission with the worker) and 10,566,368 bytes to the server's
static memory, where the database's own workspace lives (the executable's
zero-initialized data grows from 39,418,405 to 49,984,773 bytes; it is not
part of the memory ledger and becomes resident as statements use it). Client
metadata, result and response buffers, `backing_bytes` and
`query_workspace_bytes` (the row workspace, `--work-rows`) do not depend on
them. To build for small machines, lower the three options together:
`-Dsubqueries=32 -Dctes=16 -Dexpr-nodes=16384` restores the former sizes.

### Catalog

| Option | Default | Bounds | At the limit |
| --- | --- | --- | --- |
| `-Dschemas` | 64 (max 255) | User schemas | 54000 |
| `-Dtable-indexes` | 8 (max 64) | Secondary indexes per table. Each binds index storage in every table slot: about 0.5 MB per index per slot at 8,192 versions | 54000 (IndexCapacity) |
| `-Dtable-constraints` | 32 | CHECK, UNIQUE and composite PRIMARY KEY constraints per table | 54000 |
| `-Dsequences` | 2 x tables, 64..255 (at least tables up to 255) | Sequences, including SERIAL and IDENTITY columns | 54000 |
| `-Droutines` / `-Dtriggers` / `-Drules` / `-Dcasts` | 255 / 255 / 128 / 64 (max 255) | Function and procedure, trigger, rule and cast versions | 54000 |
| `-Droutine-bytes` | 4,096 | A routine body, trigger WHEN or rule qualification. Stack use per nesting level scales with it | 54000 |
| `-Droutine-depth` | 16 | Nested routine calls and trigger firings | 54001 |
| `-Droutine-args` / `-Droutine-variables` | 16 / 32 | Arguments per routine; PL/pgSQL variables per frame | 54000 |
| `-Dnested-statements` | 8 | Statements running inside a statement | 54001 |
| `-Dcatalog-objects` | 512 | Roles, memberships, grants, owners, policies, comments, types and other catalog-object versions, including dead ones until reclaimed. Each one adds about 4 KiB to every client's result buffer and 12 KiB to its response buffer, so it stays modest | 54000 |
| `-Dobject-text-bytes` | 1,024 | One catalog object's text: a policy's expressions, an enum's labels, a comment (a comment literal is also bounded by `-Dtext-bytes`) | 54000 |
| `-Dpolicy-roles` | 16 | Roles one policy names | 54000 |
| `-Dtemp-relations` | 255 | Temporary relations per session (a count only: they use table slots like other relations, so nothing is reserved per session) | 54000 |

Every transaction slot (clients + 2) can hold a temporary schema, so idle
pooled sessions never lock others out of temporary tables.

### Sessions, locks and notifications

| Option | Default | Bounds | At the limit |
| --- | --- | --- | --- |
| `-Dsavepoints` | 64 | Savepoints per transaction | 53200 |
| `-Dconstraint-modes` | 32 | SET CONSTRAINTS names per transaction | 54000 |
| `-Drow-locks` | 16,384 | Row locks of all transactions: FOR UPDATE / SHARE and foreign-key checks (a lookup scans the table) | 53200 (LockCapacity) |
| `-Dshare-holders` | 32 | Holders of one locked row or advisory key, such as concurrent inserts under one parent row | 53200 / 54000 |
| `-Dadvisory-locks` | 4,096 | Advisory-lock keys of all sessions | 54000 |
| `-Dcursors` | 128 | Open cursors, all sessions, including PL/pgSQL FOR loops (their rows: `--cursor-rows`) | 54000 |
| `-Dlisten-channels` | 64 | LISTEN channels per session | 54000 |
| `-Dnotify-queue` / `-Dnotify-pending` | 1,024 / 256 | Committed notifications not yet read by every listener; uncommitted NOTIFYs | 54000 |
| `-Dnotify-payload-bytes` | max(256, text-bytes), at most 8,000 | NOTIFY payload | 54000 |
| `-Dpool-reserve-divisor` | 4 (0 disables) | Fair share of row locks, advisory locks and cursors, described below | the pool's error |

**Fair shares.** Row locks, advisory locks and cursors are shared by every
session. With `-Dpool-reserve-divisor=4`, a quarter of each pool is kept
back. Once only that quarter is free, a transaction (row locks) or session
(advisory locks, cursors and their rows) that already holds a quarter's worth
is refused. A session holding less is never refused while reserved entries
remain. One client can still take three quarters of a pool, but it cannot
deny everyone.

**Long snapshots.** A dead row version is reclaimed as soon as no live
snapshot can see it, even while an older snapshot stays open. A REPEATABLE
READ transaction (pg_dump, a long report) keeps only the versions it reads.
Writers keep updating hot rows, and catalog-object churn (comments, grants)
keeps working. A version that a snapshot can still see is kept: versions
written before the snapshot and deleted after it fill the arena only when
that many distinct rows change while the snapshot is open.

### Compiled server profile

| Option | Default | Bounds |
| --- | --- | --- |
| `-Dclients` | 16 | Default `--max-clients` |
| `-Dhosted-client-ceiling` | 60 (or 128) | Largest `--max-clients`; transaction slots are the ceiling + 2 |
| `-Drows` / `-Dversions` / `-Dwork-rows` / `-Dresult-rows` | 4,096 / 8,192 / 4,096 / 8,192 | Runtime defaults |
| `-Dcursor-rows` | 4,096 | Smallest default `--cursor-rows` |
| `-Dtx-writes` | 4,096 | Write-set entries every transaction slot owns |
| `-Dtransaction-bytes` | 1 MiB | Smallest default change buffer |
| `-Dtimezones` | 8 | Cached named time zones (16 KiB each) |
| `-Dsummary-groups` | 256 | Exact group summaries per supported column. Queries use ordinary execution beyond this budget. |
| `-Drollup-columns` | 16 | Key columns per table that keep those group summaries: the first N of a supported type (with table banks, fewer past 128 columns: N x 128 summary cells per group, at least one key). Each group holds one summary per column of its table. With table banks they take table memory as groups appear (8 per key at first, doubling up to `-Dsummary-groups`, never the last eighth of `--table-memory`); otherwise `-Dsummary-groups` groups in memory charged with the table's rows (typed rows) or the storage plan (dense) |
| `-Dworkspace-row-cells` | 32 | Row width `--work-rows` counts. Rows take their own width in the query workspace, so a workspace of N work rows holds N rows of up to 32 columns and proportionally fewer wider ones, instead of reserving the widest compiled row for each |
| `-Dfact-summaries` | 32 | Exact fact-table summaries and key dictionaries that readers build on first use and keep until the table changes. This is the compiled ceiling; `--fact-summaries N` lowers it at startup. Slots live in runtime memory, not in the executable: the server reserves about 44 MiB of address space per slot at startup and charges the memory budget only when a summary is built. A summary the budget cannot cover is skipped and that query scans instead. 0 compiles the feature out. |
| `-Dcompact-integral-scans` | true | Committed integer projection for narrow scans (any column count) |

### SB0X (Galaxy app) profile

The SB0X image is the full server with a smaller profile, sized for a Galaxy
app's heap (`tools/build_sb0.py`, `SB0_PROFILE` and `SB0_CAPACITY_ARGS`):
`-Dtables=256`, `-Drow-locks=4096`, 1,600 columns per table, and
`--rows 1024 --work-rows 256 --result-rows 64 --cursor-rows 256
--table-memory 8MiB --value-heap-bytes 4MiB --value-scratch-bytes 2MiB
--max-value-bytes 256KiB --fact-summaries 0 --max-clients 6 --workers 1`.
Startup regions come to about 56 MiB, leaving room for about five clients at
once. See [Native SB0](docs/GUIDE.md#native-sb0).

## Fixed limits

These are compiled constants with no option:

| Limit | Value | At the limit |
| --- | ---: | --- |
| Identifier bytes | 63 | truncated with a NOTICE |
| Index entry key and INCLUDE bytes | 2,704 (PostgreSQL's btree limit) | 54000 |
| PostgreSQL message (packet) | 65,535 bytes; larger frames are drained (up to 1 GiB) and refused | 54000 |
| Prepared SQL source | 65,536 bytes | 54000 |
| Named prepared statements / portals per session | 256 / 64, sharing an 896 KiB text heap | 54000 |
| Bound parameters of one statement | 65,535 (the protocol maximum), within the 896 KiB heap and one message | 54000 |
| SQL `PREPARE` | 64 per session, 65,536 bytes, 100 declared parameter types | 54000 |
| Placeholder settings per session | 32, each 64 bytes, 8,192 bytes of names and values | 54000 |
| Notices per statement | 16; more are dropped | none |
| Error text (message, DETAIL, HINT, CONTEXT) | 2,048 bytes, cut at a character boundary | none |
| GRANT and REVOKE name lists / DROP name lists | 8 / 64 | 54000 |
| MERGE WHEN clauses | 8 | 54001 |
| SET CONSTRAINTS names in one statement | 8 | 54000 |
| Domain constraints | 16 | 54001 |
| LIST partition bound values | 4; RANGE keys are one column | 54000 |
| JSON_TABLE nesting | 8 | 54001 |
| GROUPING SETS, ROLLUP and CUBE keys | 64 (a plain GROUP BY takes up to `-Dcolumns` keys; PostgreSQL's GROUPING() takes 31) | 54001 |
| COLLATE names / catalog qualifiers in one statement | 16 / 8 | 54001 |
| An IN list that still uses an index | 16 values; longer lists scan | none (slower) |
| Large-object descriptors per transaction | 64 | 54000 |
| Array dimensions | 6 (as PostgreSQL) | 54000 |
| Reactor input buffer per connection | 65,536 bytes | backpressure |
| MySQL request | 65,536 bytes | request refused |
| TDS request (RPC, or a batch in UTF-16) | 262,144 bytes; a bulk load has no total limit | 8623, session continues |
| TDS batch / one statement with its parameters | 131,072 / 65,536 bytes of UTF-8 | 8623, session continues |
| TDS parameters per call | 2,100 (as SQL Server) | 8623 |
| TDS prepared statements / server cursors per session | 512 (65,536 bytes of text) / 32 | 701 / 16914, session continues |
| MySQL fast-authentication cache | one entry per catalog object slot (static) | least recently filled entry replaced |
| `--stdin` line | 4,096 bytes | error |

## Memory per connection

Each accepted PostgreSQL client maps a result buffer and a response buffer
sized for a full result: `result_rows x projection columns` cells plus the
catalog value area. It also uses its client slot metadata. The figures below are prior capacity-wave measurements; inspect `--capabilities`
for the final combined profile. At `--result-rows 8192`:

| Part | Bytes per client |
| --- | ---: |
| `result_bytes_per_client` | 87,083,104 (83 MiB) |
| `output_bytes_per_client` | 260,250,128 (248 MiB) |
| client metadata (`client_metadata_bytes / max_clients`) | 1,387,088 |

Client metadata includes the connection's retained prepared PK plans (eight
of them, each a bound plan plus up to 256 bytes of statement text). They let
a client that cycles through its set of prepared lookups skip parsing and
binding (OPERATIONS.md).

The metadata has room for one protocol session, whichever the client speaks;
PostgreSQL's (about 1.1 MiB) sets the size. By its declarations, a TDS session
takes about 1.04 MB: the request 262,144 bytes, its text 131,072, parameter
text 131,072, one statement with its values 65,536, working memory 131,072,
2,100 parameters 75,600, prepared statements and cursors 75,304, and the
result's column descriptions 141,792. Pages are touched on first use.

The result region also holds `result_value_bytes_per_client`
(`--max-value-bytes`) for the out-of-line values of one result, and the
response buffer twice that; both are included in the two figures above.
The result and response pages are mapped when a client is accepted and
released when it disconnects. Lower `--result-rows` to admit more clients in
less memory. Raising `--result-rows`, `-Dprojection-columns`,
`-Dtext-bytes` or `-Dcatalog-objects` multiplies this cost. Each read worker
adds `read_context_payload_bytes_per_worker`: its statement workspace, one
query workspace and its value scratch, 50,691,568 bytes for the hosted
profile at the default `--work-rows` (40,200,752 before `-Dsubqueries`,
`-Dctes` and `-Dexpr-nodes` were raised; Build options has the cost of each).

Each reactor runs SQL on its own stack, sized by the build: 8 MiB (32 MiB in
Debug), or more when a stored row's bytes exceed those of 96 cells of 128
text bytes (4 MiB per 48 such cells, rounded up). `-Dprojection-columns` does
not change it: the deepest statement at 1664 output columns uses 1.7 MiB. It is a reservation that the OS commits as pages are touched, and
`--memory-budget` counts it in full. When it is larger than the executable's
16 MiB main stack, the CLI and startup also run on a thread of that size.

Results larger than `--result-rows` stream in result batches from one MVCC
statement snapshot, through Simple Query responses, text/binary extended
portals and COPY TO (simple and extended, text and binary). This covers every
single-table SELECT without row locks: any WHERE, any target expressions,
LIMIT, and ORDER BY. An ordered statement whose rows exceed `--work-rows`
collects its matching row slots (4 bytes each) in pages charged to
`--memory-budget`, sorts them, and streams the rows; the pages return when the
scan ends, and a refused charge leaves the statement on its bounded path.
Each batch re-binds the statement at the scan's snapshot, so views, row
security, privileges and parameters apply exactly as on the first batch.
Completion, Close, rollback, cancellation, timeout and disconnect release the
scan; stalled peers also release SQL resources before output drains. One scan
per connection. OFFSET, joins, aggregates, DISTINCT, window functions,
set-returning functions, locking reads and SQL cursors (DECLARE copies its rows
into the shared cursor pool, `--cursor-rows`) keep their materialized paths and
the `--work-rows` / `--result-rows` limits (54000 beyond, never truncated).

Data-modifying statements write any number of rows the tables, versions and
`--tx-writes` admit; `--work-rows` bounds only what one source row needs.
`UPDATE` and `DELETE` without `FROM` / `USING` visit the target's rows one at
a time, and `COPY FROM` inserts each row as it arrives. `INSERT ... SELECT`,
`CREATE TABLE AS` and `REFRESH MATERIALIZED VIEW` whose
source rows do not fit the workspace read the source again in windows of its
first FROM item (a table, a `generate_series` series, or a subquery, view or
row-security policy over one), inside the one statement, its snapshot and its
transaction: each window's rows are written before the next is read. Later
FROM items join as usual (inner, cross and LEFT joins), and WHERE, any target
expressions, `ON CONFLICT`, defaults, sequences, generated columns,
constraints, triggers and row security apply row by row exactly as for a
source that fits. The statement's own rows carry its command id and never
reach a later window, so `INSERT INTO t SELECT ... FROM t` reads only the
rows that existed when it started; a failure anywhere rolls back every
window. A source with `ORDER BY` over one table collects its matching row
slots (4 bytes each) in the `--memory-budget` pages that ordered results use,
sorts them, and writes in that order (serial values follow it); its sort keys
are evaluated again for each comparison, so a sorted source with a volatile
function or a subquery keeps the bounded path. `LIMIT` / `OFFSET`, `DISTINCT`,
aggregates and `GROUP BY`, window functions, set operations, right and full
joins, a first item that is a CTE or a `VALUES` list, data-modifying `WITH`,
partitioned or inherited sources, `RETURNING` (its rows are computed in the
workspace and returned in one result: at most `--result-rows`), and the
`FROM` / `USING` sources of `UPDATE`, `DELETE` and `MERGE` still hold their
rows whole and keep the `--work-rows` limit (54000 beyond).

## Fundamental limits of the fixed-memory design

These cannot reach native values by raising an option:

- **Value width** (`-Dtext-bytes`): every cell has room for the widest
  inline value, so memory is `versions x columns x text-bytes`. Longer
  values go out of line into the value heap, up to `--max-value-bytes`
  (PostgreSQL: 1 GB). One value must fit the heap, the statement scratch,
  a client's result region and a change record.
- **Table slots** (`-Dtables`): with table banks (the default) up to 65,536
  (default 4,096); a table takes table and schema memory only while it
  exists. With `-Dtable-banks=false` every slot reserves its rows, versions
  and indexes, at most 255, because change records store a one-byte slot.
- **Routines, triggers, rules, casts, schemas and sequences** are at most
  255 each, because write-set entries store a one-byte slot.
- **Result materialization**: see above.
- **Columns** (`-Dcolumns`): 1,600 per table with table banks, as in
  PostgreSQL; a table's definition takes schema memory for the columns it
  has. Per-statement storage is still sized for the widest row: query
  workspace rows, cursor rows and change-record scratch hold `-Dcolumns`
  cells, so a wide build reserves more address space for them (resident
  only as used). With `-Dtable-banks=false` at most 255, and the catalog
  keeps a row for every table slot x column in the compiled image.

## Table and schema memory (table banks)

Builds with table banks (`-Dtable-banks`, the default) hold 4,096 tables of
up to 1,600 columns. No table slot reserves anything at startup. Every
database (each database of a `--database-cluster` too) binds two regions:

- **Table memory** (`--table-memory`): row slots, version slots, indexes
  and scan arrays. `CREATE TABLE` takes a first block for `--initial-rows`
  rows (16; 5,632 bytes for a small table). A table that fills its block
  moves to one twice as large, up to `--rows`; `DROP TABLE` returns its
  blocks once no snapshot reads it. When the region cannot hold a block the
  statement fails with 53200 and nothing changes; a table past `--rows`
  fails with 54000. The default holds 8 tables at `--rows` plus every table
  slot at its first block (52,892,608 bytes at the default `--rows 4096`).
- **Schema memory** (`--schema-memory`): table definitions, column lists,
  view text and column summaries, sized for every table slot with 16
  columns on average (205,783,040 bytes). A full region fails `CREATE
  TABLE`, `ALTER TABLE ... ADD COLUMN` or `CREATE VIEW` with 53200. A
  smaller `--schema-memory` keeps the 4,096 tables and lowers the column
  total; a region too small for the table slots and one table of
  `-Dcolumns` columns is a startup error.

Index runs of 4 MiB and more (one index of a table of about 120,000 rows)
are not part of the default `--table-memory`: when such an index is created
its run takes pages of its own, charged to the memory budget and returned
when the index or table goes, and so does the second copy of a large table
that `CREATE INDEX` makes while it runs. If the budget cannot hold them the
statement fails with 53200 and nothing changes. An explicit
`--table-memory` is one arena for everything, large indexes included.

Both regions are reserved address space: pages become resident as tables
use them, and `--capabilities` reports `table_memory_bytes`,
`schema_memory_bytes`, `new_table_bank_bytes` and `full_table_bank_bytes`.
`--storage-stats` prints, each time the server goes idle, one JSON line of
what is in use (`table_used_bytes`, `schema_used_bytes`, blocks, free
pieces, tables moved and refusals). Typed rows stay outside both regions,
charged to the memory ledger at `CREATE TABLE` as before
(`typed_row_bytes`). A table's GROUP BY synopses (`-Dsummary-groups`,
`-Drollup-columns`) take one block of table memory when its first group
appears, sized for 8 groups per key column, and move to a block of twice
the groups as they fill, up to `-Dsummary-groups`. A key past that, or a
block table memory cannot supply without dipping into its last eighth,
drops the synopsis: the queries it served run as ordinary (exact) scans,
and the write succeeds.

Measured on x86_64 Linux (ReleaseSafe, defaults, `tools/test_wide_schema.py`):

| | bytes |
| --- | ---: |
| Startup RSS, `--memory` (eight fixed slots of 8 columns: about 18 MiB) | about 38 MiB |
| 2,100 three-column tables with two rows each, 300 secondary indexes: table memory in use, GROUP BY synopses included (about 6.7 KB a table) | 26,480,032 |
| the same: schema memory in use (about 21 KB a table) | 44,892,664 |
| the same: typed rows | 11,323,632 |
| the same: RSS | about 157 MiB |
| one 1,600-column table with 20 rows: table memory (its one synopsis: 32 groups x 1,600 columns) | 1,655,232 |
| the same: schema memory | 1,228,688 |
| the same: typed rows | 1,745,408 |

Before synopses followed their groups (0.5.0 development builds), the
2,100 tables took 450,360,928 bytes of typed rows and synopses (about 214 KB
a table, about 450 MiB RSS) and the 1,600-column table 212,182,272 (16 key
columns x 256 groups x 1,600 columns, reserved at `CREATE TABLE`).

What stays static: the statement workspace and change-record scratch hold
`-Dcolumns` cells a row (the shared cursor pool is a cell budget: each
cursor's rows take its own width, `--cursor-rows`), each client's result and
response buffers, sequences, schemas, routines, triggers, rules and casts
(255 each) and every other build option. With `-Dtable-banks=false` every
table slot reserves its storage at startup as before, with at most 255
tables and 255 columns, and the per-slot options (`--table-rows`,
`--table-integral-words`, `--row-storage dense`) keep their meaning. With
table banks `--table-integral-words` and `--row-storage dense` are refused,
and `--table-rows` / `--table-versions` describe the planned tables: a
table may grow to the largest entry (or `--rows`, if larger) and their sum
is the default `--table-memory`.

Reactors run on stacks of 4 MiB per 6,912 bytes of a full-width row (136
MiB at 1,600 columns), reserved and touched only as statements need them,
and each is charged to the memory budget with its worker. Executor frames
hold full-width rows: at 1,600 columns an 8 MiB stack overflowed on a
PL/pgSQL call and a row trigger, while 136 MiB ran them and ended twelve
levels of recursion over 1,600-column subqueries with 54001 (stack depth
limit exceeded).

## A large table, byte by byte

What one row costs in a table of 32,000,000 rows with versions
`rows + 65,536` and no secondary index. The example is the benchmark's fact
table (8 columns: 2 BIGINT, 5 INT, 1 DATE; `-Dcolumns=9`, typed rows,
`--memory`). These are layout calculations, not measurements.

| part | bytes per row | at 32M rows | when |
| --- | ---: | ---: | --- |
| version (48 bytes; 32 with `-Dcompact-version-stamps`) | 48.1 | 1.54 GB | start |
| row slot | 16 | 0.51 GB | start |
| row index and key index (4-byte slots, powers of two at most half full) | 16.8 | 0.54 GB | start |
| live flag of the scan projection | 1 | 0.03 GB | start |
| statement row references | 16 | 0.51 GB | start |
| packed row (7 words) | 56.1 | 1.80 GB | CREATE TABLE |
| scan projection (8 bytes per compiled column; about 20 of the 72 are ever written, because values are kept at 1, 2 or 4 bytes) | 72 | 2.30 GB | CREATE TABLE |
| block presence filters (a half byte per compiled column) | 4.5 | 0.14 GB | CREATE TABLE |
| non-NULL bits (one per column) | 1.1 | 0.04 GB | CREATE TABLE |
| zone maps | 0.14 | 0.01 GB | CREATE TABLE |
| **total per row** | **about 232** | **7.4 GB** | |

Parts that do not grow with the rows, at the benchmark's settings
(`--max-clients 56 --workers 4 --work-rows 262144 --result-rows 32768`):
statement workspace 1.02 GB, cursor pool 0.68 GB, client metadata 0.09 GB,
value heap and scratch 0.08 GB, write sets 0.03 GB. The whole is about
9.3 GB charged. Less is resident: the unwritten parts of the projection
(1.7 GB), the cursor pool and most of the workspace stay untouched.

Each secondary index adds about 35 bytes per version (1.1 GB at 32M).
`CREATE INDEX` builds a second copy of the table and drops the first, so
while it runs a table of 32,000,000 rows needs another 6.9 GB. On a machine
without that room, create the indexes before loading the rows.

Two parts are gone since 0.5.1, which is why 32,000,000 rows did not start on
a machine with 15.6 GB: room for eight indexes on every planned table (282
bytes per row, 9.0 GB) and the replay overlay of a server that never replays
(1.6 GB, all of it written at startup).
`tools/test_large_table_memory.py` holds the plan to 136 bytes per row.

## Typed row storage

`--row-storage typed` is the default in builds with
`-Dintegral-version-banks=true` (all hosted releases). Every table slot is
typed and accepts any schema. `CREATE TABLE` asks the server for
`versions x packed row words x 8` bytes of its own pages, charged to the
memory ledger; `ALTER TABLE` that rewrites rows takes memory of the new
layout and returns the old; `DROP TABLE` returns it when no snapshot can
still read the table. `--capabilities` reports `"row_storage":"typed"`.

Packed sizes per column (plus one null bit per column, rounded to words):
SMALLINT 2, INT/OID/DATE/REAL 4, BIGINT/DOUBLE/TIMESTAMP/TIMESTAMPTZ/TIME 8,
BOOLEAN 1, UUID 16, CHAR(n)/VARCHAR(n) 1 + up to
4n bytes when that is at most `-Dtext-bytes`, other text and the remaining
kinds (NUMERIC, INTERVAL, network, geometric) their native size, and
unbounded text, JSON, arrays and ranges 8 + `-Dtext-bytes` bytes. Longer values live in
the value heap as before.

`--capacity auto` keeps room for every table slot at 256 bytes per row
version, because rows are charged only when tables are created. A wider
table that does not fit fails `CREATE TABLE` with 53200; lower
`--table-rows` for it or raise `--memory-budget`.

`--row-storage dense` keeps the earlier layout: every slot reserves rows of
the compiled width at startup.

## Experimental integral version banks

Hosted release binaries include integral banks. For a source build, enable the
profile with `sig build -Dintegral-version-banks=true`. Pass
`--table-integral-words n,n,...` with one value per compiled table slot. Zero
selects a dense split payload. The list defaults to all zeros. Each positive
value reserves that many 8-byte words per row version.

Integral banks hold SMALLINT (2 bytes), INT and OID (4 bytes), DATE (4 bytes)
and BIGINT (8 bytes). Bounded VARCHAR and CHAR can also fit when their inline
slot uses at most 255 data bytes. Add one bit per column for null state, round
the bitmap up to whole bytes, then round the combined payload up to whole
words. CREATE chooses the first compatible free bank in slot order. Row,
version, index, and query workspace budgets apply separately. The compact
scan sidecar is independent of this setting.

Use `--mixed-version-banks` with `--table-integral-words` to admit BOOLEAN,
REAL, DOUBLE PRECISION, TIMESTAMP, TIMESTAMPTZ, TIME, TEXT, VARCHAR, CHAR,
BYTEA, JSONB, and XML in the typed slots. Wide variable-length slots store
one native word for the length and reserve `-Dtext-bytes` bytes for inline
data, with room for a native pointer. Long values use the existing bounded
value heap and follow its limits. On a 64-bit release build with
`-Dtext-bytes=200`, a table with three INT columns and one TEXT column
requires 28 words per version. The schema's null bitmap, 12 integer bytes,
and 208 text bytes total 221 bytes before rounding to 224.

The same executable supports dense and typed banks. A zero word count still
selects dense storage for schemas that need it. The mixed flag changes which
schemas can use a typed slot, so retain it along with the per-slot budgets
when reopening an existing deployment. WAL stores logical values and the
usual version changes.

Inspect `integral_version_banks`, `table_integral_words`, and `backing_bytes`
with `--capabilities` before launching. Preserve the complete slot profile and
creation order when reopening or backing up an experimental WAL. Physical bank
placements are inferred from the logical WAL and the configured profile.

A nonzero bank enables experimental DDL restrictions across the database.
ALTER TABLE and CREATE INDEX through the table rewrite path are disabled.
Overlapping CREATE or DROP transactions, and CREATE while a dropped bank is
still pinned by a snapshot, fail with SQLSTATE 40001. These restrictions apply
even to dense tables while integral banks are bound.

## Runtime storage and memory

`--large-object-pages N` enables a separate PostgreSQL sparse page arena
with capacity for N committed 2 KiB pages and twice as many version slots.
`--capabilities` reports the page count, version count and backing bytes.
The mapped region is included in `--memory-budget` admission. Use a
sufficient page budget when reopening a WAL with large-object payloads.
Standalone large-object SQL and libpq calls transfer data within the
ordinary packet and response budgets. Transfer larger objects in chunks
through a descriptor.

Hosted rows must be positive and at most 1,073,741,823; version and reference
counts must fit 2,147,483,647. Arithmetic, OS mappings and available memory
impose lower practical ceilings. No capacity near these ceilings has been
tested. All slots reserve their configured capacity. Per-table lists avoid
giving every table the largest reservation, but this is not automatic
elasticity. Lists must contain exactly one entry per compiled table slot.
Slot assignment follows CREATE TABLE order and must stay identical for WAL
recovery. In asymmetric mode `rows_per_table` / `versions_per_table` report
maxima; inspect `table_rows` / `table_versions` for the actual layout.

Fixed process storage, stack, code, OS socket buffers and page alignment come
**in addition** to the reported bytes. The fixed storage is the executable's
zero-initialized data, which the process holds before any admission and
`--machine-capacity` does not count: 49,984,773 bytes for the hosted profile
(x86_64 Linux). It includes the database's own statement workspace (the
256 / 64 / 32,768 defaults of `-Dsubqueries`, `-Dctes` and `-Dexpr-nodes`
are 10,566,368 bytes more than 32 / 16 / 16,384; Build options) and becomes
resident only as it is touched. The four-column compact integer
projection adds about 41 backing bytes per row. Integral columns are stored there at their narrowest
width (1, 2, 4 or 8 bytes, as offsets from the column minimum) and larger TEXT
columns as dictionary codes, all inside the same 8 bytes per row and column, so
the narrow scan form adds no bytes (ZPM docs/SQL_NARROW_SCAN.md). Recovery and backup replay
need enough capacity for historical peaks, not only the final row count. The
WAL grows until a checkpoint generation replaces it. In checkpoint mode the
stem holds `--checkpoint-keep` generations (default 2) of one image plus one
WAL each; a superseded generation is removed after the next durable selection
(OPERATIONS.md). An online backup (`--checkpoint-stem ... --backup-to`) needs
disk for one image and one WAL and memory for only the `--transaction-bytes`
buffer, not a second copy of the database.

For the production scaling plan, see [ROADMAP.md](ROADMAP.md).
