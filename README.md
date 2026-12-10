<p align="center">
  <a href="https://ramsql.com"><img src="https://ramsql.com/img/readme-banner.jpg" alt="RamSQL: SQL at the speed of memory. Pure Sig, zero allocators." width="100%"></a>
</p>

<p align="center">
  <a href="https://github.com/SB0LTD/ramsql/releases/tag/v0.5.0"><img alt="Release 0.5.0" src="https://img.shields.io/badge/release-0.5.0-7b5cff?style=flat-square"></a>
  <a href="https://ramsql.com/benchmarks"><img alt="Cache-proof, measured on 0.4.9: 4.18x IRDB" src="https://img.shields.io/badge/cache--proof%20(0.4.9)-4.18%C3%97%20IRDB-3dffa8?style=flat-square"></a>
  <img alt="Heap allocators: 0" src="https://img.shields.io/badge/heap%20allocators-0-38e8ff?style=flat-square">
  <img alt="Written in Sig" src="https://img.shields.io/badge/written%20in-Sig-ff4ecd?style=flat-square">
  <a href="LICENSE"><img alt="License: source-available" src="https://img.shields.io/badge/license-source--available-8b93a7?style=flat-square"></a>
</p>

<p align="center">
  <a href="https://ramsql.com"><b>Website</b></a> &middot;
  <a href="https://ramsql.com/benchmarks"><b>Benchmarks</b></a> &middot;
  <a href="https://github.com/SB0LTD/ramsql/blob/main/docs/GUIDE.md"><b>User guide</b></a> &middot;
  <a href="https://github.com/SB0LTD/ramsql/blob/main/CAPACITY.md"><b>Capacity</b></a> &middot;
  <a href="https://github.com/SB0LTD/ramsql/blob/main/SQL_REFERENCE.md"><b>SQL reference</b></a> &middot;
  <a href="https://github.com/SB0LTD/ramsql/blob/main/CHANGELOG.md"><b>Changelog</b></a>
</p>

**RamSQL is an in-memory SQL server written entirely in Sig, with no heap allocator,
garbage collector or third-party C code in its runtime.** Every buffer it will ever use is
sized before the first row arrives, so it never pauses, fragments or outgrows the
memory you grant it. Clients connect over the PostgreSQL wire protocol.

## Measured, not claimed

