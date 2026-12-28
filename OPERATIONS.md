# Operations

RamSQL 0.5.2 runs with a synchronous WAL; its durability, backup/restore,
operations and storage power-failure
[release gates](compatibility/release-gates.json) passed. Listeners bind 127.0.0.1
unless `--listen-addresses` says otherwise (see
[Network listeners](#network-listeners)).
Linux and Windows builds with native workers can run concurrent PostgreSQL
read sessions. Writes share one exclusive SQL lane. The default is one
database with READ COMMITTED transaction isolation. PostgreSQL compatibility is
still partial: qualify your own schema, drivers and workload before relying on it.

### Concurrency and durability with several workers

- **Group commit.** A durable commit appends its WAL record inside the
  exclusive lane, then leaves the lane. One waiting connection flushes the WAL
  for every record appended so far (one flush for many commits); the others
  wait for that flush. The transaction stays invisible, with its locks held,
  until its record is durable. Only then is it published and its reply sent.
  A failed flush fails every waiting commit: none of them is acknowledged,
  their connections close, and writes stay disabled (`58030`) until restart.
  Commits that send their own session a notification (`NOTIFY` with `LISTEN`),
  change `LISTEN` state, keep `WITH HOLD` cursors or use `SERIALIZABLE`, and
  `COMMIT` inside procedures, keep the synchronous flush. With one worker,
  every commit flushes synchronously. Linux uses `fdatasync`.
- **Prepared reads.**
  - **Retained PK plans.** A connection keeps the bound plans of its last
    eight prepared primary-key lookups, so a client that cycles through
    several of them (an ORM's statement set) stays on the fused read path
    without parsing or binding. A plan is checked on every use and bound
    again after any commit, a schema change, or a change of role or
    `search_path`.
  - **Describe.** Describe of a portal (or of a statement without
    parameters) on the read lane copies the row description of the plan
    the reactor bound for it. Its Execute and Sync, sent in the same write
    (psycopg's shape for a statement's first executions), run on that same
    plan, so one request parses and binds once.
  - **Retained plan.** Each reactor's read context keeps the last plan it
    bound. A request for the same text runs that plan again without parsing
    or binding, as long as nothing has committed since, the snapshot is the
    same, and the session values that binding reads are unchanged (role,
    time zone, public schema visibility, row security, XML options).
    Binding any other statement drops it. Primary-key plans and statements
    over views are never retained. A client repeating `SELECT 1`, a small
    scan or `COUNT(*)` parses once. Clocks are read when the plan runs, so a
    reused plan still sees the statement's own `now()`.
  - **Assertion.** `--reactor-stats` reports `prepares` and `plan_hits`.
    `tools/test_statement_reuse.py` asserts the PK cycle, the Describe case
    and the cheap statements, including that a commit binds again.
    ZPM's `contract-sql-pk-path` asserts the same rules in-process.
- **Readers under write load.** Autocommit reads run on the parallel read
  lane. Writers hold the exclusive lane only while executing, not while
  flushing, so reads keep their throughput under durable write load.
- **Read-only transaction blocks.** `BEGIN` / `START TRANSACTION` at READ
  UNCOMMITTED, READ COMMITTED or REPEATABLE READ (READ ONLY or not) opens a
  lazy block without a transaction slot. Its reads run on the parallel read
  lane with PostgreSQL's snapshot rules: READ COMMITTED takes a snapshot per
  statement, and REPEATABLE READ takes the block's snapshot at its first
  statement. The `COMMIT` or `ROLLBACK` of a block that has only read never
  enters the exclusive lane either. psycopg's default mode and ORMs wrap every
  read this way, and they now scale like autocommit.
  - **Upgrade.** The block's first statement that needs a transaction gives
    it a slot without changing what it has seen: ACCESS SHARE on every table
    it read and the snapshot of its first statement. Such statements are
    writes, locks, `FOR UPDATE`, sequences, DDL, `SAVEPOINT`, `SET`, `SHOW`,
    `PREPARE TRANSACTION` and `COPY`.
  - **Writers.** A writer entering the exclusive lane first gives a slot to
    every lazy block that has read something. So DDL waits for those blocks'
    ACCESS SHARE as in PostgreSQL, and a REPEATABLE READ snapshot keeps its
    row versions. Such a block's later statements and its `COMMIT` then take
    the exclusive lane, as before this change.
  - **Stay on the exclusive lane.** A lazy block reads serialized while a
    writer statement is in progress. The exclusive lane also keeps these
    blocks: SERIALIZABLE blocks (their reads are tracked for serialization
    failures), blocks under `transaction_timeout`, `LISTEN` sessions, roles
    set by `SET ROLE`, `BEGIN` inside a multi-statement query, and blocks
    begun by JDBC's pipelined `BEGIN`, which take their slot at their first
    statement.
  - **PK lookups.** A prepared PK lookup in a lazy block (pgjdbc's unnamed
    Bind, Execute and Sync) takes the fused read that autocommit takes, at
    the block's snapshot. The block keeps its unnamed portal, run to
    completion, until the next Bind or the block's end, as in PostgreSQL.
    That portal is bound only when a later message could observe it
    (Execute, Describe, Parse, ...); the next lookup's Bind replaces it
    unbound. A lazy `BEGIN` or `COMMIT` drops the unnamed statement and
    portal as every simple Query does.
  - **Embedders.** ZPM starts lazy blocks only for a store whose embedder
    gives them their slots before a writer runs (`lazy_blocks_enabled`).
    RAMSQL sets it for the standalone store; `--database-cluster`
    databases keep slotted blocks.
  - **Activity and limits.** pg_stat_activity shows lazy blocks with their
    state, xact_start and last statement.
    `idle_in_transaction_session_timeout` applies to them. If the
    transaction slots are exhausted when a writer must give a lazy block its
    slot, the block is aborted (25P02 until `ROLLBACK`).
  - **Assertion.** `--reactor-stats` counts `exclusive` and `lazy` requests,
    and `tools/test_lazy_blocks.py` asserts that read-only blocks never take
    the exclusive lane.
- **Long statements.** A long statement in the exclusive lane (a routine or `DO`
  loop, a large scan or sort) lets queued parallel reads run about once per
  millisecond. Other writers, statements inside written transaction blocks and
  new connections still wait for it: there is one exclusive execution lane.
  `statement_timeout` and cancel requests are enforced inside such loops.
- **Reactor spin window.** After socket traffic, a parallel reactor keeps
  probing its sockets with zero-timeout readiness tests for up to
  `--reactor-spin-us` (default 200 microseconds) before it sleeps in the
  socket wait. A client that sends its next request within the window finds
  the reactor awake, so neither side pays a scheduler wakeup, timer re-arm or
  cross-processor interrupt for it. Between empty probes the reactor yields
  its time slice, so other runnable threads (for example a co-located client)
  keep their processor. The window adapts per reactor: it halves whenever
  traffic returns only after a sleep longer than the bound and doubles back,
  up to the bound, when a sleep ends within it. Idle servers and sparse
  traffic therefore sleep almost at once. The cost is processor time while a
  connection is active: up to one busy processor per reactor whose clients
  send within the window. `--reactor-spin-us 0` restores always-sleeping
  reactors. The single-reactor server (`--workers 1`) always sleeps when
  idle. For standalone plaintext PostgreSQL, that reactor owns the
  listener and uses the prepared-read path.
  Why spinning and not another wait strategy: on GitHub's hosted 4-vCPU
  runners, `tools/transport_floor.sig` (a zero-engine server with the same
  JDBC client) measured spinning as the fastest strategy for one client on
  every runner type (2.15x to 2.54x native PostgreSQL), and within 4% of the
  best one (CPU-affine blocking on Xeon) for eight clients. io_uring with one
  enter per request, speculative receives and affine pinning did not beat it
  at one client. `--reactor-stats` prints each reactor's socket and request
  counters (one JSON line on stderr when it becomes idle);
  `tools/test_pk_path.py` uses them to keep a prepared primary-key request at
  exactly one receive and one send.
- **Long reads.** A commit needs the running reads of the tables it changed
  out of the store. A read that has run for 10 ms states which tables it
  reads, and a commit to other tables does not wait for it. A read of a view
  or the catalog, a sequence, or inside a transaction block states nothing,
  and every commit waits for it. DDL, checkpoints and similar steps need every
  running read out. A writer that has to wait keeps new reads waiting for up
  to 100 ms. If the read is still running then, the writer lets new reads in and
  tries again when that read has ended. Where long reads always overlap, it
  does so twice and then takes its turn, so they cannot keep it out. Commits
  to other tables are published past one that waits. An update of a table
  under a long read still waits for that read, and so do the statements that
  need the writer lane while a schema change (or a commit that is not grouped:
  memory-only mode, NOTIFY, SERIALIZABLE) waits in the middle of its
  statement. A reactor held by a long statement or such a wait
  gives its other connections to free reactors and gets them back afterwards.
  - **Assertion.** `--reactor-stats` counts `long_read_waits` and `lent`;
    `tools/test_reader_stall.py` measures short reads beside a long read and
    waiting writes, and checks which writes wait at all;
    `tools/benchmark_update_rate.py` measures updates per second beside
    analytic readers.
- **Reader ownership (pending qualification).** Each parallel reactor uses
  its own 128-byte-separated ZPM reader indicator. Lookups no longer increment
  a shared reader count or a shared execution counter. Writer intent blocks
  new readers, and writers drain every active reader before changing storage;
  WAL publication and version ownership keep their existing exclusion rules.
  Scan helper admission counts private activity indicators on its cold path.
  A connection close cannot leave its reactor marked busy. The native stress
  contracts pass on Windows/Linux Debug and ReleaseSafe (both Linux backends).
  End-to-end performance is unqualified until the original CI cases run with
  this exact binary and the released Sig 0.6.12 SDK.
- **Response path.** A response is encoded once into the client's response
  buffer and handed to the kernel in one send, in the same serve turn that
  read its request. The buffer is sized for a full result, so a reply of
  any size within `--result-rows` takes one send unless the socket's send
  buffer is full; a partial send waits for writability.
  - `--reactor-stats` counts the bytes the kernel accepted, partial sends,
    responses, serve turns, and two sums: the wall time from a request's
    arrival to its last byte in the kernel, and the time inside the
    protocol session (parse, bind, execution, encoding).
  - A prepared statement with one integer parameter that is not a primary
    key lookup is remembered as such, so its requests parse and bind once,
    not three times.
  - `tools/test_response_path.py` pins a 1,000-row response (23 KB,
    dbMeter's filter shape) at one send, one serve turn, and one parse and
    bind per request.
  - `tools/transport_floor.sig` answers dbMeter's filter and top-N cases with
    canned rows, which measures the transport floor for multi-row results.
- **Huge pages (Linux).** The store's backing region (and any other region
  of 64 MiB or more whose budget charge covers it) starts on a 2 MiB
  boundary and is advised `MADV_HUGEPAGE`, so under the usual distribution
  THP mode (`/sys/kernel/mm/transparent_hugepage/enabled` = `madvise`) the
  kernel backs it with 2 MiB pages without any privilege. Random point reads
  over a multi-gigabyte store then take far fewer TLB misses: with dbMeter's
  six size tables loaded (2.4 GiB, all of it backed by huge pages, resident
  memory +1%), eight-client primary-key lookups on GitHub-hosted Xeon
  runners used 10-17% less server user time per query. The alignment
  slack is unmapped at once: the region keeps exactly its reserved length
  and its resident memory never exceeds its budget charge, but each touched
  2 MiB extent becomes resident as a whole. With THP `never` the advice does
  nothing; with `defrag` = `madvise` a first touch may compact memory.
  Lazily charged regions (client results, worker scratch) keep 4 KiB pages.
  `--no-huge-pages` keeps the store on 4 KiB pages. Windows and macOS have no
  unprivileged equivalent and are unchanged. `grep AnonHugePages
  /proc/<pid>/smaps_rollup` shows how much of the store is backed.
- **Pre-startup connections.** Connections that have not sent a startup packet
  wait in a bounded queue. A silent connection older than 50 ms is replaced
  when the queue is full. While nothing can be replaced, new connections wait in
  the kernel listen backlog. SSL negotiation replies are sent immediately.
- **Client memory admission.** Each client reserves address space for its worst
  result (`--result-rows`). Admission charges it only a bounded working set
  (64 result rows and 1 MiB of response; `--capabilities` reports
  `admission_bytes_per_client`).
  - **While active.** A connection keeps the pages of its larger results
    resident. Their bytes beyond the working set are charged to the
    admission ledger as a surplus grant that grows with the connection's
    largest result, and new admission sees them as used. If the ledger
    cannot grant the surplus, the pages are returned right after the
    response instead.
  - **Once idle for 250 ms.** The pages beyond the working set go back to
    the OS and the surplus is released. An idle connection then holds its
    working set: 64 result rows and 1 MiB of response, plus its client
    metadata.
  - **Read workers.** A read worker's value scratch follows the same rule
    when it builds out-of-line values beyond 1 MiB.
  - **Why.** Returning the pages after every response made each large query
    fault them back in: about 2 MB and 1.3 ms of kernel time per
    1,000-row query.
  - **Assertion.** `--reactor-stats` counts `pages_released` and
    `surplus_charges`. `tools/test_page_faults.py` runs a PK lookup, a
    1,000-row filter, a top-N and a join a few thousand times each on one
    connection and asserts that the server takes no page faults per
    request in steady state and releases no pages while the connection is
    active.

### Monitoring and backend signals

- **pg_stat_activity** lists every established PostgreSQL client of the
  server, across databases in cluster mode: pid (the BackendKeyData pid),
  database, role, application_name, client_addr and client_port (the
  loopback peer), backend_start, xact_start, query_start, state_change,
  state, lock waits and the running or last statement (up to 1 KiB, as
  PostgreSQL's track_activity_query_size). Autocommit reads
  served on the parallel read lane do not update query, query_start or state;
  statements of transaction blocks do on either lane.
  pg_locks names the pid of each lock holder; pg_stat_database counts the
  database's sessions. MySQL and TDS clients are not listed.
- **pg_cancel_backend(pid)** delivers a cancel like a CancelRequest: a
  statement parked on a lock, a parallel read or the caller's own statement
  ends with 57014. **pg_terminate_backend(pid)** rolls back the session's
  transaction, releases its locks and closes it with FATAL 57P01
  ("terminating connection due to administrator command"); a reply the
  interrupted request had not sent is dropped. An unknown pid returns false
  with a WARNING. Superuser, role membership and pg_signal_backend rules are
  PostgreSQL's.
- **One exclusive SQL lane.** Both functions run as statements on the
  exclusive lane, so they wait for a statement that holds it: they cannot
  interrupt another session's running `pg_sleep`, long scan or routine
  loop in the exclusive lane, nor a long read on the parallel lane, which
  holds the data gate the lane needs. Use the protocol CancelRequest
  (libpq `PQcancel`, psycopg `cancel()`), `statement_timeout` or
  `--max-query-work` for those; they are delivered while the statement
  runs. `pg_sleep` sleeps in steps of at most 10 ms and checks for
  cancellation and `statement_timeout` after each step, so both stop it
  within about 10 ms; a sleeping statement holds the lane, as any
  statement does.
- **Abandoned statements.** A statement whose client closes its connection
  (no Terminate message) is canceled exactly as a CancelRequest would
  cancel it, on the parallel read lane and on the exclusive lane alike:
  an execution checkpoint peeks at the socket without consuming input. The
  first peek comes after 10 ms of execution and later ones at most every
  50 ms. The clock is read only every 32 execution polls, so a sleeping
  statement (one poll per 10 ms step) notices within about a third of a
  second. The session then
  ends and rolls back its block. A client that sends Terminate before
  closing (a fire-and-forget statement) is not abandoning its statement:
  it runs to completion, as in PostgreSQL. Bytes the client pipelined
  before closing are read first, so the close is only seen behind them.
  `tools/test_abandoned.py` covers both lanes and the single reactor.
- **Random values.** gen_random_uuid, uuidv7, pgcrypto's gen_random_bytes
  and gen_salt, and random()'s first seed read the operating system's
  CSPRNG (getrandom on Linux, BCryptGenRandom on Windows).

### Logging and statistics

A serving process writes one structured event per line on stderr
(`--log-format text`, the default, or `json` for one JSON object per line):

```
2026-12-10T08:15:02.113Z INFO startup version=0.5.2 listeners=postgres:127.0.0.1:5432 storage=wal workers=4 max_connections=64 tls=false memory_budget_bytes=... memory_granted_bytes=... log_level=info stats_interval_s=60
2026-12-10T08:15:02.113Z INFO ready listeners=postgres:127.0.0.1:5432
2026-12-10T08:15:07.410Z WARNING auth_failure role=app database=orders client_addr=127.0.0.1 client_port=50122 method=scram-sha-256 protocol=postgres
{"ts":"2026-12-10T08:16:02.114Z","level":"info","event":"stats","uptime_s":60,"connections":12,...}
```

Timestamps are UTC with milliseconds. A text value with spaces, quotes or
`=` is double-quoted with backslash escapes; invalid UTF-8 bytes become `?`.
Lines are formatted in a fixed 2 KiB stack buffer and written with one write
(no allocation; an overlong line drops its last fields and ends with
`truncated=true`). Passwords, SCRAM proofs, keys and statement text are never
logged. `--log-level error|warning|info|debug` (default `info`) drops events
below the level. The ad-hoc lines tools depend on stay as they were: the
`RAMSQL <protocol> <address>` lines on stdout, `ramsql: data file ...` and
`ramsql: startup needs ...` on stderr, and the `--reactor-stats` /
`--storage-stats` JSON lines. `--capabilities`, `--help`, backups and the CLI
modes write no events.

| Event | Level | Fields |
|---|---|---|
| `startup` | info | version, listeners (`protocol:address:port`, comma-separated, one per bound listener), storage (memory, wal, checkpoint, cluster), workers, max_connections, tls, memory_budget_bytes (ledger limit), memory_granted_bytes (granted at startup), log_level, stats_interval_s |
| `ready` | info | listeners: bound and accepting connections (the readiness signal for log-based supervisors) |
| `startup_failed` | error | reason (the error name `error: ...` also prints) |
| `shutdown_requested` | info | source (SIGTERM, SIGINT, CTRL_BREAK_EVENT, SERVICE_CONTROL_STOP, ...), sessions: a graceful shutdown began (see [Service lifecycle](#service-lifecycle)) |
| `shutdown` | info (error when the server stopped on an error) | reason (the shutdown request's source after a graceful stop, `stopped`, or the error), uptime_s; written when the serving loop returns, before `ramsql: shutdown complete`. A second signal, SIGKILL or a crash writes none |
| `auth_success` | info (debug for `trust` logins of `--insecure-local`) | role, database, client_addr, client_port, method (scram-sha-256, caching_sha2_password, sql_login, trust), protocol |
| `auth_failure` | warning | the same fields; PostgreSQL wrong passwords, unknown roles and roles refused after the password (NOLOGIN, CONNECTION LIMIT, no CONNECT); MySQL and TDS logins the server refused |
| `auth_timeout` | warning | client_addr, client_port (absent while the startup packet is still incomplete), protocol, suppressed (others folded into this line: at most one line per second): a connection was closed because its login took too long. Connections that never sent a byte before the startup packet are not reported |
| `connection_rejected` | warning | reason (`connection_limit`, `memory_limit` or the admission error), protocol, max_connections, suppressed (refusals folded into this line: at most one line per second) |
| `checkpoint_begin` | info | mode (inline_rotation, background), wal_sequence, image_rows (inline) |
| `checkpoint_publish` | info | generation, duration_ms, stall_ms (time writers waited: the whole rotation inline; the cut and the final hand-off with the worker) |
| `checkpoint_abandon` | warning, error when writes are disabled | reason, duration_ms, stall_ms, writes_disabled |
| `wal_error` | error | step (append, fsync), reason, writes_disabled: the writer is poisoned |
| `wal_poisoned` | error | step (group_commit_flush, checkpoint_settle), reason |
| `memory_exhausted` | warning | refusals (since the last summary), refusals_total, window_s: at most one summary per 10 s while the memory ledger or a table bank refuses allocations (statements see 53200) |
| `invariant_breach` | error | reason (InvalidReply: a protocol session broke its reply contract), protocol, client_addr, action (that connection is closed) |
| `fatal` | error | reason, message: a panic, written just before the process aborts |
| `stats` | info | every ramsql_stat_server counter, plus memory_used_bytes and memory_budget_bytes, every `--stats-interval SECONDS` (0 = off, the default; at most 86400) |
| `connection_error` | debug | reason, protocol, client_addr: a connection closed because serving it failed (a peer reset, an oversized request) |

**SQL views.** `ramsql_stat_server` (one row: uptime, connections current,
maximum and total, admission rejections, authentication failures,
statements, commits and rollbacks, WAL bytes, fsync count and average and
maximum latency, checkpoints published and abandoned, the last checkpoint's
duration and writer stall, refused memory allocations) and
`ramsql_stat_memory` (the ledger's budget and granted bytes, the client
result and response regions, the query workspace, and per database its table
banks, schema region, value heap, cursor pool and WAL buffer) are described
in [SQL_REFERENCE.md](SQL_REFERENCE.md#server-statistics-views). Counters
start at zero with each server start. Both views run on the exclusive lane.

**What to alert on.**

- Any `error` event: `wal_error`, `wal_poisoned`, `checkpoint_abandon` with
  `writes_disabled=true` (writes are refused until a restart recovers the
  WAL), `invariant_breach`, `fatal`, `startup_failed`.
- `memory_exhausted`, or `memory_refusals` growing: statements fail with
  53200. Raise `--memory-budget`, `--table-memory`, `--schema-memory` or the
  value heap, or lower per-client capacities.
- `connection_rejected`, or `admission_rejections` growing: clients see 53300
  (or a closed socket on TLS, MySQL and TDS listeners). Raise `--max-clients`
  or the memory budget, or pool connections.
- `auth_failures` growing quickly from one `client_addr`: password guessing.
- `checkpoint_abandon` (warning) repeating, `checkpoints` not advancing with
  `--checkpoint-every`, or `checkpoint_last_stall_us` near the latency budget.
- `wal_fsync_max_us` or a rising `wal_fsync_avg_us`: the disk under the WAL
  is slow; every durable commit waits for an fsync.
- `connections` near `max_connections`.
- No `ready` line within the startup timeout after a (re)start.

`tools/test_monitoring.py` checks the events in both formats, the levels,
both views and `--stats-interval` against a running server.

PostgreSQL simple Query messages can carry multiple supported SQL commands.
The server checks the entire frame before running its first command and
streams one command's response at a time. Implicit segments commit at the end
of the frame or at an explicit transaction boundary. A raw syntax error
rejects the whole frame. A runtime error stops execution at that command and
rolls back the current implicit segment. Earlier explicit commits persist.
Send `COPY` in its own Query message. A batch containing `COPY` or unsupported
raw grammar returns `0A000` before running any command.
`PREPARE TRANSACTION` in a batch requires an explicit transaction block.

Extended Parse/Bind/Execute groups retain implicit writes until Sync or a
successful multi-command simple Query completes on the same connection.
Flush and a single ordinary simple Query leave the transaction open.
Extended COPY FROM and COPY TO run as portals and share the same transaction
boundary. PostgreSQL 18.3 can report idle before publishing writes if Sync
immediately follows a single simple Query in a mixed-protocol group. RAMSQL
commits the group before reporting idle.

## Installation and startup

Verify the release checksums and inspect `provenance.json`, `RELEASE.md` and
`ramsql --capabilities`. Hosted archives provide a native executable. The
packaged `create_verifier.py` uses Python's standard library only; the server
needs no scripting runtime. From source the helper is under `tools/`.

```sh
python create_verifier.py --output postgres.verifier
./ramsql --capabilities --rows 4096 --versions 8192
./ramsql --data ramsql.wal --create-data --rows 4096 --versions 8192 \
  --auth-user postgres --auth-verifier-file postgres.verifier --port 5432
```

The default build holds 4,096 tables of up to 1,600 columns in two regions
per database: `--table-memory` (table rows, versions and indexes) and
`--schema-memory` (definitions). Size them for your schema, check
`table_memory_bytes` and `schema_memory_bytes` in `--capabilities`, and use
`--storage-stats` to watch what is in use; a full region fails the statement
with 53200 and changes nothing. Reopen a WAL or checkpoint with regions at
least as large as the data needs. See
[CAPACITY.md](CAPACITY.md#table-and-schema-memory-table-banks).

Pass `--create-data` only on the first start. Without it a missing data file
(`--data`, default `ramsql.wal` relative to the working directory) fails with
`DataFileMissing` before any listener opens and nothing is created. Startup
prints `ramsql: data file <absolute path> (opened)` or `(created)` to stderr.

The helper uses a random salt, PBKDF2-HMAC-SHA256 and exclusive file creation;
it never overwrites credentials. POSIX creation requests mode 0600. Windows
inherits directory ACLs: restrict them yourself. For automation only, explicit
`--password-stdin` reads one password line; do not put passwords in argv, logs
or source control. The helper accepts printable ASCII passwords; externally
provision PostgreSQL SCRAM verifiers for other encodings. With an existing WAL,
use `--auth-catalog-role` for one configured identity or `--auth-credentials-file`
with the [credential list setup](docs/GUIDE.md#authenticated-persistent-server) for
multiple identities. Create their SQL roles and privileges before startup.
Every configured role must resolve to an eligible login before the listener opens.
The listener accepts up to 512 credential records, subject to the available
SQL catalog capacity. Keep the `RAMSQL-SCRAM-V1` first line when editing the
list so mock salts remain stable, and protect backups of the credential file.

The server prints each actual listener address. `--port 0` selects an ephemeral
port. PostgreSQL defaults to 5432, MySQL to 3306, TDS to 1433 when selected by
`--protocol`. Extra `--mysql-port`/`--mssql-port` listeners share the same data.
Only `--insecure-local` permits unauthenticated adapters; it also disables PG
authentication and is refused unless every listen address is loopback.

### Network listeners

`--listen-addresses LIST` chooses the addresses of every listener (PostgreSQL,
MySQL and TDS), like PostgreSQL's `listen_addresses`. The list is
comma-separated; each entry is a literal IPv4 or IPv6 address (`10.0.0.5`,
`::1`, `[fe80::1%3]`), `localhost` (127.0.0.1 and ::1) or `*` (every IPv4 and
IPv6 address: 0.0.0.0 and an IPv6-only ::). A lone `::` without IPv4 entries is
dual-stack: IPv4 clients reach it as IPv4-mapped addresses and appear as IPv4 in
`pg_stat_activity.client_addr`. The default is `127.0.0.1`. Host names other
than `localhost` are not resolved; at most eight addresses after expansion; a
wildcard cannot be listed with another address of its family. With `--port 0`
one ephemeral port is chosen per protocol and shared by its addresses.

```sh
./ramsql --data ramsql.wal --auth-user postgres --auth-verifier-file postgres.verifier \
  --tls-cert-der server.der --tls-key-raw server.key --listen-addresses '*' --port 5432
# RAMSQL postgres 0.0.0.0:5432
# RAMSQL postgres [::]:5432
```

The server prints one `RAMSQL <protocol> <address>:<port>` line per listener,
with the address it actually bound (IPv6 in brackets); `--capabilities`
reports the configured list as `listen_addresses` (and its first entry as
`bind`). The ::1 and :: halves of `localhost` and `*` are skipped with a
stderr notice on hosts without IPv6; any other address that cannot be bound
fails startup (`AddressUnavailable` when the host lacks it, `BindFailed` when
it is in use).

Non-loopback listeners admit remote clients, so:

- `--insecure-local` with a non-loopback address fails startup with
  `InsecureListenAddresses` (exit status 2). Without credentials startup
  fails with `AuthenticationRequired` as before.
- With authentication but no TLS (`--tls-cert-der`/`--tls-key-raw`) the server
  starts and warns on stderr: SCRAM protects the password, but queries and
  results cross the network in cleartext. MySQL and TDS logins require TLS in
  any case.
- `--authentication-timeout-ms N` (default 10000) closes a connection that
  has not completed its login (PostgreSQL startup and SCRAM exchange, MySQL
  handshake, TDS PRELOGIN/LOGIN7) N ms after it took a client slot, even if
  it keeps sending bytes. Connections waiting in the pre-startup queue (and
  TLS handshakes) keep their shorter admission deadline of
  `min(--idle-ms, 1000)` ms. Time in which the server itself was too busy to
  read the client's answer is not counted. The client is told before the
  connection closes, also when only part of its startup packet arrived:
  PostgreSQL clients get FATAL `57014` `canceling authentication due to
  timeout`, MySQL clients error 1043 (`08S01`) `Bad handshake`, TDS clients
  error 17830. (PostgreSQL itself writes these words to its log only and
  closes without a message.) Nothing is sent during an unfinished TLS
  handshake, on a TLS listener to a client that has sent nothing or starts
  with TLS bytes it may not send yet, or to a client that does not read: the
  server never waits to deliver the message.
- On Windows every listener sets `SO_EXCLUSIVEADDRUSE`: no other process can
  bind the same port and address, not even with `SO_REUSEADDR` or a more
  specific address under a wildcard. A second server on a live port fails with
  `BindFailed` on every platform.

Firewalls, per-source connection limits and client certificate checks are not
provided by RAMSQL; restrict who can reach the port at the network layer.

Use client connect/query timeouts. `--idle-ms` expires idle sessions, with special
treatment for parked lock waits. `--max-query-work` limits execution checkpoints;
it is distinct from SQL `statement_timeout`, `lock_timeout` and deadlock checks.
PostgreSQL `idle_in_transaction_session_timeout` is a session setting in
milliseconds. It defaults to zero and supports `SET LOCAL`, `SHOW` and `RESET`.
A nonzero value starts after `ReadyForQuery` in an open or failed transaction
block. Expiry rolls the transaction back, releases its locks, sends fatal
SQLSTATE `25P03`, and closes the connection. Running and lock-waiting statements
use their own limits. `--idle-ms` remains a separate server-side socket limit:
a PostgreSQL session it ends gets FATAL `57P05` `terminating connection due to
idle-session timeout`, MySQL and TDS sessions are closed without a message.

A CancelRequest (`PQcancel`, Ctrl-C in psql, `pg_cancel_backend`) ends a
running statement with `57014`, with or without a `statement_timeout`. One that
arrives while the statement still waits for its turn behind another writer
takes effect as soon as the statement begins.

PostgreSQL `transaction_timeout` starts at the beginning of an explicit or
implicit engine transaction. It runs during execution, lock waits and time
between statements, and expires with fatal SQLSTATE `25P04`. Zero disables
the timer. A positive-to-positive change preserves an armed deadline. COPY
input checks a pending expiration when input resumes. The extended protocol
currently publishes autocommit at Execute. A shared implicit transaction
across Parse, Bind, Execute and Sync requires separate compatibility work.

PG cancellation is tested. A TDS Attention stops the session's request: one
that is answering between two parts of its result, one that waits for a lock
within a worker pass, and one that is executing at the engine's next
cancellation check (the socket is looked at about every 50 ms). The answer
ends with DONE_ATTN and the session goes on.

## Safety-checked build (opt-in, off by default)

Release binaries are built ReleaseFast. A ReleaseSafe build keeps the runtime
safety checks (bounds, integer overflow, `unreachable`), so a defect stops the
process with a panic instead of running into undefined behaviour. It is opt-in
and off by default because it costs about 20-34% on hot engine paths and 6-21%
end-to-end (pgbench, 16 clients; measured for the wave-7 capacity work).

- From source: `sig build -Doptimize=ReleaseSafe` (plus the usual profile options).
- From the release workflow: run it manually with `optimize: ReleaseSafe`.
  Tag pushes and default runs stay ReleaseFast.

Input the engine can reach from clients (SQL, wire bytes, COPY data, WAL) is
validated with returned errors in both builds; the safe build is a second line
of defence for engine defects, not a substitute for that validation.

## Optional PostgreSQL read cache

`--read-cache-bytes BYTES` reserves a shared cache for eligible PostgreSQL
autocommit analytical reads on a server with at least two workers. Zero is
the default. The same option works with `--workers auto` when the machine
can support at least two workers after charging the cache's page-rounded
region. Cluster mode uses one worker and rejects a positive cache budget.

Both `--capabilities` and `--machine-capacity` show the number of entries,
admitted payload bytes and page-rounded cache bytes. Each entry accepts SQL
up to 1 KiB and at most 128 result rows. For large tables with a committed
integral scan projection, the same opt-in budget may reserve up to one eighth
for entries holding 129 to 2,048 rows of up to four direct non-null integral
columns. The query must repeat within the same snapshot before publication.
The cache reports the projected tier's payload bytes, entry count and row
capacity in both capacity commands. A result can be reused within its
committed database snapshot. Writes, including DDL, advance the snapshot and
invalidate earlier results. Restricted roles, nondefault session settings,
work limits and timeouts use ordinary query execution. A restart starts with
an empty cache. A new medium query key runs the complete scan for its first
two successful observations and pays the packing cost on the second. Writes
advance the database snapshot, so even an unchanged query must build
observations again. The projected tier shares the requested byte budget with
the small aggregate tier. Measure cold-start and write-heavy workloads with
their own traffic patterns and cache budgets.

A source build may opt into 32-byte external MVCC headers with
`sig build -Dcompact-version-stamps=true`. The default build keeps its
existing layout. In a build with `-Dintegral-version-banks=true`, the
flag saves 16 bytes per provisioned version slot. The WAL format is
shared between builds. Both `--capabilities` and `--machine-capacity`
report the selected layout and the size of each provisioned version.

In a `-Dintegral-version-banks=true` build, a server started with any
nonzero `--table-integral-words` entry refuses every `ALTER TABLE`, for every
table, with `0A000`. A live `ALTER TABLE` copies the table into another
slot, but replay applies the change in place. With banked slots, the two
would leave different slots free, and later `CREATE TABLE` placements would
diverge. Run migrations on a server started without integral words, then
restart it with them.

## Service lifecycle

Runbook for starting, stopping, restarting and probing a server. Tested by
`python tools/test_lifecycle.py` (every serving mode; `--service` adds the
Windows service on an elevated shell).

### Start and readiness

Start with the same capacity and storage options every time (see
[Installation and startup](#installation-and-startup)). Add
`--pid-file PATH` to record the process id: the file is created exclusively
(an existing file fails startup before anything opens) and removed when the
server exits after a shutdown request. A pid file left behind means the
previous process crashed, was killed, or exited immediately on a second
signal: confirm no RamSQL process holds that id, then delete it.

After every listener is bound the server prints its listener lines to stdout
(`RAMSQL postgres 127.0.0.1:5432`, `RAMSQL postgres [::1]:5432`: one per
`--listen-addresses` entry and protocol), the `startup` and `ready` monitoring
events ([Logging and statistics](#logging-and-statistics)), and then one
readiness line to stderr:

```
ramsql: ready to accept connections
```

Under systemd (`Type=notify`, `NOTIFY_SOCKET` set) it also sends `READY=1`;
under the Windows Service Control Manager it reports `SERVICE_RUNNING`.

### Health probe

```sh
ramsql --health [--host 127.0.0.1] [--port 5432] [--timeout-ms 3000] [--user ramsql]
```

Like `pg_isready`, the probe sends a PostgreSQL startup message and needs no
credentials: an authentication request (or any error other than
"cannot connect now" 57P03 / "shutting down" 57P01) proves the server accepts
sessions. Nothing authenticates; it sends Terminate and closes. It prints one
line (`127.0.0.1:5432 - accepting connections`) and exits 0 when accepting,
1 when the port is unreachable, does not answer within the timeout, or the
server is shutting down (it accepts no new connections then), and 2 for bad
arguments. `--host` takes an IPv4 address or `localhost`. It probes the
PostgreSQL listener only; for MySQL/TDS listeners use a TCP check.

### Stop (graceful) and immediate stop

SIGTERM or SIGINT (POSIX), Ctrl-C, Ctrl-Break or closing the console
(Windows), or a service stop request starts a graceful shutdown, like
PostgreSQL's fast shutdown:

1. stderr: `ramsql: shutdown requested (SIGTERM): no new connections, ending N session(s)`
   and the monitoring event `shutdown_requested source=SIGTERM sessions=N`;
   systemd gets `STOPPING=1`, the Windows service reports `STOP_PENDING`.
2. Every listener (all `--listen-addresses`, every protocol) stops accepting. A statement still running is canceled at its
   next execution checkpoint (`pg_sleep`, scans, sorts and loops all have
   them); a statement waiting for a lock stops waiting.
3. Every PostgreSQL session ends as with `pg_terminate_backend`: its open
   transaction rolls back, its locks are released, replies already complete
   are still sent, and the client receives
   `FATAL 57P01 terminating connection due to administrator command`. MySQL
   and TDS sessions, and connections that have not started up, are closed
   (open transactions roll back).
4. Connections that do not drain within 5 seconds are closed.
5. Reactor threads and the checkpoint worker join. A background checkpoint
   rotation that has not selected its new generation is abandoned; the old
   generation stays complete and selected. The WAL closes. Every acknowledged
   commit was flushed before it was acknowledged, so nothing is written late.
6. stderr: the monitoring event `shutdown reason=SIGTERM uptime_s=...`, then
   `ramsql: shutdown complete`; the pid file is removed; exit status 0.

A second signal or console event during that sequence ends the process at
once (status 1, `ramsql: second shutdown request: exiting immediately`). That
is as safe as a crash: acknowledged commits are durable, recovery replays the
WAL and fails closed on damage, and uncommitted work is gone. SIGKILL or
`TerminateProcess` behaves the same; the pid file then stays behind.

Restart = stop, wait for the process to exit (the writer lock is released at
exit), start. A second server on the same data fails with `DataDirectoryBusy`
while the first still runs.

### systemd and launchd

Examples ship in hosted release archives and in the source tree:
[`packaging/systemd/ramsql.service`](packaging/systemd/ramsql.service)
(`Type=notify`, `PIDFile=`, `TimeoutStopSec=30`) for Linux and
[`packaging/launchd/com.sb0.ramsql.plist`](packaging/launchd/com.sb0.ramsql.plist)
(`ExitTimeOut` 30) for macOS. Both run `--serve` with SCRAM authentication on
an existing WAL; create the WAL and verifier first and keep capacity options
identical between starts.

```sh
sudo systemctl enable --now ramsql
systemctl status ramsql          # "ready to accept connections" in the journal
ramsql --health --port 5432
sudo systemctl stop ramsql       # SIGTERM, graceful
sudo systemctl restart ramsql
```

### Windows service

`ramsql --service <server options>` runs under the Service Control Manager.
A service has no console: `--service-log PATH` appends standard output and
error (listener lines, readiness, notices, the shutdown lines) to a file;
without it they are discarded. STOP and system SHUTDOWN controls start the
graceful shutdown above; logoff and console events are ignored. A failed
start or a non-zero exit is reported as service-specific exit code 1.
Started from a console, `--service` exits 1 and says it needs the Service
Control Manager. From an elevated prompt (note the space after each `=`):

```bat
sc.exe create RamSQL binPath= "\"C:\Program Files\RamSQL\ramsql.exe\" --service --service-log C:\ProgramData\RamSQL\ramsql.log --serve --data C:\ProgramData\RamSQL\ramsql.wal --auth-user postgres --auth-verifier-file C:\ProgramData\RamSQL\postgres.verifier --port 5432 --pid-file C:\ProgramData\RamSQL\ramsql.pid" start= auto obj= "NT AUTHORITY\LocalService"
sc.exe description RamSQL "RamSQL in-memory SQL server"
sc.exe failure RamSQL reset= 86400 actions= restart/5000
sc.exe start RamSQL
ramsql.exe --health --port 5432
sc.exe stop RamSQL
sc.exe query RamSQL      &REM STATE 1 STOPPED, WIN32_EXIT_CODE 0
sc.exe delete RamSQL
```

Grant the service account (here LocalService) modify rights on the data
directory, and create the WAL once beforehand (`--create-data`, from a
console as that account or before restricting the ACL). PowerShell's
`New-Service` / `Stop-Service` work the same way.

## Stop, backup, restore and upgrade

Stop the server as described in [Service lifecycle](#service-lifecycle).
Acknowledged writes were already flushed; uncommitted transactions do not
publish. A process termination test is not proof of physical power-loss safety.

Power loss and storage faults are qualified separately on Linux
(`tools/test_power_failure.py`, run as root in the CI `power` lane, ext4 and
xfs). dm-log-writes records every write, flush and FUA of a workload with
concurrent commits, `CHECKPOINT`, background rotations and online backups; the
log is replayed to flush/FUA points and to random points between them, as a
power cut that loses the unflushed writes (renames whose directory sync had not
happened included). Each state must mount, open, and hold every commit
acknowledged before the cut, with no partial transaction. dm-flakey also drops
every write from random moments (power cuts) and fails writes with EIO
mid-workload; full filesystems give ENOSPC. strace injects EIO into each
directory fsync, rename and `fdatasync` in turn and EIO/ENOSPC into WAL and
image writes, in the server and in online backup. Outcomes: a failed WAL write
or flush fails its commit and every later one (`58030`) until restart; a failed
image, new-WAL or staging step defers the rotation and removes its files; a
failed manifest switch (rename or its directory sync) disables writes until
restart; a failed directory sync while opening refuses startup. A restart
recovers every acknowledged commit in all cases.

With the writer stopped:

```sh
./ramsql --data ramsql.wal --rows 4096 --versions 8192 --backup-to backup.wal
./ramsql --data backup.wal --rows 4096 --versions 8192 \
  --auth-user postgres --auth-verifier-file postgres.verifier
```

Backup acquires the writer lock, validates/replays the source and publishes a
flushed whole-WAL copy; existing destinations are refused. Keep copies on
separate storage and test restore. Do not edit/truncate a WAL to bypass errors.
Recovery repairs a physically incomplete final append while preserving all
complete committed frames. A complete frame with damaged checksums, headers or
payload fails startup and backup with `CorruptLogHeader` or `CorruptLogRecord`,
including the final frame; the WAL remains unchanged. A final frame may have
been acknowledged before later corruption, so its position does not authorize
discarding it. One exception: a power cut can persist the WAL's new length
before the appended bytes (ext4 does), so the cut append reads as zeros from
where the last synced append ended, or from a disk sector boundary inside it,
to the end of the file. When those zeros cover bytes a written frame must
hold (its magic or sequence, or its `CMIT` commit marker), the append was
never synced and never acknowledged: recovery trims it and opens. The same
bytes would also result if the disk later zeroed an acknowledged final
frame; that commit is then lost, as in PostgreSQL, which treats zeros as the
end of its WAL. Any other damage still fails closed. ZPM's separate
corrupt-tail salvage policy is not selected by the server.
A running server can be backed up only in checkpoint mode (see
[online backup](#online-backup-and-checkpoint) below). There is no
pg_dump/pg_basebackup equivalence, replication or point-in-time recovery
facility.

### Live checkpoint generations

Checkpoint mode is opt-in for a single durable PostgreSQL database. Stop the
server and bootstrap a fresh checkpoint stem from its existing WAL. Generate
a database identity with Python or another source of 16 random bytes. Save the
resulting 32 hexadecimal characters with the service's storage configuration.
Use the same storage capacity flags when bootstrapping and restarting.

```sh
RAMSQL_CHECKPOINT_ID=$(python -c "import secrets; print(secrets.token_hex(16))")
./ramsql --data ramsql.wal --bootstrap-checkpoint \
  --checkpoint-stem /srv/ramsql/checkpoint --checkpoint-id "$RAMSQL_CHECKPOINT_ID"
./ramsql --checkpoint-stem /srv/ramsql/checkpoint \
  --checkpoint-id "$RAMSQL_CHECKPOINT_ID" --checkpoint-every 10000 \
  --insecure-local
```

The last command uses loopback-only unauthenticated access for evaluation. Use
the authentication, TLS and `--listen-addresses` flags described above for
your deployment.
Once checkpoint mode is serving, archive the original WAL and route all
restarts through the checkpoint stem. Each later commit belongs to the selected
generation, so restarting from the original WAL would serve stale data.
Omit `--checkpoint-every` to resume the selected WAL with automatic rotation
disabled. Rotation counts newly appended WAL records from startup or the last
rotation attempt, including batches recorded as one WAL entry. A due rotation
is not deferred by group commit: it first flushes and publishes the commits
still waiting for their flush.

Writers stall only for a bounded time while a generation is written, not in
proportion to the database size. A rotation of an image above
`--checkpoint-inline-rows N` row slots (default 4096; 0 sends every rotation
there) runs on a checkpoint worker thread in phases:

1. Cut (write gate): commits waiting for group commit are flushed, the MVCC
   snapshot is pinned and the old WAL's end recorded. No row is read.
2. Image (store lock only; readers keep running): rows visible at the pinned
   snapshot are written between writers' turns. When a writer waits and the
   image has held the store for 0.5 ms, the worker lets it in after the
   current row, so the image keeps moving under a steady stream of writes.
   Only the row slots in use at the cut are scanned; a table that moves to a
   larger block meanwhile (table banks) is read from its new block. Image
   bytes collect in a 1 MiB staging buffer and are written to the file with
   the store lock released, so a slow disk does not stall writers. Versions
   the snapshot can see are not reclaimed until the image is read. DDL committed or open meanwhile
   ends this image ("checkpoint deferred"); the next rotation tries again.
3. The image and the new WAL's anchor are synced and published under their
   generation names (nothing selects them yet).
4. Records the old WAL received since the cut are copied into the new WAL,
   outside every lock, until at most 256 remain.
5. Final (write gate): those last records are copied and the new WAL synced,
   then the manifest is switched and the writer handed to the new WAL. This
   costs a bounded number of records and syncs, whatever the database size.
   If writers keep more than 256 records ahead, the worker catches up and
   retries, copying the rest under the gate after eight attempts.
6. Superseded generations are retired, outside the write gate.

Until the manifest switch the old generation stays selected and holds every
acknowledged commit, so a crash at any phase recovers exactly as before (CI
kills the fixture after each phase with commits made after the cut, between
image rows and after the catch-up). An interrupted or failed rotation removes
the files it created; one at a time runs, and rotation triggers (including
`CHECKPOINT`) that arrive meanwhile wait for the next writer turn after it.
Smaller images, and servers that cannot start the worker, rotate inline under
the write gate, stalling writers for the whole image as before 0.5.0.
`tools/test_checkpoint_stall.py` measures the longest writer statement during
a rotation at several sizes and fails if it grows with the size.
The stable `STEM.lock` excludes a second writer for the entire server lifetime.
The manifest selects exactly one `STEM.gN.image` and `STEM.gN.wal` pair. The new
image, WAL anchor and selector are synchronized before the switch. An
uncertain selector write disables further durable writes until restart.
Startup requires a valid manifest and matching artifacts.

Keep the manifest, lock, and selected pair on the same local filesystem.
Checkpoint mode searches up to 64 subsequent generation slots for unused
filenames.

Superseded generations are retired automatically. After every durable
selection (a rotation, `CHECKPOINT`) and at startup, the server removes the
image and WAL of generations below the selected one, keeping
`--checkpoint-keep N` complete generations including the selected one
(default 2: the selected pair and the one before it, a fallback you can select
by hand; 1 keeps only the selected pair; 0 keeps every file, the behaviour
before 0.5.0; at most 64). Temporaries (`*.pending`) that an interrupted
checkpoint left below the selection are removed too. Files above the selection
are never touched; a later rotation skips them and retires them once they fall
below it. Retirement removes the oldest generation first, one file at a time,
and never the selected or kept ones, so a process killed at any point leaves
only files the next retirement removes (CI kills the fixture after the scan and
after every removed file). It scans down from the selection until 64 numbers
in a row hold no file; files below such a gap (only possible after manual
deletion) are left alone. A file another process still holds open (an online
backup reading it on Windows) may stay until the next retirement; that never
affects writes. Retirement runs after the rotation (under the write gate
only for inline rotations) and costs one existence check per generation
number scanned plus the removals. Do
not delete the stable lock file. If the initial bootstrap was interrupted
before publication, use a fresh stem and preserve the source WAL.

### Online backup and CHECKPOINT

`CHECKPOINT` (superuser or `pg_checkpoint`, as in PostgreSQL) publishes a
generation when anything was logged since the selected one, with or without
`--checkpoint-every`, and then retires superseded generations. Small images
are selected before the statement completes; a larger one is handed to the
checkpoint worker and selected shortly after it, without stalling writers
for the image (see the phases above).

An online backup copies a checkpoint database while the server keeps serving:

```sh
./ramsql --checkpoint-stem /srv/ramsql/checkpoint --checkpoint-id "$RAMSQL_CHECKPOINT_ID" \
  --backup-to /backup/ramsql/2026-12-10
# RAMSQL online backup complete (generation 42, sequence 81733)
./ramsql --checkpoint-stem /backup/ramsql/2026-12-10 --checkpoint-id "$RAMSQL_CHECKPOINT_ID" ...
```

It reads the manifest, copies the selected `STEM.gN.image` (verified against
the manifest's digest) and every complete record of `STEM.gN.wal` present when
the copy starts into `NEW_STEM.gN.image` and `NEW_STEM.gN.wal`, creates
`NEW_STEM.lock`, and publishes `NEW_STEM.manifest` last. Each target file is
created exclusively and synced; an existing target is refused
(`BackupTargetExists`) and a failed backup removes only the files it created,
so a target without a manifest is incomplete. The backup never takes the
writer lock, never writes a source file and does not load the database: it
needs only the `--transaction-bytes` buffer (pass the same capacity options as
the server). Its source handles let the server replace the manifest and remove
retired files meanwhile; a rotation or retirement that moves the selection
during the copy restarts it on the new generation (up to eight times).

Starting the server on the new stem with the same checkpoint id reopens
exactly the state at the reported sequence: the image plus the copied WAL
records, a prefix of the commit order. That prefix contains every commit
acknowledged before the backup started and may contain one whose
acknowledgement was still waiting for its flush, which the source's own crash
recovery would replay the same way. A backup is an independent copy of the
database with the same identity: never serve the source and a restored copy
from the same stem, and keep backups on separate storage. To shorten a
restore's WAL replay, run `CHECKPOINT` first. The ordinary-WAL `--data ...
--backup-to` backup remains offline.

Base images require no active transaction and a supported committed layout.
Supported formats preserve base tables, named schemas, standalone/owned sequences,
large objects and their ACLs/defaults. Sequence images retain durable reservation
boundaries, so cached values can be skipped after restart. RSBASE10 also preserves
public SQL/PLpgSQL functions/procedures, ownership/delegated ACLs, triggers and
DO NOTHING rules. Routine-only images need no dummy table. Current readers accept
RSBASE01-10; older binaries cannot open formats introduced after their release.

Custom schema ownership/grants, views and other catalog classes/layouts outside
the image exporter remain unsupported. A staging error leaves the current WAL
authoritative and logs a diagnostic. Checkpoint mode requires prepared transactions,
multi-database routing and secondary wire protocols to be disabled. CI kills
processes around publication boundaries and checks acknowledged writes after
restart; the routine fixture also verifies live rotation, replacement WAL,
owned routines, delegated privileges and restored procedure/trigger/rule effects.

`tools/test_upgrade.py` opens files written by the published 0.4.9 and
0.5.1 binaries (`tests/fixtures/upgrade-0.4.9` and `upgrade-0.5.1`: an ordinary
WAL, its offline backup and a checkpoint stem with images and a WAL suffix) and requires the same
answers, then writes, publishes a generation in the current image format,
retires the old generations and reopens; `--download` regenerates the
0.4.9 fixture with the published 0.4.9 archive for the host platform first.

Current commits use typed kind-3 records inside version-1 framing. Frozen legacy
kind-1/2 SQL logs have restricted recovery support; old binaries cannot read
kind 3. 0.5.2 does not introduce another WAL format, except that earlier
versions cannot open a log holding compressed column values. A comprehensive
cross-version migration/downgrade matrix is still absent. Preserve the old
binary/WAL and test an unchanged copied WAL with this version before upgrading.
Never downgrade the only copy of data or assume a successful open proves every
future workload fits. Reopen/restore must cover historical capacity peaks.
Restart with a `--transaction-bytes` (default: derived from `--tx-writes`) at
least as large as the one that wrote the WAL: recovery reads its largest
change record into that buffer and refuses to start otherwise.

## Failure diagnosis

- Startup without credentials fails rather than silently enabling trust mode.
- `DataFileMissing` names the absolute data path it looked for. Check the
  working directory and `--data` before using `--create-data`.
- A second writer is rejected. Do not use network filesystems without validating
  their locking and flush behavior.
- A physically incomplete final WAL record may be repaired on recovery. Complete
  framing/checksum/semantic corruption rejects startup before listeners open.
- Disk/append/flush failure poisons writes until recovery. An unsuccessful
  COMMIT may still have reached storage; reconcile outcomes before retrying.
- Row/result/value/workspace/write-set/version/lock exhaustion are independent.
  Preserve the exact SQLSTATE and `--capabilities` output when reporting a failure.
- There is no metrics endpoint. Collect stderr
  (structured events, see [Logging and statistics](#logging-and-statistics))
  with your supervisor, query `ramsql_stat_server` / `ramsql_stat_memory` or
  use `--stats-interval`, and monitor host memory/disk externally.

Named time zones use `--timezone-dir`, default `/usr/share/zoneinfo` on Linux/macOS.
Windows/native SB0 default to UTC, offsets and POSIX TZ strings unless zone data
is supplied. Case-insensitive zone lookup needs a `ramsql-zones.idx` generated by
`tools/fetch_tzdata.py`; cache slots are fixed and active references prevent eviction.

## Review checklist

Use disposable data first. Exercise your real schema, driver, transaction pattern,
result sizes, cancellation, restart and restore before measuring speed. Run the
same semantics/durability/concurrency against references. Report raw samples and
failures. Full PostgreSQL application/ORM/catalog compatibility and production
deployment acceptance remain [open gates](ROADMAP.md#production-graduation-gates).
