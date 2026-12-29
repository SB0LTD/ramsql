# Changelog

Release changes are separated from aspirations. See each tag's exact qualification
and benchmark bundle; development measurements do not automatically apply to a
later binary.

Latest measured results: [ramsql.com/benchmarks](https://ramsql.com/benchmarks).
Downloads and checksums: [Releases](https://github.com/SB0LTD/ramsql/releases).

## 0.5.2 (2026-12-29)

Built with Sig 0.7.1.

**Fixed from 0.5.1**

- `RETURNING` of an `UPDATE ... FROM` or `DELETE ... USING` inside `WITH` gave
  NULL for the columns of the joined tables. The rows themselves were changed
  correctly, and the same statement outside `WITH` answered correctly.
- A database that held only plain tables, one of them with a storage setting
  such as `fillfactor`, did not open again after `CHECKPOINT`. Its data is
  intact: this version opens it.
- One element or a slice of an aggregate's array, such as
  `(array_agg(x ORDER BY y))[1]`, was refused as a nested aggregate call. An
  element of an array column named like an aggregate or window function, such as
  `rank[1]`, was refused too.
- SQL Server clients that use FreeTDS (pymssql, PHP, Ruby) were disconnected when
  a statement did not fit in one packet, about 2,000 characters.

**Reads and writes together**

- A write that has to wait for a long read no longer holds back other reads.
  Publishing a commit and changing the schema need every running read to end
  first. New reads used to queue behind such a write for as long as the longest
  read lasted; now they wait about 100 ms at most beside one long read. Where
  long reads always overlap, a write still gets its turn after two such waits.
- A write no longer waits for a long read of other tables. It still waits for
  one that reads the table it writes. A commit that can be published passes one
  that has to wait.
- A write that waits for a row lock continues as soon as the lock is released. The
  waiting connection could be woken a moment too early and then sleep until its
  next timer: 1 ms on Linux and macOS, up to about 16 ms on Windows.
- A statement that runs for more than 60 ms no longer delays the other
  connections of its reactor: they move to a free reactor. This needs
  `--workers 2` or more.
- `UPDATE ... FROM`, `DELETE ... USING` and correlated subqueries in `UPDATE`
  and `DELETE` look matching rows up by hash instead of comparing every pair.
  `UPDATE ... FROM` and `DELETE ... USING` joined by the target's `ctid` or
  `xmin` may have `RETURNING`.

**MySQL (experimental)**

- MySQL's own SQL: its DDL, `ON DUPLICATE KEY UPDATE`, multi-table `UPDATE` and
  `DELETE`, `SHOW`, functions, variables, warnings and error numbers.
- Binary prepared statements, long data, cursors and the remaining connection
  commands. Results describe `TINYINT(1)`, unsigned types, `ENUM`, `SET` and
  `YEAR` as MySQL does.
- Tested with unmodified drivers: PyMySQL, mysqlclient, MySQL Connector/Python and
  Connector/J, mysql2, go-sql-driver, MySqlConnector, SQLAlchemy and Django.
- A foreign key to a table that does not exist yet is stored with its table and
  becomes real when a MySQL connection creates the other one. Until then its
  rows are not checked.
- Limits: [docs/MYSQL_DIALECT.md](docs/MYSQL_DIALECT.md).

**SQL Server (experimental)**

- T-SQL: batches, variables, `TRY ... CATCH`, stored procedures, `MERGE`,
  `OUTPUT` and temporary tables. A TDS connection now reads T-SQL only;
  PostgreSQL's own syntax is refused there.
- Parameterised and prepared calls, server cursors, transactions, savepoints,
  cancellation and bulk inserts over TDS.
- Tested with unmodified drivers: pymssql (FreeTDS), python-tds, Microsoft's ODBC,
  JDBC and .NET drivers, `tedious` and go-mssqldb.
- What differs and what is refused, T-SQL cursors and triggers among it:
  [the dialect document](https://github.com/SB0LTD/zpm/blob/main/docs/tsql.md).

**Storage and memory**

- `COMPRESSION lz4` or `pglz` on a column stores its large values compressed.
  Columns that do not ask for it are never compressed. **Earlier versions
  cannot open a log that holds compressed values.**
- Large tables need less memory, and `--memory` no longer reserves a replay
  area; [CAPACITY.md](CAPACITY.md) has the cost per row.

**PostgreSQL**

- `EXPLAIN (VERBOSE)` and `pg_stat_activity` give a query identifier computed
  from the statement's structure.
- The domains of `information_schema` are real types, and `CREATE TABLE AS` and
  subqueries keep a column's domain.
- `pg_sequence_last_value()`, and a function's `SUPPORT` function in `pg_depend`.

**Server**

- A result with more long values than the server holds at once names
  `--max-value-bytes`, the option that raises the limit. MySQL's "out of memory"
  errors say what was full.
- Cancelling a long read works without `statement_timeout`, and a cancel that
  arrives while a statement waits is kept.
- Login and idle timeouts answer in each protocol's own form.
- The server starts with an unlimited stack limit (`ulimit -s unlimited`).
- Shutting down ends running MySQL and SQL Server statements too.

## 0.5.1 (2026-12-27)

Built with Sig 0.6.15. The PostgreSQL compatibility gate passes: all 179
in-scope files of PostgreSQL 18.7's own regression suite match, with the
differences RamSQL keeps on purpose listed and explained in
[compatibility/regress-scope.json](compatibility/regress-scope.json).

**PostgreSQL compatibility**

- Types: geometry, ranges and multiranges over any type, composite values that
  follow their type's changes, domains, enums as partition keys, XML, jsonpath
  and SQL/JSON (`JSON_TABLE`, `JSON_QUERY`, `JSON()`), long text search values,
  and `to_char` / `to_timestamp` / `to_number` formats.
- Statements: `MERGE`, `INSERT ... ON CONFLICT` and `RETURNING OLD/NEW` through
  updatable views; rules and triggers; grouping sets; recursive `WITH`;
  `COPY` options and encodings; partition attach, detach and pruning.
- Schema: `ALTER TABLE` forms with PostgreSQL's locks (adding a foreign key,
  renaming an index or changing `fillfactor` lets readers of the table go on);
  permanent column numbers; publications, foreign tables, statistics objects,
  operator families, conversions and text search objects.
- Security: row-level security, privileges and default privileges as
  PostgreSQL checks them; very long access lists stored once per distinct entry.
- System catalogs and `information_schema` answer from what the server holds;
  `EXPLAIN` describes the plan RamSQL really runs.
- Client encodings LATIN1, EUC_JP and EUC_KR, besides UTF8.

**Server**

- `CREATE`, `ALTER` and `DROP DATABASE` with owners and shared roles in cluster
  mode, with several workers. A database that does not fit in memory is refused
  with a clear error.
- Commits: a waiting client no longer holds its reactor, a released lock wakes
  its waiter at once, and statements are parsed before the writer lock.
- A client is no longer closed as idle when its request arrived while its
  reactor was running another client's long statement.
- `-Dtemp-relations` defaults to 255 (was 16). It only counts a session's
  temporary relations and reserves nothing.
- The SB0X server image is about 42 MB (28 MB in 0.5.0) and needs a Galaxy that
  loads apps of up to 64 MiB.

**Fixed since 0.5.0**

- After `DROP SCHEMA ... CASCADE` of a schema holding a table with a trigger and
  the trigger's function, the database did not open again. Logs 0.5.0 wrote in
  that state open in 0.5.1.
- `date_bin` with a zero, negative or infinite stride reports 22008.
- A LATERAL aggregate could return rows instead of an error.
- A transaction that adds a foreign key keeps concurrent deletes of the
  referenced rows out.
- `TRUNCATE` frees its rows even while another session holds an older snapshot.

**Not in 0.5.1**

- RamSQL does not compress stored values, as every read would have to unpack
  them; `COMPRESSION` settings are accepted and recorded.
- Subscriptions accept only `connect = false`. MySQL and SQL Server/TDS remain
  experimental.
- `pg_operator` and `pg_proc` list part of PostgreSQL's built-in rows (440 of 799
  operators). An operator can work without being listed; the record image
  operators (`*=`, `*<` and so on) are not implemented.
- Performance is qualified on the read workloads named in
  `compatibility/release-gates.json`; write throughput is measured, not gated.

## 0.5.0 (2026-12-10)

RamSQL 0.5.0 (PostgreSQL 18.7 protocol) is the first versioned release that is
not a prerelease. These release gates pass in
[compatibility/release-gates.json](compatibility/release-gates.json):
implemented-subset durability, authentication, transport security, capacity and
concurrency, backup and restore, operations, and storage power failure.
Two gates move to 0.5.1: complete PostgreSQL compatibility (0.5.0 is not yet a
complete PostgreSQL drop-in) and matched performance (no general performance
claim). MySQL and SQL Server/TDS remain experimental.

- The native SB0X target is now the full server as a Galaxy app: PostgreSQL
  over TCP with SCRAM and optional TLS, cancel, concurrent clients, durable
  WAL, CHECKPOINT and online backup, in a smaller memory profile (256 table
  slots, 1,600 columns, 1,024 rows, a 4 MiB value heap, about 5 clients; the
  fact-summary cache is off). `tools/test_sb0_server.py` boots it on Galaxy in
  QEMU. CI cannot boot Galaxy, so the release checks that the image it builds
  matches one that passed that test locally
  (`compatibility/evidence/sb0x-server-runtime.json`). SB0K remains the
  memory-only UART session.

- Checkpoint mode backs up a running server: `ramsql --checkpoint-stem STEM
  --checkpoint-id ID --backup-to NEW_STEM` copies the selected image (digest
  verified) and the complete WAL records into a new stem without the writer
  lock; the copy reopens exactly at the reported sequence. `CHECKPOINT`
  publishes a generation at once. Superseded generations are retired after
  every selection and at startup, keeping `--checkpoint-keep N` (default 2;
  0 keeps every file as before), crash-safe at every removal. Full catalog
  images (RSBASE11) also hold foreign-key cycles (keys added after the tables)
  and composite types over a table's row type. Files written by the published
  0.4.9 binary are tested to open (`tools/test_upgrade.py`). See
  [OPERATIONS.md](OPERATIONS.md#online-backup-and-checkpoint).
- Bounded checkpoint write stalls: a rotation of a large image pins an MVCC
  snapshot under the write gate, writes the image from it on a checkpoint
  worker between writers' turns, copies the WAL records committed meanwhile
  into the new generation, and takes the gate again only for the last
  records, the manifest switch and the WAL handoff. Writers' longest stall no
  longer grows with the database (`tools/test_checkpoint_stall.py`); crashes
  at every new phase recover exactly. `--checkpoint-inline-rows N` (default
  4096) keeps small images inline.
- PostgreSQL-scale schemas: the default build holds 4,096 tables (up to
  65,536 with `-Dtables`) of up to 1,600 columns, PostgreSQL's limit (were 8
  tables of 8 columns from source and 32 of 9 in hosted archives). Table
  banks (`-Dtable-banks`, default on; ZPM `external_schema` and
  `external_banks`) bind two regions per database at startup instead of
  storage for every table slot: `--table-memory` for rows, versions and
  indexes, and `--schema-memory` for definitions. A table takes a first
  block for `--initial-rows` rows (16) at `CREATE TABLE`, moves to larger
  blocks as it grows up to `--rows`, and returns them at `DROP TABLE`.
  `--storage-stats` prints the memory in use whenever the server goes idle,
  and `--capabilities` reports both regions. A full region fails the
  statement with 53200 and the server keeps working. New build options
  `-Dkey-columns` (32) and `-Dview-dependencies` (256). Startup RSS is about
  38 MiB (18 MiB with eight fixed slots); 2,100 small tables take about
  82 MB of table, schema and typed-row memory, GROUP BY synopses included
  (about 157 MiB RSS), and a 1,600-column table of 20 rows about 4.6 MB.
  GROUP BY synopses take table memory as their groups appear (8 per key
  column at first, doubling up to `-Dsummary-groups`; fewer key columns
  past 128 columns) instead of `-Dsummary-groups` groups of every key
  column at `CREATE TABLE` (were 214 KB per small table and 212 MB for the
  1,600-column one); one that cannot grow is dropped and its queries scan,
  exactly. The shared cursor pool is a cell budget: `--cursor-rows N`
  (default 2 x `--result-rows`, 16,384) holds N rows of 48 cells, each
  cursor's rows taking their own width, so narrow cursors and PL/pgSQL FOR
  loops hold tens of thousands of rows again (a 1,600-column cursor: 491).
  `-Dtable-banks=false` keeps the fixed-slot layout and its per-slot
  options. See
  [CAPACITY.md](CAPACITY.md#table-and-schema-memory-table-banks).

- Built with Sig 0.6.12 (hosted SDKs, public runtime and the SB0 native
  compiler source, 0d06e29), up from 0.6.7. 0.6.10 completed the native
  aarch64-sb0 backend (vectors, integers to 4096 bits, threads and TLS,
  128-bit atomics, Debug builds); 0.6.11 and 0.6.12 fix five silent
  wrong-code bugs in it found running the full server on Galaxy, the last of
  which also made SB0X builds differ from run to run. The SB0X image is now
  reproducible.
- `--database-cluster` accepts `--auth-credentials-file` and
  `--auth-catalog-role` (with `--auth-verifier-file`) and PostgreSQL TLS.
  Each login binds a role of the database it names (roles, SQL-set passwords
  and `CONNECT` are per database in RAMSQL's cluster); NOLOGIN, VALID UNTIL,
  CONNECTION LIMIT, grants and row security apply there. Only the bootstrap
  superuser creates or drops databases. See
  [roles in a database cluster](docs/MYSQL_TDS_AUTHENTICATION.md#roles-in-a-database-cluster).
- `--capacity auto` sizes rows per table, query workspace rows, clients and
  read workers from the machine plan (memory, cgroup v2 and Windows job limits,
  CPU affinity). Explicit options always win. See CAPACITY.md.
- Startup admission names its numbers. A plan that does not fit fails before
  mapping anything, with the bytes needed, the bytes available and the options
  to change, instead of a bare `BudgetExceeded`. When only the default OS
  headroom stands in the way, the server keeps the minimum headroom and warns;
  an explicit `--os-headroom` is never lowered. This is the startup failure of
  [dbMeter run 48012762482](https://github.com/benor1470/dbMeter/actions/runs/48012762482),
  where engines run earlier left 4.2 GB available and the 3.24 GB plan was
  refused by 41 MB of default headroom.
- Wider statements, with memory following the statement rather than the
  build's maximum (ZPM feat/runtime-schemas). GROUP BY, ORDER BY and DISTINCT
  keys, aggregates and window definitions have their own build options
  (`-Dlist-keys`, `-Dblock-aggregates`, `-Dwindows`, `-Dwindow-keys`,
  `-Dwindow-key-pool`, `-Dblock-windows`, `-Dblock-window-keys`) instead of the
  select-list width. A SELECT returns up to 1664 columns by default
  (PostgreSQL's target-list limit; `-Dprojection-columns`, was 48). Result
  storage is sized at 48 cells a row and a wider row takes more of it, and
  select lists, plan columns and executor scratch take what the statement
  uses, so the wider default costs 1.2 MB per read worker and nothing per
  client result (58.8 MB at both widths). The reactor stack is a fixed 8 MiB
  instead of 4 MiB per 48 output columns. DDL and DML at 600 columns run in
  under 2.5 MB of stack.
- Typed row storage is the default in hosted builds (`--row-storage typed`).
  Each table's rows are packed by its schema and charged to the memory budget
  at `CREATE TABLE`, and returned at `DROP TABLE`; empty table slots cost no row
  memory at startup (the default plan drops from 736 MB to 226 MB). Every column
  kind fits a typed row, and `ALTER TABLE` and `CREATE INDEX` work on typed
  tables. A table the budget cannot hold fails `CREATE TABLE` with 53200.
  `--row-storage dense` keeps the earlier layout.
- Long values work in more places. Bound parameters longer than a cell's inline
  bytes (psycopg, JDBC) no longer fail `INSERT` with 54000; `jsonb::text` and
  `jsonb::json` of long documents and `COPY ... TO STDOUT` of long values no
  longer fail. `COPY ... FROM STDIN` loads long values, and a row longer than
  the connection's inline COPY buffers borrows memory for itself from the
  memory budget for the length of the COPY (53200 only when the budget cannot
  cover it). String, JSON and XML functions (`concat`, `format`, `encode`,
  `to_json`, `jsonb_build_object`, `jsonb_set`, `json_agg`, `xmlelement` and
  more) build results of any length. An index entry over 2704 bytes now gives PostgreSQL's
  `index row size N exceeds btree version 4 maximum 2704` instead of a
  misleading "out of index entries".
- Fact summaries moved out of the executable into runtime memory. The hosted
  image shrank from 1.6 GB of static data to 135 MB, wide builds (64 columns)
  link again on Windows and Linux, and each summary is charged to the memory
  budget only when it is built; one the budget cannot cover is skipped and
  the query scans. `--fact-summaries N` lowers the compiled count at startup.
- Identity: `version()` reports `RamSQL 0.5.0 (PostgreSQL 18.7 protocol) on ...`
  and `server_version` `18.7 (RamSQL 0.5.0)`, the form distribution builds of
  PostgreSQL use, so libpq, JDBC and pg_dump still read 18.7.
  `server_version_num` stays 180007.
- `ramsql.exe` carries the RamSQL shield icon and a version block
  (Properties > Details).
- Larger compiled defaults: 65,534 expression nodes per statement (about 16,000
  three-column VALUES rows), 65,534 bytes of view/partition expansion text,
  16,384 row locks and 4,096 advisory locks.
- CAPACITY.md's protocol limits now match the code: 256 named statements and 64
  portals per session, 65,535 bound parameters, 64 SQL PREPAREs per session.
- Writers beside readers (capacity_concurrency): a pipelined
  statement's Bind, Describe, Execute and Sync share one exclusive-lane
  acquisition, so a writer waits for in-flight reads once per statement
  instead of once per protocol message; the lane goes back to queued readers
  within the same 1 ms bound as a statement's own checkpoints. A dimension
  update that keeps each row's key and class values (ZPM) no longer
  invalidates the fact-summary dictionaries over that dimension, so readers
  stop rebuilding summaries after every customer update and stop holding
  writers behind long reads. `tools/test_mixed_concurrency.py` adds a
  single-row write phase (autocommit UPDATE/INSERT and short transactions)
  under concurrent readers with a write-rate floor
  (`--min-writes-per-second`, default 15, a stall guard) and exact counters across clean
  and crash restarts. Writers still take the exclusive lane.

### Operations

- RamSQL now stops gracefully and runs under service managers (OPERATIONS.md "Service lifecycle").

  - SIGTERM/SIGINT, Windows Ctrl-C/Ctrl-Break/console close, and Windows service STOP/SHUTDOWN stop new connections, cancel a running statement, end every PostgreSQL session with FATAL 57P01 (open transactions roll back), close the rest after a 5 s grace period, join reactors and the checkpoint worker, close the WAL and exit 0. A second signal exits at once with status 1; recovery is unchanged.
  - `--pid-file PATH` (exclusive create, removed at shutdown), a `ramsql: ready to accept connections` stderr line, and systemd `Type=notify` (READY=1, STOPPING=1).
  - `ramsql --health [--host H] [--port N] [--timeout-ms N] [--user U]`: credential-free PostgreSQL probe like pg_isready (exit 0/1).
  - `ramsql --service [--service-log PATH]` runs under the Windows Service Control Manager (`sc.exe create` documented).
  - Example `packaging/systemd/ramsql.service` and `packaging/launchd/com.sb0.ramsql.plist`, included in Linux and macOS archives.
  - Signals, console events, the service dispatcher, sd_notify and the bounded TCP client live in ZPM (`process_lifecycle`, `tcp_client`).

  CI runs `tools/test_lifecycle.py` (inline, multi-protocol and parallel modes; Windows also installs a temporary service).

- Monitoring (operations gate): structured event lines on stderr
  (`--log-level error|warning|info|debug`, `--log-format text|json`) for
  startup, ready, shutdown_requested, shutdown, authentication, admission
  refusals, checkpoints, WAL errors, memory exhaustion, invariant breaches and
  panics; `--stats-interval SECONDS` writes the `ramsql_stat_server` counters
  periodically. SQL views `ramsql_stat_server` and `ramsql_stat_memory` (ZPM
  `activity.Registry` hooks). A graceful shutdown (SIGTERM, Ctrl-Break, service
  stop) writes `shutdown_requested` and `shutdown reason=<source>`;
  `--capabilities` reports the log settings and the lifecycle features.
  Tested by `tools/test_monitoring.py` and `tools/test_lifecycle.py`.

- Network deployment (operations gate): `--listen-addresses` binds the
  PostgreSQL, MySQL and TDS listeners to a PostgreSQL-style list of literal
  IPv4/IPv6 addresses, `localhost` or `*` (0.0.0.0 and an IPv6-only ::; a lone
  `::` is dual-stack); the default stays 127.0.0.1. Each listener's bound address
  is printed (`RAMSQL postgres [::]:5432`) and `--capabilities` reports
  `listen_addresses`. Non-loopback listeners refuse `--insecure-local`
  (`InsecureListenAddresses`) and warn on stderr without TLS.
  `--authentication-timeout-ms` (default 10000) closes connections that have not
  completed their login. `pg_stat_activity.client_addr` shows IPv6 peers. Windows
  listeners use `SO_EXCLUSIVEADDRUSE` (ZPM `tcp_server.listenOn`), so another
  socket cannot bind a live listener's port. Tested by `tools/test_listen.py`.

- Storage power failure (release gate): `tools/test_power_failure.py` replays
  real power cuts (dm-log-writes) at every flush point and random points of
  concurrent commits, checkpoints and online backups on ext4 and xfs, plus
  dm-flakey drop/EIO, ENOSPC on WAL appends and checkpoint images, and an
  injected fault in every fsync, fdatasync and rename. Fixes it found: a
  failed final directory sync of an online backup no longer deletes the files
  its published manifest names; and fail-closed WAL recovery (ZPM
  durable_log) now opens a database whose last append was cut by the power
  loss and reads as zeros to the end of the file (that append was never
  synced, so never acknowledged), where it refused with CorruptLogHeader.
  Any other WAL damage still refuses to start.


### Capacity

- No hidden capacity limits (B12 wave 7, capacity lane).

  - Transactions are no longer limited to 4,096 changed rows. `--tx-writes` (default: the largest table's versions, up to 1,048,576) and `--bulk-write-sets` (default 2) size the write sets at run time. `--transaction-bytes` (default 512 bytes per write entry, 1 MiB to 64 MiB) sizes the change-record and recovery buffer. UPDATE, DELETE and COPY over a whole table work when `--rows` allows it.
  - `--work-rows` follows the largest table by default (up to 1,048,576 rows), so GROUP BY, DISTINCT, windows, CTEs and OFFSET cover whole tables. The new `--cursor-rows` sizes the shared cursor pool (default: twice `--result-rows`).
  - WAL replay validates records of any size the write sets allow.
  - A long REPEATABLE READ snapshot such as pg_dump's no longer makes hot tables or the catalog-object pool unwritable. Versions that no live snapshot can see are reclaimed.
  - Row locks, advisory locks and cursors keep a quarter of each pool for other sessions (`-Dpool-reserve-divisor`). Every transaction slot can hold a temporary schema.
  - 37 SQL capacities are now build options with production defaults, among them query blocks, CTEs, FROM items, schemas, indexes, constraints, sequences, savepoints, routines and view text. `--capabilities` reports every one.
  - CAPACITY.md lists every limit with its default, how to change it and its error.


### PostgreSQL conformance (B11)

- Pins ZPM 12abe24, which brings in three wave-1 conformance merges: ZPM #109, #110 and #111.

  - New column types: VARCHAR(n), CHAR(n), UUID, BYTEA, TIME, TIMETZ, BIT, VARBIT and MONEY. Each has wire send/receive and is replayed from the WAL.
  - New literal syntax: E'', dollar-quoted and U&'' literals.
  - New functions and operators: PostgreSQL string, numeric, temporal and formatting functions (including to_date and to_number), integer bitwise operators, OVERLAPS, normalize(), and statistical, bitwise and interval aggregates.
  - New DDL and DML: TRUNCATE, transactional ALTER TABLE, schemas, CHECK, UNIQUE, composite and named primary keys, SERIAL and sequence options, UPDATE ... FROM, DELETE ... USING and tuple assignment. Each of these writes durable change-log records.

  The core PostgreSQL conformance driver moves from 12 to 39 of 118 programs passing.

- Pins ZPM 20e7528, which brings in three wave-2 conformance merges (ZPM #113, #114 and #115) and two build fixes: #116 for one-column builds, and #117 for the native SB0 compiler.

  - New types: arrays over every scalar type, the six built-in range types, inet, cidr and macaddr, point and box, xml, pg_lsn and xid8. `pg_type` now lists 78 built-in types.
  - New schema objects: foreign keys with referential actions, deferrable constraints and SET CONSTRAINTS, EXCLUDE constraints, ON CONFLICT on any unique key, ordinary and materialized views, CREATE TABLE AS, LIKE and TEMP tables, virtual generated columns, table inheritance and declarative partitioning. MERGE is also new.
  - New query forms: NATURAL joins and parenthesized join trees, standalone VALUES and TABLE, expressions in LIMIT and OFFSET, FETCH ... WITH TIES, GROUPING SETS and CUBE, LATERAL, generate_series and other functions in FROM, recursive SEARCH and CYCLE, data-modifying WITH, and TABLESAMPLE.

  The core PostgreSQL conformance driver moves from 39 to 71 of 118 programs passing.

  Known limit: the server uses external storage, and ZPM does not yet keep secondary index entries there. CREATE INDEX therefore fails with 54000 (IndexCapacity) in this release, where it failed with 42601 before.

- Pins ZPM 36c95ba, which brings in all of B11 wave 3, plus three ZPM fixes: #127 for Debug-only contract failures, #123 for Debug worker stacks, and #132 for the native SB0 build.

  - CREATE INDEX now works in the server. ZPM #118 binds secondary index storage in the external storage region, and the server sets `external_indexes = 4`. That costs 4 × pow2(2 × versions) bytes per table per index: 64 KiB at the default 8,192 versions. Indexes serve equality probes, and unique indexes enforce 23505.
  - Transactions and sessions (ZPM #120):
    - REPEATABLE READ, and SERIALIZABLE as relation-level SSI (sound, but it raises more 40001 errors than PostgreSQL's tuple-level SSI);
    - SET TRANSACTION, READ ONLY and DEFERRABLE;
    - LOCK TABLE in all eight modes, row lock strengths, and try-advisory locks;
    - cursors, SQL PREPARE and EXECUTE, and transactional SET, SHOW and RESET;
    - LISTEN, NOTIFY and UNLISTEN.
  - Idle LISTEN clients now receive NOTIFY without sending a query, as with PostgreSQL. The server records ZPM's notification sequence (#121) after each statement. An idle PostgreSQL client takes the store lock to drain its queue only when that sequence has moved.
  - Routines (ZPM #124): SQL and PL/pgSQL functions, procedures, CALL and DO; BEFORE and AFTER row and statement triggers; and DO INSTEAD/ALSO NOTHING rules.
  - JSON and aggregates (ZPM #125):
    - JSON aggregates, jsonb modification functions, SQL/JSON path and JSON_TABLE;
    - ORDER BY inside aggregates, `array_agg` and `string_agg`;
    - ordered-set and hypothetical-set aggregates.
  - Roles and security (ZPM #128):
    - roles, GRANT and REVOKE with privilege checks (42501), SET ROLE;
    - row-level security policies, COMMENT ON and `pg_roles`;
    - catalog-only extension, foreign-data-wrapper, server and publication objects.

    `current_user` and `session_user` report the engine's bootstrap superuser, `ramsql`, whatever user name the client logs in with.
  - Text (ZPM #131): POSIX regular expressions and SIMILAR TO, COLLATE, full-text search with the `simple` configuration, `pg_typeof` and `pg_get_serial_sequence`.
  - INSERT without a column list accepts fewer values than columns and fills the rest with defaults. `ON CONFLICT ON CONSTRAINT` no longer accepts the name of a plain unique index (42704). Both are from ZPM #119.
  - The server raises ZPM's database-wide session and catalog pools, which default to test sizes:
    - 64 cursors sharing 1,024 rows; 32 prepared statements per session;
    - 64 listening sessions, a 1,024-entry notification queue and 256 advisory locks;
    - 128 routines, 128 triggers, 32 rules and 512 catalog objects.

    These add about 2.5 MB to the database's fixed metadata.

  The core PostgreSQL conformance driver moves from 71 to 100 of 118 programs.


### SQL

- Adds PostgreSQL-style plain JSON extraction and JSONB concatenation in shared
  ZPM core, including unknown-operand typing, lexical JSON preservation and scalar
  path behavior. Canonicalization uses a single bounded key pool and heapsort;
  input and new operators participate in statement work control. Adds core and live
  PG16/18 parameter/binary/durable-restart regression coverage. Existing cell/path
  limits and remaining JSON/SQL inventory gaps are documented.

- Adds LAG/LEAD with typed offsets/defaults, lazy target/default evaluation,
  partition navigation and bounded root-query demand. Corrects nullable partition
  ordering and adds native PG16/PG18/binary/parameters/sequence/durable regressions.
  Nested and uncertain demand for throwing/volatile arguments remain explicitly
  unsupported; the complete SQL and window inventories remain open.

- Adds percent_rank/cume_dist/ntile, native leading-NULL bucket initialization,
  22014 errors and binary/parameter/durable distribution tests. Ranking frame
  constant errors now fold before execution. Existing demand/shape limitations,
  cell/workspace bounds and the wider SQL inventory remain explicitly open.

- Adds scoped first_value/last_value/nth_value support with lazy typed frame
  selection and 22016 position errors. Adds PostgreSQL differential, binary,
  parameter, side-effect and durable replay coverage. Explicit native boundary
  differences and existing demand/capacity limits remain documented SQL gaps.

- Named WINDOW definitions and scoped inheritance are available in the shared
  allocator-free SQL layer. Corrects volatile ordered aggregate evaluation and
  shared named sort keys, with explicit rejection of unsafe demand combinations.
  Adds native PostgreSQL differential, binary/parameter and durable replay checks.
  This does not establish complete window or SQL compatibility.

- Avoid evaluating unused aggregate arguments and FILTERs when their outputs are
  not required. Keep group cardinality and dependencies from HAVING, ordering,
  deduplication and named WINDOW clauses. Unsupported partial specialized layouts
  use bounded streaming. LIMIT0 skips runtime input work after binding diagnostics.

  Add 53 native-reference aggregate programs and binary parameter checks to the
  PostgreSQL differential gate, plus the shared allocator-free core contract.
  Existing optimizer, SQL-feature and configured-capacity gaps remain documented;
  this change makes no general PostgreSQL parity or benchmark superiority claim.

- Adds conditional CREATE/DROP for supported tables and sequences, preserving
  existing data/metadata and skipping empty durability callbacks/records. Pending
  sequence watermarks still persist. Corrects sequence-DROP wait/retry snapshots
  and retains ordinary IF identifiers and skipped semantic-invalid definitions.
  Adds native-reference, concurrency, WAL replay and durable server tests.
  Quoted schema names now replay without losing case/punctuation; identifier NULs
  are rejected before publication. Recovery failures retain their original error
  even if cleanup cannot reconnect. Existing WAL framing/version stays unchanged.

- Preserve PostgreSQL result type modifiers in prepared descriptions and report
  the VARCHAR type for information_schema.columns.data_type.
- Keep a doomed Serializable writer from aborting its surviving peer. The
  write-skew final rows match PostgreSQL, including after durable restart.
  The stage at which the rejected writer receives SQLSTATE 40001 still differs.


### Fixes

- Debug builds run with `--workers` no longer crash on the first query.

  - Each reactor thread had a fixed 4 MiB stack, but one Debug `dispatch` frame was 4.6 MB. Debug code keeps a stack copy of the 1.15 MB protocol session union every time it is compared or switched on by value.
  - ZPM #123 gives Debug workers the 16 MiB main-thread stack; optimized builds keep 4 MiB.
  - The server's per-worker memory grant now follows the worker stack size.
  - Protocol tests read a small `protocol` field instead of comparing the union, which removes five of those copies.

  CI now builds Debug and runs `tools/test_workers.py --smoke` with four reactors on Linux and Windows.

## 0.4.9

**Highlights.** In dbMeter's cache-proof qualification, every execution uses fresh
parameters and an independently verified answer. RamSQL ran the 8-client BI mix at
1,293 queries/s: 4.18x IRDB 1.10.821 and 70x PostgreSQL 18.3. Across all read
suites it ran 2.44x to 4.48x the faster reference (1 and 8 clients, 48 clients,
skewed data, 4M rows).
[Qualification evidence](https://github.com/benor1470/dbMeter/actions/runs/47993573496) ·
[results](https://ramsql.com/benchmarks) ·
[prerelease](https://github.com/SB0LTD/ramsql/releases/tag/ci-v0.4.9-run.48004964555.1)

- Star groups: a fact table joined to several filtered dimensions, including
  snowflake chains, groups in one compact parallel fact scan. Each dimension
  is reduced to a key-to-class map first; text conjuncts are evaluated once
  per dictionary code. Aggregates may be `CASE WHEN <fact predicate> THEN x
  [ELSE 0] END` and `COUNT(DISTINCT <fact column>)`.
- `IN (SELECT pk FROM dim WHERE ...)` projects its membership on the compact
  path when the subquery's WHERE mixes integer ranges and text conjuncts.
- `HAVING <aggregate> <op> <integer>` over a filtered fold is tested on the
  raw aggregate state before a group is finished and projected.
- A star group block left with few rows after the dimension maps evaluates its
  arithmetic aggregates (`SUM(a - b)`) row by row instead of over the whole block.
- A star group pushes a dimension's key range down to the fact scan only when the
  range covers at most half of that dimension's keys.
- Filtered single-table folds keyed by a fact column size their buckets to
  the WHERE's range on that key instead of the column's whole range.
- `tools/cacheproof_probe.sig` (`sig build ramsql-cacheproof-probe`) loads the
  dbMeter BI data in-process and reports each statement's execution path.

## 0.4.8

[Prerelease](https://github.com/SB0LTD/ramsql/releases/tag/ci-v0.4.8-run.47901418194.1)

- Writers keep exact fact summaries current: a commit to a summarised fact
  table updates the summary cells it touches instead of discarding them.
- A summary lattice answers coarser groupings by rolling up a finer exact
  summary, and writers keep those summaries exact too.
- Compact scans keep zone maps of the committed scan projection and evaluate
  exact linear one-column predicates on the compact path. Filtered
  single-table folds, including MIN and MAX, run on parallel scan lanes, and
  dimension kernels run under compact fact filters.
- Filtered folds evaluate column expressions such as `SUM(a - b) WHERE q * d > $1`
  on the compact path instead of row by row.
- A positive `EXISTS` correlated on one integer key runs as the same
  compact membership filter as the equivalent `IN`.
- `ORDER BY ... LIMIT` uses a grouped top-N heap with late materialisation;
  projected integer top-K covers several NOT NULL keys and spills past 256
  rows, and joined top-N rejects fact blocks against the heap root.
- Joins over large committed projections use radix-partitioned hash joins.
- `tools/dbmeter_load.sig` (`sig build ramsql-dbmeter-load`) drives the
  dbMeter BI queries over the PostgreSQL wire with zpm's allocator-free
  frontend, one thread per client, and checks every result.
- In dbMeter CI with no application read cache, the full 19-query BI mix ran
  at 2,478 queries/s or more in every case against at most 87.4 for IRDB
  (28.3x; 0.4.7 was 15.5x). The sales mix ran at 6,142 queries/s with eight
  clients on one million rows (14.1x the faster reference) and 692 on five
  million (8.1x); size-scaling top-N ran 72x to 124x the faster reference.
  [Qualification evidence](https://github.com/benor1470/dbMeter/actions/runs/47901464317)
- Not yet a win: a cache-proof mix with a fresh, verified answer for every
  execution (14 BI templates) ran slower than PostgreSQL on eight templates
  that join the fact table to filtered dimensions.

## 0.4.7

- Debug builds default to 8 fact summaries (`-Dfact-summaries`), and their
  storage stays in `.bss` in every build mode. The Debug image is 1.7 GB
  again and stays inside the 2 GiB the default code model addresses.
- Answer star-schema aggregates from exact fact summaries instead of scanning
  the fact table. The first reader that needs a summary builds it from the
  committed scan columns; later readers fold it until a commit changes the
  table. A summary holds exact row counts, sums, extremes and value presence
  keyed by properties of the data, never query text, parameters or results,
  so one summary serves queries with different filters and parameters.
- Summaries cover grouped joins over two dimensions, sums per key with and
  without a range, a dimension grouped with a fact column, `COUNT(DISTINCT)`
  per dimension group, membership (`IN`) filters on up to two keys and totals
  per key consumed by an outer aggregate. Every other query, and every query
  while a summary is being built or replaced, runs as before.
- Each query checks its own grouping against the summary's keys before using
  it, and every use is tied to the commit sequence of the tables involved.
- `-Dfact-summaries` (default 32, 0 disables) sets how many summaries and key
  dictionaries the server keeps. They live in static storage, 44 MiB of
  address space each, resident only once built.
- In dbMeter CI with no application read cache, the full 19-query BI mix ran
  at 910 queries/s or more in every case against at most 58.5 for IRDB
  (15.5x; 0.4.6 was 4.8x). The full sales mix ran at 671 queries/s with one
  client and 841 with eight, against 74 and 96 for IRDB. Every original
  size-scaling and sales case kept at least 2x the faster reference, and every
  result was verified.
  [Qualification evidence](https://github.com/benor1470/dbMeter/actions/runs/47810765713)

## 0.4.6

- Reuse eligible PostgreSQL analytical results when the statement snapshot
  proves that changed integer exclusions cannot filter any rows.
- Serve proven hits before parsing and binding. The opt-in read cache checks the
  SQL template, session settings and committed snapshot before returning results.
- In focused dbMeter CI with eight clients and two million sales rows, the
  candidate averaged 123,947 queries/s versus 74,107 with IRDB's result cache
  enabled. Aggregate p99 was 0.161 ms versus 0.559 ms. The run verified every
  result for both queries.
  [Focused CI evidence](https://github.com/benor1470/dbMeter/actions/runs/47771435058)

## 0.4.5

- Fold grouped joins across independent dimensions directly from compact fact
  columns. Vector filters skip irrelevant keys before decoding measures.
- Evaluate eligible conditional sums on dimension keys and track exact
  distinct membership by output group across all matching dimension keys.
- Apply selective predicates to fact blocks before resolving dimension joins.
- Use compact aggregate states for eligible integer range predicates and for
  predicates already satisfied by every committed fact row.
- Compute exact distinct counts after ranking when those counts cannot affect
  which groups make the result.

## 0.4.4

- Group multiple dimension columns together while scanning the compact fact
  projection. Eligible grouped `COUNT(DISTINCT)` queries keep exact membership
  for each dimension tuple, and eligible joins fold their numeric fact keys
  without building intermediate joined rows.
- Resolve eligible categorical `CASE` grouping keys once per distinct value
  in the committed fact column's bounded domain.
- Reuse aggregate fast paths when committed column bounds prove an integer
  filter true for every visible fact row. The proof uses the statement snapshot
  and applies only to comparisons that preserve SQL NULL semantics.

## 0.4.3

- Add automatic admission for eligible prepared PostgreSQL primary-key
  reads on experimental Linux x86-64 loopback. The pure Sig reader encodes
  binary integers, variable-length text, and NULL directly from committed rows.
- Include the scoped PostgreSQL launcher in the x86-64 Linux archive. The
  server uses its regular PostgreSQL path for requests outside the fast path.
- Pass all 16 original dbMeter performance cases and the complete fetch-all
  checks on the development candidate. The eight-client lookup leads in the
  full run were 7.78× at 100,000 rows and 4.68× at 1,000,000 rows.
  [Candidate CI evidence](https://github.com/benor1470/dbMeter/actions/runs/47389585016)

## 0.4.2

- Use the fused read path for cached autocommit primary-key lookups when one
  PostgreSQL worker owns both admission and execution. Ordinary statements
  use the existing serialized execution path and listener cancellation.

## 0.4.1

- Use existing committed group totals for eligible filtered `COUNT`, integer
  `SUM` and integer `AVG`. Older snapshots and transactions with pending
  writes use ordinary execution.
- Combine fact-key totals before two- and three-table joins to unique keys
  when the query groups by supported dimension columns. The dimension rows
  are resolved at the statement snapshot.
- Increase the hosted summary budget to 256 groups per supported column.
  Queries fall back to ordinary execution when the summary budget fills.
- Add opt-in `--mixed-version-banks` for schemas with a mix of numeric,
  text, and binary columns. Typed row storage uses a null bitmap and the
  existing value region for long payloads. Configure each table's word
  budget as described in [capacity planning](CAPACITY.md).
- Two matched local eight-client trials of the original dbMeter
  sales-by-region query improved throughput by 46× and 93×. Both builds used
  the 256-group budget and passed the original correctness checks.
  [Measurements](https://github.com/SB0LTD/zpm/pull/402)

## 0.4.0-supremacy.1 — Supremacy

- Add the Linux receive-CPU reactor policy for eligible plaintext PostgreSQL
  sessions. Prepared statements and backend identity survive an ownership
  change. The optional ZPM loopback probe provides scoped same-host TCP
  redirection.
- Qualify both original eight-client primary-key lookup cases on the published
  beta.3 predecessor with scoped duplex redirection and the read cache off.
  RAMSQL reached 2.64× and 2.93× the fastest reference at 100,000 and
  1,000,000 rows. [dbMeter evidence](https://github.com/benor1470/dbMeter/actions/runs/46919210144).
- Use the pinned Sig 0.6.7 SDK. Routine changes run focused native checks and
  sample one additional suite. Full hosted and SB0 release qualification
  remains required to publish the versioned prerelease.

### Earlier development entries

These entries retain the context and evidence available when each change landed.

- Reuse checked PostgreSQL statement-slot hints and write fixed-width response
  fields directly into their reserved buffer space in ZPM. Detached reads use
  the common idle timer update. Measure the impact with the original dbMeter
  cases after qualification.
- Move parallel reader ownership to isolated per-reactor indicators in pure
  Sig ZPM, retaining writer exclusion, cooperative handoff and WAL ordering.
  Scan helper admission observes private execution flags instead of shared
  per-query increments. Preserve the owner through close/error paths. Native
  Windows/Linux Debug/ReleaseSafe contracts pass; throughput awaits CI.
- Pin the published Sig 0.6.7 hosted SDKs, public runtime and native compiler
  source. Preserve its raw manifest and require exact published checksums.
  Complete downstream and original dbMeter qualification remains pending.
- Use Python's high-resolution monotonic `perf_counter` for sleep duration
  assertions, retaining the 1 ms tolerance. Windows Python 3.11's 15.6 ms
  `monotonic` clock falsely reports some correct 20 ms sleeps as 15–16 ms;
  simultaneous measurements of 60 real requests confirm the difference.
- Relative `pg_sleep` and `pg_sleep_for` use ZPM's elapsed-time clock, so wall
  clock corrections cannot shorten a requested delay. Absolute `pg_sleep_until`
  retains its wall-time deadline. Deterministic tests cover clock jumps, early
  wakes, positive sub-microsecond requests, huge delays and cancellation. The
  wire suite repeats relative sleeps with a stricter 1 ms lower-bound tolerance.
- JSON's complete 8,051-assertion canonicalization fixture uses production
  workers on every host, retaining stack guards and removing the old 256 KiB
  fixture and Linux main-thread workaround. Linux Debug/ReleaseSafe pass.
- Pin pure-Sig ZPM `8df98c76` to discover macOS main/worker stack bounds and
  keep recursion guards thread-local. Linux worker depth excludes
  adjacent mappings merged by procfs, preserving the existing safety floor. Deep queries return SQLSTATE 54001 before
  native stack exhaustion; the regression covers recovery, worker isolation and
  tiny caller-provided stacks. Fresh full-matrix qualification is required.
- Larger statements by default: `-Dsubqueries` 256 (was 32), `-Dctes` 64
  (was 16) and `-Dexpr-nodes` 32,768 (was 16,384). A statement binds to up
  to 256 query blocks and may be written in 512. With ZPM's smaller query
  blocks this adds 10,490,816 bytes to each read worker's context
  (`read_context_payload_bytes_per_worker` 50,691,568 for the hosted
  profile) and about as much static memory for the database's own
  workspace; CAPACITY.md has the cost per unit and the options that restore
  the former sizes.
- macOS builds run parallel workers. ZPM's worker threads now have a
  libc-linked backend, and macOS always links libc:
  - pthreads on a stack the worker maps itself, with a guard page;
  - wait/wake through pthread mutex and condition-variable buckets.
  `--workers N` works there instead of failing with
  `WorkersUnsupportedOnPlatform`. `tools/test_workers.py` and the macOS CI
  job now run the multi-worker tests.
- An active connection keeps its result and output pages between requests.
  - Each 1,000-row response used to give its pages back to the OS and fault
    them in again on the next request: about 2 MB of page faults and
    0.9-1.9 ms of kernel time per query.
  - Pages are now returned only after the connection has been idle for
    250 ms. Resident pages beyond the admission charge are held as a surplus
    grant on the admission ledger. If the ledger refuses the grant, the pages
    go back at once.
  - dbMeter's 1M-row filter on hosted runners, 3 trials of 5/15/60 s:
    - EPYC 9V74: 334 -> 896 q/s at 1 client, 877 -> 2,063 at 8.
    - Xeon 6975P-C: 414 -> 733 and 1,160 -> 2,098.
  - `--reactor-stats` adds `pages_released` and `surplus_charges`.
    `tools/test_page_faults.py` asserts that PK, filter, top-N and join
    requests take no minor faults in steady state (OPERATIONS.md, CAPACITY.md).
- Prepared reads skip repeated parsing.
  - A connection retains the bound plans of eight prepared PK lookups, so
    clients cycling through several statements stay on the fused path.
  - A detached Describe copies the row description of the request's bound
    plan, which its Execute then runs: psycopg's Parse/Bind/Describe/Execute
    is parsed and bound once instead of three times.
  - Each read context keeps its last bound plan, so a repeated `SELECT 1`,
    small scan or `COUNT(*)` skips parsing and binding until the next
    commit or session change.
  - A statement with one integer parameter that is not a PK lookup is
    remembered as such: dbMeter's filter case parses and binds once per
    request instead of three times.
  - ReadyForQuery after a detached read skips the reported-parameter scan.
  - `--reactor-stats` adds `prepares` and `plan_hits`, which
    `tools/test_statement_reuse.py` asserts.
- The response path is pinned and measured:
  - `--reactor-stats` adds send bytes, partial sends, responses, serve
    turns, request-to-last-byte wall time and session time.
    `tools/test_response_path.py` pins a 1,000-row response at one send and
    one serve turn.
  - `tools/transport_floor.sig` answers dbMeter's filter and top-N cases
    with canned rows.
- Read-only transaction blocks run on the parallel read lane, so psycopg's
  default mode and ORMs scale like autocommit (ZPM lazy transaction blocks,
  OPERATIONS.md).
  - `BEGIN` / `START TRANSACTION` at READ COMMITTED or REPEATABLE READ takes
    no transaction slot. Neither it nor the `COMMIT` or `ROLLBACK` of a block
    that has only read enters the exclusive lane.
  - The block's reads follow PostgreSQL's snapshot rules: a snapshot per
    statement, or the snapshot of the block's first statement.
  - The first write, lock, `FOR UPDATE`, `SAVEPOINT`, `SET` or DDL gives the
    block its slot, with ACCESS SHARE on the tables it read and its first
    snapshot. A writer entering the exclusive lane does the same for every
    lazy block that has read something.
  - A prepared PK lookup in a lazy block takes the fused read that
    autocommit takes, and the block keeps its unnamed portal after Sync as
    in PostgreSQL. That portal is bound only when a later message could
    observe it, so a stream of lookups never renders it.
  - ZPM starts lazy blocks only for stores whose embedder flushes them
    before writers (`lazy_blocks_enabled`): RAMSQL's standalone store, not
    `--database-cluster` databases.
  - SERIALIZABLE blocks keep the exclusive lane.
  - `--reactor-stats` counts `exclusive` and `lazy` requests.
    `tools/test_lazy_blocks.py` checks visibility under concurrent writers,
    the upgrade path, ACCESS SHARE against DDL, pg_stat_activity and the
    idle timeout. It also asserts that a read-only block never takes the
    exclusive lane.
- A statement whose client disconnected without Terminate is canceled at
  its next execution checkpoint, as a CancelRequest cancels it (parallel
  read lane, exclusive lane and single reactor); a fire-and-forget
  statement still completes (ZPM tcp_server.peerClosed,
  `tools/test_abandoned.py`). The checkpoint reads the clock once every 32
  execution polls.
- PK request path, round 2:
  - A reactor reads the clock once per pass.
  - While every connection is settled, the reactor reuses its last wait set
    for up to 1 ms.
  - ZPM #393 overlaps the lookup's cache misses (prefetch). It also stops
    each request from walking 65 portal slots and every reported
    parameter.
  - Server user time per prepared PK lookup on hosted runners:
    - Xeon 6975P-C: 2.57 -> 2.06 µs (1 client), 2.41 -> 1.86 µs (8 clients).
    - EPYC 9V45: 2.58 -> 2.06 µs and 2.12 -> 1.70 µs.
  - Throughput on the same runner is +2-6% against round 1. The single-client
    cases pass dbMeter's 2x gate on Xeon 6975P-C: 2.47x at 100K rows and
    2.36x at 1M.
- `--reactor-stats` prints each reactor's receive, send, wait, fused-read
  and exclusive-lane counters when it goes idle. `tools/test_pk_path.py`
  uses them to keep a prepared PK request at exactly one receive and one
  send.
- `tools/transport_floor.sig` is a zero-engine server that measures the
  transport floor of the PK cases. Some measured hosted 4-vCPU cohorts
  remain below 2x even without the engine (OPERATIONS.md); this does not
  establish a universal throughput ceiling on other cohorts or transports.
- On Linux the store uses transparent huge pages (`MADV_HUGEPAGE`, aligned
  to 2 MiB; `--no-huge-pages` turns it off). Eight-client PK lookups use
  10-17% less server user time, at +1% resident memory.
- Parallel reactors spin briefly before sleeping in the socket wait
  (`--reactor-spin-us`, default 200, adaptive; 0 restores always-sleeping
  reactors; OPERATIONS.md). A synchronous client's next request no longer
  pays a scheduler wakeup on the server, and a lone socket is probed by its
  receive. dbMeter's prepared PK lookups at one client on GitHub-hosted
  4-vCPU runners, same-runner A/B against native PostgreSQL 18.3: AMD EPYC
  7763 19.9k -> 26.9k q/s (1.5x -> 2.0x), Xeon 6975P-C 45k -> 74-77k
  (1.3x -> 2.2x, profiled), EPYC 9V45 33.5k -> 42.8k (1.15x -> 1.5x,
  profiled). Eight clients on four vCPUs gain 1-10% (1.2-1.8x): the
  co-located JDBC client and loopback TCP dominate there.
- Scan-dominated reads move a fraction of the bytes (ZPM narrow committed
  projection): every integral column of the committed scan projection is kept
  at its narrowest width (1, 2, 4 or 8 bytes, offsets from the column minimum)
  inside the region it always had, and larger TEXT columns as dictionary codes.
  The reviewer's sales fact row drops from 56 to 13 bytes of scan traffic, the
  size-scaling filter from 16 to 5. Projected filters emit their result rows
  from the narrow columns; dimension maps and CTE consumers read the
  dimension's projection in one pass instead of probing a version row per key;
  ORDER BY ... LIMIT k over materialized rows keeps a k-row heap; NUMERIC
  division runs in 128-bit arithmetic for ordinary operands. Lane helpers serve
  only a statement running alone, so 8 clients keep one CPU per statement. No
  capacity change: backing bytes and the integral-word budgets are unchanged.
- `sig build ramsql-scan-oracle` and `sig build ramsql-scan-bandwidth`
  (docs/ANALYTICS_PROOF.md): oracle loops over the narrow columns checked
  against the SQL answers with ns/row and bytes/row, and the machine's
  streaming read bound.

- One read can use several cores (ZPM scan lanes): `--workers N` starts N - 1
  lane helpers, granted only while CPUs of the N-worker budget are idle, so
  concurrent clients keep one worker each. Large filtered scans, aggregates
  before joins, dimension grouping, per-label DISTINCT, single-key grouping,
  fused CTE aggregates and dimension key maps split their scans; dense
  NULL-free scans fold in column-at-a-time blocks. Helper stacks are charged
  with the reactor stacks.
- Integrate ZPM wave 7 (B12 production readiness). gen_random_uuid, uuidv7
  and pgcrypto read the OS CSPRNG; pg_sleep sleeps instead of spinning and
  stops within 10 ms on cancel or statement_timeout. pg_stat_activity lists
  every client of every database (peer address and port, backend start,
  states, lock waits); pg_cancel_backend and pg_terminate_backend (FATAL
  57P01) act on other sessions. Values longer than -Dtext-bytes go out of
  line into a per-database value heap (--value-heap-bytes, --max-value-bytes,
  --value-scratch-bytes; CAPACITY.md) and replay from the WAL. The large
  types are initialised in place (ZPM mem_init): the executable maps 15 MB
  instead of 73 MB, and a server starts at 7-8 MB resident.
- Per-statement cost no longer grows with the configured capacities (ZPM
  #389): statements parse and bind in place, and pool scans stop at the
  highest slot in use. Point reads at 16 clients 148k -> 178k tps.
- `--checkpoint-every N` rotates after N records also under group commit:
  a due rotation settles the staged commits instead of sliding to a later
  commit. pg_dump/pg_restore of public SERIAL defaults under an empty
  search_path (ZPM #370). A statement parked on a row keeps its place in
  line for it, so a later conflicting NOWAIT gets 55P03 as in PostgreSQL
  (ZPM #390, isolation LK9).

- Add an explicit PostgreSQL 16 tooling profile, with PostgreSQL 18 remaining
  the default. Keep startup, SHOW/current_setting, version() and detached reads
  consistent; select the matching profile for stock PG16/18 archive CI, without
  rewriting dumps or bypassing pg_dump's server-version check. Full archive
  qualification on the final SDK/dependency pin remains required.

- Update hosted tools to verified Sig 0.6.6 and native source `385e9158`,
  including upstream AArch64 code-generation fixes. Initialize the QEMU virt
  PL011 in pure Sig ZPM before native readiness and use a binary QEMU serial
  backend in the test harness. Real native SB0X (20 tests/1,010 assertions) and
  SB0K (17/996) pass locally. Full CI on the final candidate remains required.

- Requalify the merged-wave boundary after hosted fetch-all passes every
  original query through 1M. Fix detached command-cycle idle bookkeeping and
  read-only transaction Describe; use explicit fail-closed ZPM recovery for
  checksum-damaged complete WAL frames, retaining repair of incomplete appends.
  Update archive checks for real table row types, native access methods and
  unsupported-conversion SQLSTATEs. Follow-up CI is pending. The completed
  preceding dbMeter campaign passes correctness but only 7/16 performance gates.

- Qualify the merged ZPM wave through `fc47291b` together with bounded
  PostgreSQL direct-projection streaming. The candidate preserves MVCC snapshots
  across owned result batches and portal suspension, and releases held resources
  on cancellation/timeout even when a client stops reading. Add real libpq and
  socket tests with three result rows/four workspace rows to native CI. Original
  JDBC fetch-all through 1M and all 24 size checks pass locally with one and four
  workers at unchanged benchmark budgets. PG16/18 stock archives and hosted
  performance qualification are pending; this is not a release or speed claim.

- Deparse view/materialized-view `_RETURN` rules in pure Sig ZPM,
  reusing real view definitions and caller-owned wide output. Stock PG16/18
  deparsed-action checks and archive round trips pass both directions. The full
  source workflow, stricter 4 MiB routine gate and hosted/SB0 release matrix pass;
  [qualified preview](https://github.com/SB0LTD/ramsql/releases/tag/ci-v0.3.0-beta.3-run.46034039560.1).

- Preserve public SQL/PLpgSQL routines, delegated EXECUTE ACLs, triggers and
  DO NOTHING rules in RSBASE10 compact images. Qualify live generation rotation,
  owned routines, replacement/revocation WAL and reopen alongside large objects.
  Stock PG16/18 plain/custom archives pass both directions, including future
  defaults. Other catalog image classes/layouts remain open.
- Support user-routine ALTER FUNCTION/PROCEDURE OWNER with stable OIDs and ACL
  endpoint transfer; expose rule definitions and typed trigger flags, qualified
  callbacks and wide definition/default-ACL output with full 63-byte role names.
- Reduce wide-cell expression stack frames without changing evaluation/checkpoint
  order. Debug and ReleaseSafe pass the unchanged 4 MiB CI gate. All 106 strict
  PostgreSQL smoke programs pass; full SQL conformance remains incomplete.

- Add schema-scoped routine default privileges in pure Sig in ZPM, qualified with
  stock PG16/18 plain/custom archives in both directions, future routine ACL
  probes, concurrent default visibility and crash/WAL recovery. Global
  grants/options combine with per-schema additions;
  arbitrary routine namespaces and full catalog snapshots remain open.

- Support global ALTER DEFAULT PRIVILEGES ON FUNCTIONS/ROUTINES in ZPM,
  including PUBLIC, grant options, rollback and future function/procedure ACLs.
  Verify committed-default visibility during concurrent edits, own-transaction
  creation, WAL recovery and stock PG16/18 archives. RSBASE09 preserves default
  templates for future routines; live routine catalog snapshots remain open.

- Qualify all 106 PostgreSQL inventory smoke programs against frozen PG18.3
  in CI, retaining the unchanged strict comparator. Run database lifecycle in
  the documented cluster profile and record every scope's actual configuration.
  Full feature-inventory closure and current native MySQL/T-SQL lanes remain open.
- Support delegated EXECUTE ACLs for SQL functions/procedures, ON ROUTINE
  lists, public-qualified expression/CALL/DROP, empty-path lookup rules and
  immutable routine window inputs in pure Sig in ZPM. Verify qualified functions,
  aggregate/window composition, volatile sequence arguments, privileges and WAL
  recovery through stock PG16/18 archives in both directions.

- Support function/grantee lists and `GRANTED BY` current-user validation
  for EXECUTE grants in ZPM. Qualify duplicate and quoted recipients,
  atomic list revocation, independent delegation chains, WAL recovery and
  stock PG16/18 ACL archive round trips in both directions.

- Add persistent EXECUTE grants for `lo_import(text)`, `lo_import(text, oid)`
  and `lo_export(oid, text)` through ZPM. Test delegated and inherited access,
  grant-option cascades, forced-kill WAL recovery and stock PG16/18 plain and
  custom archive round trips with ACLs enabled.

- Expose PostgreSQL's pristine `template0` and initialize the writable
  `template1` on its first connection. Support durable database copies
  with independent WAL identity and validate stock cluster archive restore.

- Build hosted archives with 32 tables, 9 stored columns per table and
  200-byte text values. Verify these capacities with a client and WAL reopen
  on the exact release binary.

- Preserve standalone sequence definitions and their WAL reservation
  boundary across checkpoint publication and crash recovery. Existing
  table-only images retain their original format.
- Add PostgreSQL float8 degree trigonometry with `sind` and `cosd`.

- Add opt-in live checkpoint rotation for a single durable PostgreSQL
  database. Bootstrap from an offline WAL, then publish sealed generations
  and switch the active WAL under the stable writer lock. Release tests
  kill and reopen the server during checkpoint publication and WAL handoff.

- Add PostgreSQL TLS 1.3 with SCRAM channel binding, encrypted cancellation
  and explicit native workers. Linux x86-64 and ARM64 tests exercise real
  PostgreSQL clients, COPY, prepared SQL, TLS key updates and WAL reopen.
- Add multi-command PostgreSQL simple-query handling and extended
  Parse/Bind/Execute transactions committed at Sync. Extended COPY shares
  that transaction boundary. COPY inside a simple batch is tracked separately.
- Integrate stock PostgreSQL plain-dump import, session settings and
  catalog relation identities. Export and general pg_restore remain open.
- Add optional 32-byte MVCC headers and a packed tier for eligible cached
  projected reads, with explicit memory charges and invalidation.
- Add the optional 128-client hosted PostgreSQL build and caller-provided
  readiness storage. Keep the configured connection default at 16.
- Begin idle-in-transaction timeout accounting after the response drains.


- Add the opt-in PostgreSQL database cluster with separate database storage
  and WALs, authenticated database routing, CREATE/DROP DATABASE and
  `pg_database` discovery. This beta profile supports four databases, one
  reactor and one configured login.
- Add opt-in durable PostgreSQL two-phase DML, including recovery of unresolved
  transactions, lock ownership and commit/rollback decisions after restart.
  Cluster mode shares the prepared identifier namespace and capacity grant
  across database stores.
- Accept a SCRAM credential list for multiple login roles on the single-database
  listener. Bind authenticated clients to the privileges of their catalog roles.
- Size the default PostgreSQL read-reactor pool from native CPU limits,
  available memory and the configured connection ceiling. `--workers 1` fixes
  one reactor. One execution lane owns writes.
- Include typed integral banks in hosted release binaries. Support opt-in
  lean banks, bounded joined Top-N, and linear replay validation for durable
  100M-row fact tables.
- Return PostgreSQL admission errors when the connection budget is exhausted.
- Keep notification cursors on the serialized path and align TRUNCATE
  visibility with WAL replay when an older snapshot is open.
- Use the owning PostgreSQL session for catalog lookups, session functions,
  and temporal conversions that need a named-zone resolver.
- Route reads through PostgreSQL table locks while exclusive DDL holds a lock
  or waits ahead of them.
- Add PostgreSQL enum and composite catalog definitions with transactional
  WAL replay. Support standalone enum literal casts and flat, typed `ROW(...)`
  composite projections with PostgreSQL text and binary wire values.
- Parse MySQL backtick identifiers and two-argument `LIMIT`. Support signed
  integer literal result metadata, signed integer `IFNULL`, and `DATE_ADD`
  with day and month intervals for dates and canonical ISO date strings.
- Parse T-SQL bracket identifiers and literal `SELECT TOP`. Support signed
  integer `ISNULL`, calendar `DATEADD` on typed dates, and native TDS 7.3+
  DATE result framing. See the compatibility plan for remaining dialect scope.
- Support named-relation `VACUUM` and `ANALYZE` for ordinary and materialized
  tables without descendants. Reclaim MVCC versions beyond the live snapshot
  horizon and rebuild committed row, column and primary-key summaries.
- Run the PostgreSQL differential suite against an isolated native Windows
  PostgreSQL installation using `tools/test_postgres_compat.py --postgres-bin`.
- Support transactional SMALLINT, INTEGER and BIGINT domains with one simple
  CHECK comparison, optional NOT NULL and standalone explicit casts. Preserve
  PostgreSQL base-type wire metadata and recover domain definitions from WAL.
- Support PostgreSQL JSON EXPLAIN for simple SELECTs. ANALYZE reports the
  observed root operation and its actual output cardinality. Plan-only mode
  binds the query without evaluating it.
- Match PostgreSQL command completion for CREATE AS, SET CONSTRAINTS, indexes,
  MERGE, views and materialized view refresh. Support CSV `FORCE_QUOTE` on
  `COPY TO STDOUT`, including named output columns. The Windows candidate
  passed all eight associated native PostgreSQL 18.3 wire probes.
- Retain running and COPY statement snapshots during reclamation, including
  resume under version pressure. Exhaustion returns 53200 with statement
  rollback instead of silently skipping rows (STO-02).
- Persist globally pending sequence log-ahead watermarks when a consumer
  commits while the owner remains live (STO-04). Preserve subsequent cache-hit
  commits without an extra record. Add ascending/descending replay, process-kill
  and PostgreSQL crash differential regressions.

- Prevent timestamp literal, DATE conversion, calendar arithmetic and interval
  accumulation/`ago` overflow from terminating the server. Reject unsupported
  date offsets typed BIGINT; reject subtraction of infinite dates. Preserve
  native PostgreSQL precision rounding and signed interval boundaries. Add
  full-year-range core properties, PG16/PG18 server boundary cases and native
  SB0X/SB0K SQLSTATE/session-survival probes.

- Extend ZPM window execution with bounded ROWS/GROUPS, integral-key RANGE
  offsets, frame exclusions and aggregate FILTER. Use caller-owned exact prefix
  states and MIN/MAX ordinal trees, with charged scalar fallback. Add eight
  independent PostgreSQL semantic cases for frames, errors, binary parameters,
  deferred expressions and volatile evaluation. The combined source passes the
  three-OS SQL matrix and all 32 active server/release/native checks; broader
  window functions and language coverage remain incomplete.

- Qualify the prior reporting pin: all seven original full-5M and subset dbMeter
  correctness checks pass for RAMSQL, PostgreSQL and IRDB in run 41024725859.
  PG16/PG18 memory/durable+SCRAM and all 32 active hosted/native/release checks
  passed in runs 41024653323/41024653363. The full-data timings retain a substantial
  IRDB lead; this is correctness progress, not an all-engine performance claim.

- **Behavior change:** durable startup no longer creates a missing data file.
  Pass `--create-data` on the first start; otherwise a missing `--data` path
  (default `ramsql.wal`, relative to the working directory) fails with
  `DataFileMissing` and its absolute path before any listener opens. Startup
  prints the absolute data file path to stderr (SRV-01).

- Add ranking and aggregate windows after grouping/HAVING, including partition
  and peer ordering, total shares before LIMIT, and unbounded prefix/full ROWS
  frames. Add flat ROLLUP/GROUPING with exact independent subtotal state and
  NULL-level separation. Both use caller-owned ZPM query storage; remaining
  forms and qualification requirements are documented explicitly.

- Add temporal `to_char` through ZPM for timestamp/date report expressions,
  including session-zone formatting and bounded caller-owned output. Add Q03
  PostgreSQL differential cases and a three-way region/month report. Numeric,
  interval, localized and ISO-week formatting remain documented gaps.

- Fold exact grouped customer membership over contracted unique dimension
  chains using caller-owned bitmaps and typed COUNT/SUM/AVG state. Repeated
  values across different keys sharing one label count once; unsupported
  expressions, visibility and domains retain canonical SQL. Performance and
  release qualification remain explicit CI gates.

- Precontract eligible unique-key dimensions into compact group IDs before
  folding mixed dimension/fact grouping keys over committed columns. Dictionary
  and aggregate state borrow the existing query arena, with canonical SQL
  fallback for unsupported expressions, visibility and budgets. Qualification
  and performance measurement remain separate CI gates.

- Keep multiple direct COUNT/SUM/AVG channels in typed caller-owned group state
  for eligible committed column scans. This covers two-sum grouped CTEs while
  preserving existing specialized paths and ordinary SQL for unsupported
  expressions, snapshots and budgets. No local throughput measurement or
  all-workload speedup is claimed; qualify the candidate in CI.

- Validate single-character LIKE escapes through the scalar UTF-8 decoder.
  Preserve malformed-input rejection while supporting native SB0 toolchains
  without the whole-buffer validator's vector reduction.

- Enable ZPM's guarded factorized aggregate operators: aggregate fact measures
  before unique-key dimension joins, and carry typed COUNT/SUM producer state
  through eligible grouped CTE/derived consumers. Both borrow initialized query
  scratch and retain canonical SQL for unsupported expressions, snapshots,
  nullable/wide producer totals or insufficient workspace. Runtime measurements
  and full integration qualification are tracked in the candidate PR; no new
  benchmark leadership, SQL parity or 100M-row capacity is claimed here.
- Add conservative block-presence summaries to the committed scan projection.
  Equality can skip a block only when the value's residue bit is absent; every
  surviving block retains exact value/null/live comparisons. Metadata borrows
  charged caller backing and follows durable publication, replay, copy and slot
  compaction. Detailed repeated timings and the retained earlier regressions are
  tracked with the candidate; full-suite benchmark leadership remains unproven.
- Reuse binder-validated DATE payloads, refine sparse predicate survivors before
  join probes, and prove when grouped aggregates can use 16-byte state in ZPM.
  Three original five-million-row trials measure median q5/q6 throughput of
  151.00/1369.80 queries/s, with zero timed errors and 3/7 original checks passing.
  Preserve rejected fingerprint/cancellation experiments and host-variation
  controls in the streaming report. IRDB remains ahead; the live advantage gate
  has not passed and dbMeter remains unmerged.
- Select safe leading predicates before streaming dimension probes; preserve
  throwing ON/probe behavior and complete residual evaluation. Discover fact
  columns per query block, batch visibility masks, preserve typed DATE values
  in committed projections, and fold bounded wide integral groups in existing
  caller-owned scratch. Retain original five-million-row checks, profiles and
  positive/negative timing results in the
  [streaming campaign](benchmarks/dbmeter-streaming-20261028/REPORT.md).
  IRDB leadership, full SQL parity and 100M-row SQL capacity remain unproven.
- Correct Windows workspace admission in ZPM: distinguish commitment from
  residency when applying app/job limits, and count process-private ownership
  separately from app/shared usage. Qualify an untouched native mapping against
  independent OS counters and retain isolated five-million-row JDBC comparisons
  with PostgreSQL and IRDB, including the remaining query and performance gaps.
  Three eight-worker selective-join trials improve median throughput from 3.30
  to 11.90 queries/s; this remains slower than either reference on that query.
- Add PostgreSQL ROUND numeric/float8 overloads, preserve NULL/type/signed-zero
  behavior, and guard extreme-scale arithmetic. Keep pure ROUND expressions on
  bounded streaming aggregate paths while retaining sequence/subquery guards.
  Load the reviewer's actual five-million-row data with the default text build;
  totals and two original query checks pass. Four full-suite SQL feature gaps
  remain. Retain failures and exploratory performance deficits explicitly.
- Validate direct row-directory candidates for dense integer primary keys using
  canonical snapshot visibility and exact key checks, with ordinary hash/MVCC
  fallback. A fixed per-table hint adds no query workspace or per-row index.
  Three matched million-row JDBC trials improve median throughput from 29.1 to
  32.8 queries/s; IRDB remains substantially faster on the analytic mix.
- Reproduce the reviewer's dbMeter JDBC suite with its original SQL/expected
  results and supplied IRDB Java client. Add a benchmark driver with immutable
  source checks, per-engine provenance, bounded JVM heaps and retained failures.
- Execute eligible PostgreSQL extended autocommit reads concurrently, including
  private Describe metadata, bound portals and named prepared binary queries.
  Keep transactions, COPY and suspended portals exclusive. Check actual extended
  overlap, publication exclusion, cancellation, timeout recovery and 640 binary
  prepared queries alongside the existing live worker contracts.
- Filter committed non-null integral predicates before fetching full MVCC rows;
  preserve exact scalar short-circuit work counts and fallbacks. Batch work
  charging between observable polls with 76,801 equivalence assertions. Avoid
  clearing/copying full prepared SQL capacity for short Parse/Bind messages.
- Stream exact integral COUNT(DISTINCT) states from caller-owned bitmap storage.
  The reviewer's million-row sales subset passes 7/7 checks on Windows with the
  default text-128 build and Linux with an explicit text-32 profile, using unequal
  runtime table banks. Sparse/wide unsupported domains retain exact general
  fallback; this does not provide 100M-row physical SQL storage.
- Retain a fresh ten-case IRDB 1.10.821 native SQL-string replay at 100k rows.
  Every result passes and every case wins the finite speed screen, including
  sort, range, grouped, mixed and churn cases. Prepared-query comparisons,
  multiple large tables and 100M-row SQL capacity remain unqualified.
- Borrow arithmetic and PK-probe operands, reuse visible key hits, and gather
  current committed integral fact inputs from the existing column projection.
  Preserve checkpoint charges, NULL/error evaluation and MVCC fallback. In a
  corrected matched 100k joined-read experiment, median latency is 7.0 ms versus
  16.4 ms for streamed versions and 34.0 ms for materialized joins. Raw profiles,
  source/binary hashes and all checked trials are retained; reference-engine
  superiority and 100M-row physical SQL capacity remain unproven.

- Stream scalar/group aggregates over primary-key inner joins without building
  input-sized intermediate tuples. Checked live queries load 100,000 fact rows
  and two dimensions and succeed with 32 workspace rows; the preceding binary
  returns 54000 on the same fixture. Outer/non-key/DISTINCT shapes retain their
  existing bounded behavior. The matched single-client memory-only benchmark
  reduces median latency from 34.6 ms to 16.1 ms on one Windows host; this is a
  RAMSQL revision comparison, not a PostgreSQL/IRDB or 100M-row capacity claim.
- Discover effective machine resources on Windows, Linux and macOS, and charge
  server page regions and worker allowances to a shared admission ledger. Add
  `--machine-capacity`, `--memory-budget` and `--os-headroom` diagnostics/options.
- Allow concurrent PostgreSQL simple autocommit reads with multiple native
  workers. Execution contexts are owned per worker and reused between clients, sharing
  table storage under a reader/writer
  gate; mutations and reclamation remain exclusive. Read memory is budgeted,
  with exclusive fallback when private buffers cannot be admitted.
- Check concurrent wire execution, cancellation/timeouts, writer exclusion and
  uncommitted visibility. Add `profile-reads` for checked native phase timings.
- Retain checked wire measurements: eight clients/four workers reach about
  130k PK queries/s versus 67k with one worker on this Windows host, while CPU
  cost rises from 14 to 27 microseconds/query. This is an outstanding efficiency
  cost, not evidence of PostgreSQL/IRDB superiority or 100M-row SQL readiness.

## 0.3.0-beta.2 — 2026-10-27

- Bind query scratch and per-client result/response storage from caller-owned OS
  page regions. Runtime `--work-rows` and `--result-rows` no longer require rebuilds
  or put giant arrays in the executable. Default rows/workspace 4,096, results
  8,192, parser expressions 8,192; runtime clients up to 60 (default 16).
- Per-slot `--table-rows`/`--table-versions` avoid uniform largest-table budgets.
  Reservations remain explicit and bounded; inline values still cost memory.
- Push safe available predicates into all-inner joins before intermediate emit.
  Outer/volatile/correlated cases retain conservative evaluation.
- Fix uniqueness checks using a compiled mask against runtime-sized PK indexes.
- Increase prepared-source storage and return recoverable 54000 errors after
  bounded draining of oversized authenticated SQL frames. Return PostgreSQL
  FATAL 53300 on SQL pool exhaustion through a separate bounded admission queue.
- Experimental Windows/no-libc Linux `--workers` for socket/protocol reactors,
  caller-owned native thread controls, serialized shared SQL, generation-bound
  cancellation and joined cleanup. Default one worker; macOS/SB0 remain one.
- Native Linux release builds use Sig's pinned no-libc public runtime I/O patch
  and ZPM's native vDSO wall clock. Compiler/matching standard library remain
  Sig 0.6.4; public runtime archive identity is recorded and checked separately.
- Independent reviewer regressions cover 5,000 rows, 500-row/four-value INSERTs,
  seven aggregates, 2,000 returned rows, selective three-way joins with tiny
  scratch, 32 transactions, unequal-bank restart and duplicate-key rejection.
- Checked wire PK measurements show improvement with four reactors at eight
  clients on one Windows host. This is not evidence of parallel SQL execution,
  PostgreSQL parity or universal superiority; see the reviewer follow-up report.

The beta.1 source review was not a published release: its PR workflow validated
artifacts but skipped publication by design. Beta.2 is
[published with assets](https://github.com/SB0LTD/ramsql/releases/tag/v0.3.0-beta.2)
from `defacb76de8f2c95bdf4f80b2575fbfde791d8cf`. The explicit publication
[workflow](https://github.com/SB0LTD/ramsql/actions/runs/40452582057) passed.
All 28 checksummed files and eight target packages were independently verified
after download; the Windows package also executed `--version`/`--capabilities`.

## 0.3.0-beta.1 (source review; unpublished)

### Added

- `--capabilities`: effective runtime row/version/backing budgets and compiled
  SQL/protocol/security limits, without starting a server or touching the WAL.
- Independent build budgets for columns, result rows, row locks, WHERE predicates,
  expression nodes and FROM relations. A 16-column/1,024-result profile is tested
  through libpq with 12-column data, 600 returned rows and 200-byte text.
- A packaged, exclusive-create PostgreSQL SCRAM verifier helper and live
  onboarding test. No password-in-argv option; printable ASCII helper passwords.
- README, capacity guide, operations, implemented SQL reference, audit and staged
  roadmap. Release packages include the guides and credential helper.
- Checked production trace/replay tooling, independent PostgreSQL model checks,
  corruption rejection and retained IRDB comparison evidence.

### Performance and implementation since alpha.4

- ZPM exact committed scalar/group summaries, dense-key ordered probes,
  caller-backed compact integer columns, bounded vector/scalar predicate masks
  and specialized COUNT/SUM scans. Pending changes and old snapshots retain MVCC.
- Readiness-gated accepts and native wall-clock improvements; optimized bounded
  grouping/top-k paths. All remain allocator-free with explicit memory costs.
- All 21 finite read comparisons against IRDB 1.10.821 passed at 10k/100k/1M
  rows; 10 additional wide-profile cases passed. See raw evidence.

### Corrected

- Removed stale alpha candidate/large-aggregation-loss wording from the current
  overview; historical reports are retained with their actual source identities.
- Distinguished stored-row capacity from returned-row/workspace/schema limits,
  dialect adapters from full dialects, and SB0 memory transports from hosted TCP/WAL.

### Still limited

No TLS/roles, complete PostgreSQL/dialect parity, online backup/checkpoints/WAL
compaction, multi-worker engine or unbounded result streaming. Stock profile
defaults remain small and visible. This is a scoped prerelease, not production
graduation. No WAL format change or general downgrade guarantee is introduced.

## 0.3.0-alpha.4

- Hosted runtime row/version buffers, exact native SB0X/SB0K release artifacts,
  checksum/provenance and executable hosted/native release validation.
- PostgreSQL-first shared MVCC server, synchronous typed WAL/recovery, SCRAM,
  offline validated backup and independently tested MySQL/TDS adapters.
- Initial scale/reference benchmarks. Later optimization evidence identifies
  newer source revisions and must not be attributed to the published alpha.4 binary.

Earlier alpha history is preserved in Git tags and historical compatibility and
benchmark documents; it is not evidence of full production compatibility.