Every number below comes from public CI in [dbMeter](https://github.com/benor1470/dbMeter),
the reviewers' own benchmark harness. Each engine runs on the same GitHub Actions runner,
every answer is checked, and one wrong answer voids the run. Each table names the
binary it measured: these runs used the 0.4.9 and 0.4.8 releases. 0.5.0 has not
been measured in dbMeter yet, so none of these numbers is a 0.5.0 result.

**Cache-proof BI suite: RamSQL 0.4.9** ([CI run](https://github.com/benor1470/dbMeter/actions/runs/47993573496) ·
[full results](https://ramsql.com/benchmarks)). Fourteen BI query templates are drawn
at random, each with fresh parameters and an independently verified answer, so no
result cache can help.

| Queries/s, 1M sales rows | RamSQL | IRDB 1.10.821 | PostgreSQL 18.3 | vs fastest |
| --- | ---: | ---: | ---: | ---: |
| BI mix, 8 clients | **1,293** | 309 | 19 | **4.18×** |
| BI mix, 1 client | **656** | 203 | 12 | **3.23×** |
| 48 clients on 4 vCPUs | **1,292** | 326 | 44 | **3.96×** |
| Skewed data, 8 clients | **1,273** | 284 | 17 | **4.48×** |
| 4M rows, 8 clients | **238** | 98 | 5.6 | **2.44×** |

**Reviewer BI queries: RamSQL 0.4.8** ([CI run](https://github.com/benor1470/dbMeter/actions/runs/47901464317)).
These are the reviewers' original queries with 8 clients. IRDB has its result cache on.

| Case | RamSQL | Fastest reference | Ratio |
| --- | ---: | ---: | ---: |
| Full 19-query BI mix | **2,485 q/s** | 86 (IRDB) | **28.7×** |
| Sales mix, 1M rows | **6,142 q/s** | 435 (IRDB) | **14.1×** |
| Sales mix, 5M rows | **692 q/s** | 85 (IRDB) | **8.1×** |
| Primary-key lookup, 1M rows | **880,195 q/s** | 169,229 (PostgreSQL) | **5.2×** |
| Top-N sort, 1M rows | **4,707 q/s** | 38 (IRDB) | **124×** |

**Where we are still behind:** concurrent durable writes. Beside eight readers,
PostgreSQL completed 3,838 updates/s to RamSQL's 74 in the same 0.4.9 run.
Benchmarks are finite measurements on recorded hardware and versions; read the
evidence for the release you evaluate.

## Why it is fast

- **Zero allocators.** There is no malloc, no free and no GC on any path. Storage, query
  workspaces and client buffers are laid out once, so nothing fragments and nothing pauses.
- **Columns where scans need them.** Committed rows keep a compact column projection
  with zone maps, so filters read only the columns they use and skip blocks that cannot match.
- **One scan per star query.** A fact table joined to filtered dimensions groups in
  one parallel fact scan, with no row-by-row joins.
- **Exact totals, kept current.** Commits maintain exact per-group summaries, so
  eligible aggregates read totals instead of rows, at each statement's snapshot.
- **Every core, on budget.** Large reads split across idle helper workers under a
  fixed CPU budget. Every statement reads one consistent MVCC snapshot. Reads run
  in parallel with each other; writes run one at a time, and a long write lets
  waiting reads through at least every millisecond.

## Capacity planning: know your footprint before the first row

Sig gives every buffer a declared size, so RamSQL can compute its exact memory plan
before it starts and then never ask the operating system for more.

```sh
ramsql --machine-capacity --memory-budget 8589934592 --os-headroom 1073741824 \
  --table-rows 1000000,131072,... --work-rows 262144 --max-clients 56 --workers 4
```

```jsonc
{ // excerpt, RamSQL 0.4.9 sized for the 1M-row BI schema
  "available_physical": 15559868416,
  "process_budget_bytes": 8589934592,
  "backing_bytes": 5752162320,
  "query_workspace_bytes": 1019215872,
  "client_metadata_bytes": 77701120,
  "startup_region_bytes": 6885781504,   // 6.9 GB charged at startup...
  "startup_fits": true,                 // ...inside the 8 GiB grant
  "pressure": false,
  "read_workers": 4
}
```

1. **Measure.** `--machine-capacity` reads physical memory, cgroup v2 and Windows job
   limits and CPU affinity, then proposes storage and execution shares.
2. **Size.** `--table-rows`, `--work-rows`, `--result-rows` and `--max-clients` fix
   every region at launch. `--capabilities` prints the backing bytes without allocating anything.
3. **Run.** One byte ledger admits storage, workspaces, workers and client buffers.
   A client that would not fit gets SQLSTATE `53200`, so there is no OOM kill and no swap storm.

See [CAPACITY.md](CAPACITY.md) for every limit and option.

## Quick start

Download your platform's archive from the
[0.5.0 release](https://github.com/SB0LTD/ramsql/releases/tag/v0.5.0)
(`ramsql-0.5.0-x86_64-linux.tar.gz`, `-aarch64-linux.tar.gz`, `-x86_64-macos.tar.gz`,
`-aarch64-macos.tar.gz`, `-x86_64-windows.zip` or `-aarch64-windows.zip`),
check it against `SHA256SUMS.txt` and extract it. The server needs no runtime: no
Python, .NET or libc on Windows and Linux. On Windows use `.\ramsql.exe`.

```sh
./ramsql --demo                                     # self-contained example, then exit
./ramsql --machine-capacity                         # what this machine can hold
./ramsql --memory --insecure-local --port 5432      # disposable loopback server
```

```sh
psql "host=127.0.0.1 port=5432 user=postgres dbname=ramsql sslmode=disable"
```

```sql
CREATE TABLE readings (id INT PRIMARY KEY, value INT, label TEXT);
INSERT INTO readings VALUES (1, 42, 'sensor-a'), (2, 17, 'sensor-b');
SELECT * FROM readings ORDER BY value DESC LIMIT 10;
```

Production-style startup requires SCRAM credentials and a durable write-ahead log.
Listeners bind 127.0.0.1 unless `--listen-addresses` (a literal IPv4/IPv6 list,
`localhost` or `*`) opens them to the network; non-loopback listeners refuse
`--insecure-local` ([network listeners](OPERATIONS.md#network-listeners)).
The [user guide](docs/GUIDE.md#authenticated-persistent-server) covers credentials, TLS,
roles, clusters, checkpoints and backups.

## What works today

RamSQL 0.5.0 is a full release, built with Sig 0.6.12. Its
[release gates](compatibility/release-gates.json) for durability, authentication,
transport security, capacity and concurrency, backup and restore, operations and
storage power failure passed. Two gates are open and move to 0.5.1: PostgreSQL
compatibility is partial (RamSQL is not a complete PostgreSQL drop-in), and a
matched performance advantage is unproven.
PostgreSQL is the reference protocol and semantics.

| Interface | Tested with | Scope |
| --- | --- | --- |
| PostgreSQL v3 (default) | psycopg 3, libpq, JDBC | SCRAM, TLS 1.3, simple/extended queries, prepared statements, portals, COPY subset, cancellation |
| MySQL protocol 10 | PyMySQL, mysql-connector | Local trust or caching_sha2_password over TLS 1.3, text queries, experimental |
| SQL Server TDS 7.2–7.4 | python-tds | Local trust or encrypted SQL logins (TDS 7 or TDS 8 strict), SQL batches, bounded RPC, experimental |
| SB0X app on Galaxy | psycopg | The full server (TCP, SCRAM, optional TLS, durable WAL, `CHECKPOINT`, backup) in a smaller memory profile; see [native SB0](docs/GUIDE.md#native-sb0) |
| Embedded Sig | `Database(Config)` | Caller-owned storage and results |

The SQL subset covers typed CRUD with RETURNING, primary keys, defaults and generated
columns, sequences, joins, aggregates, CTEs, set operations, savepoints and
transactional DDL. All 106 PostgreSQL smoke programs match PostgreSQL 18.3 exactly,
and stock `pg_dump`/`pg_restore` from PostgreSQL 16 and 18 round-trip. RamSQL is
not a complete PostgreSQL: see the [SQL reference](SQL_REFERENCE.md),
[compatibility audit](compatibility/BETA_USABILITY.md), [release notes](compatibility/RELEASE.md)
and [roadmap](ROADMAP.md).

## Build from source

Use the [Sig 0.6.12 toolchain](https://github.com/SB0LTD/sig/releases/tag/sig-0.6.12-zig0.17.0.0d06e29).
ZPM, which holds the shared SQL engine, storage and wire codecs, resolves through its
pinned archive and SHA-256.

```sh
sig build -Doptimize=ReleaseFast
sig build test -Doptimize=ReleaseSafe
python tools/test_server.py && python tools/test_clients.py
```

The [user guide](docs/GUIDE.md#build-test-and-review) has the full test matrix,
runtime preparation and the six hosted targets (Linux, macOS and Windows on x86-64
and AArch64), plus native SB0.

| Layer | Owns |
| --- | --- |
| [Sig](https://github.com/SB0LTD/sig) | Compiler, build and standard primitives |
| [ZPM](https://github.com/SB0LTD/zpm) | SQL engine, MVCC storage, summaries, compact scans, wire codecs, TCP |
| RamSQL | Server policy, capacity profiles, persistence lifecycle, tests and releases |

## Documentation

| Document | Covers |
| --- | --- |
| [User guide](docs/GUIDE.md) | Install, run, secure, size and evaluate: the complete reference |
| [Capacity](CAPACITY.md) | Every limit, default and memory option |
| [Operations](OPERATIONS.md) | Durability, checkpoints, backup, restore and failure handling |
| [SQL reference](SQL_REFERENCE.md) | The supported SQL subset |
| [Benchmarks](https://ramsql.com/benchmarks) | Latest cache-proof qualification ([archive](benchmarks/README.md)) |
| [Changelog](CHANGELOG.md) | What changed in each release, with its CI evidence |
| [Roadmap](ROADMAP.md) | What is still ahead |

## License

RamSQL is proprietary, source-available software owned by SB0 LTD. It is free for
personal use and for research and teaching. Any business, production, hosted, embedded
or other commercial use requires a written license from SB0 LTD, the only party that
can grant one: [licensing@ramsql.com](mailto:licensing@ramsql.com). See [LICENSE](LICENSE).
It is not open-source software.
