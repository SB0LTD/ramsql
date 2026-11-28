# PostgreSQL feature gaps and divergences

**Reconciled 28 November 2026 (B12 wave 7)** against the production-readiness
audit of ZPM `4463c772` and RAMSQL `608385a`. The audit read every refusal site
in the engine, wire, store and server (879 + 37 + 5) and checked each gap
against native PostgreSQL 18.7. This page replaces the gap list of the
`2f060c2` audit (October 2026). Most of that list has since closed:

- `VARCHAR(n)`, `SERIAL` and table constraints, including foreign keys;
- secondary indexes, ALTER TABLE, TRUNCATE, views, schemas, COMMENT and GRANT;
- the string, session, math and date/time function families;
- `string_agg`, `array_agg` and `json(b)_agg`;
- UUID, BYTEA, arrays and `= ANY($1)`;
- `UPDATE ... FROM` and `DELETE ... USING`;
- extended literal forms, JSONB operators, jsonpath, regular expressions,
  LATERAL and set-returning functions in FROM;
- TIME and TIMETZ, COLLATE "C", `pg_typeof`;
- COPY over the extended query protocol.

Capacity limits are listed separately, with their defaults and errors, in
[CAPACITY.md](../../CAPACITY.md).

"Error" means the statement fails with the SQLSTATE shown, which is safe but
blocks the application. **Silently wrong** means the statement succeeds with
a result PostgreSQL would not give. Wave-7 lanes are working on several rows,
so check the ZPM pin's `docs/SQL_*.md` pages for what has closed since.

## 1. Gaps, ranked

| Id | Sev | Gap | Behaviour |
| --- | --- | --- | --- |
| U-01 | P0 | Startup-packet parameters other than `user`, `database`, `application_name`, `options` and `client_encoding` (`TimeZone`, `DateStyle`, `search_path`, `statement_timeout`, ...) | **Silently ignored.** pgJDBC, Npgsql, libpq and node-postgres send them. They work through `options=-c name=value`. |
| U-02 | P1 | Parameters of unknown type (OID 0) in statements that are not a plain SELECT/INSERT/UPDATE/DELETE on one table: CTEs, `VALUES`, derived tables, `FROM func($1)`, `INSERT ... SELECT $1`, `LIMIT $1` | 0A000, 42601 or 42P01 at Parse, or the parameter is described as `text`. Hits node-postgres, asyncpg, pgx, sqlx and Prisma. |
| U-03 | P1 | More than 8 named prepared statements or portals per session; more than 32 bound parameters; messages over 64 KiB | 54000. Driver statement caches (asyncpg, pgx, pgJDBC, psycopg 3, Rails) exceed 8. |
| U-04 | P1 | `client_encoding` aliases (`'utf-8'`, `unicode`, `SQL_ASCII`) | 0A000 at startup (asyncpg cannot connect), 22023 through SET. |
| U-05 | P1 | `SET IntervalStyle` other than `postgres` | 22023 (Rails). |
| U-06 | P1 | `pg_type.typreceive`, `typsend`, `typbyval`, `typalign` and `typsubscript` | 42703 in Npgsql's type load. |
| U-07 | P1 | Index operator classes (`varchar_pattern_ops`, `text_pattern_ops`, `jsonb_path_ops`, `gin_trgm_ops`); GIN, GiST, BRIN and SP-GiST | 42601 and 0A000. Django's auth and session migrations fail. |
| U-08 | P1 | `random`, `gen_random_uuid`, `md5`, `sha256` and related hashes, `encode`, `decode`, `format`, `make_interval` and other built-ins | 42883. |
| U-09 | P1 | FOR UPDATE / SHARE / SKIP LOCKED on joins, subqueries, CTEs, OFFSET or grouping | 0A000 (job-queue dequeue patterns). |
| U-10 | P1 | Unique partial indexes; unique expression indexes outside the compiled key subset | 0A000. |
| U-11 | P1 | CREATE EXTENSION other than plpgsql; `pg_available_extensions` | 0A000; 42P01. |
| U-12 | P1 | `DISCARD ALL / TEMP / SEQUENCES / PLANS` | 0A000 (connection poolers send DISCARD ALL). |
| U-13 | P1 | JSON set-returning functions: `jsonb_array_elements`, `jsonb_each`, `jsonb_object_keys`, `jsonb_to_record(set)`, `json(b)_populate_record(set)` | 42883. |
| U-14 | P1 | `pg_stat_activity`, `pg_locks` | 42P01 (monitoring tools). |
| U-15 | P1 | HASH or multi-column partitioning; indexes, new columns and foreign keys on a partitioned parent | 0A000. |
| U-16 | P2 | SET / SHOW of GUCs beyond about 35 (`work_mem`, `synchronous_commit`, `jit`, `enable_*`, `server_version_num`, ...) | 42704. |
| U-17 | P2 | ADD COLUMN with identity, a stored generated value, PRIMARY KEY or a volatile default; RENAME with dependent views | 0A000. |
| U-18 | P2 | EXPLAIN without parentheses, EXPLAIN ANALYZE, text format, joins and grouping | 0A000. |
| U-19 | P2 | VACUUM / ANALYZE without a table or with options; REINDEX, CLUSTER, CHECKPOINT | 0A000. |
| U-20 | P2 | Multi-object DROP (`DROP TABLE a, b`, `DROP FUNCTION f(), g()`) | 42601 or 0A000. |
| U-21 | P2 | `CREATE ROLE ... PASSWORD`, `CREATE USER ... WITH PASSWORD`, `ALTER ROLE ... PASSWORD`, `IN ROLE` | 0A000. |
| U-22 | P2 | `ALTER FUNCTION` beyond OWNER TO (SET, SECURITY DEFINER, RENAME, volatility) | 0A000. |
| U-23 | P2 | RANGE offsets over non-integral ORDER BY keys; JSON and ordered-set aggregates as window functions | 0A000. |
| U-24 | P2 | `REFRESH MATERIALIZED VIEW CONCURRENTLY` | 0A000. |
| U-25 | P2 | Row-level security with INSERT ... ON CONFLICT or MERGE | 0A000. |
| U-26 | P2 | pgJDBC `getImportedKeys` / `getExportedKeys` (nine comma-joined catalogs) | 54000. |
| U-27 | P2 | Replication protocol (walsender, logical decoding) | Absent; `replication=database` is accepted silently. |
| U-28 | P2 | `pg_get_constraintdef` of an exclusion constraint | 0A000. |
| U-29 | P2 | `pg_stat_user_tables`, `pg_stat_database`, `pg_stat_user_indexes`, `pg_prepared_statements`, `pg_prepared_xacts`, `pg_stats`, `pg_sequences`, `pg_user` and related views | 42P01. |
| U-30 | P2 | `ts_rank`, `ts_rank_cd`, `ts_headline`, `websearch_to_tsquery`, `ts_rewrite`; Snowball configurations other than english | 42883; 0A000. |
| U-31 | P3 | COPY to or from server files or PROGRAM, `COPY ... WHERE`, encodings other than UTF-8, FORCE_NOT_NULL, FORCE_NULL, DEFAULT, ON_ERROR | 0A000. |
| U-32 | P3 | `MERGE ... RETURNING`, MERGE INSERT OVERRIDING | 0A000. |
| U-33 | P3 | DEFERRABLE PRIMARY KEY (deferrable UNIQUE and foreign keys work) | 0A000. |
| U-34 | P3 | `UPDATE ... SET (a, b) = (SELECT ...)` | 0A000. |
| U-35 | P3 | Range, shell and base CREATE TYPE; `RETURNS record` without OUT parameters; less common trigger forms | 0A000. |
| U-36 | P3 | COMMENT ON FUNCTION, PROCEDURE, TYPE, DOMAIN, CONSTRAINT, TRIGGER and DATABASE | 0A000. |
| U-37 | P3 | Binary cursors; binary tsvector and tsquery I/O | 0A000. |
| U-38 | P3 | `SET TRANSACTION SNAPSHOT`, `pg_export_snapshot` | 0A000 (`pg_dump -j`). |
| U-39 | P3 | ICU, builtin-Unicode and nondeterministic collations | 0A000. |
| U-40 | P3 | Any ALTER TABLE once a table uses an integral version bank (`-Dintegral-version-banks`) | 0A000 (see [CAPACITY.md](../../CAPACITY.md)). |
| U-41 | P3 | A late PRIMARY KEY after DML on the same table in the same transaction | 0A000 (`pg_restore --single-transaction`). |
| U-42 | P3 | `server_version` | Reported as 16.0 while the engine follows PostgreSQL 18. |

## 2. Divergences recorded by earlier audits

The `2f060c2` audit recorded these divergences. Wave 7 did not re-run them,
so check them against the current pin before relying on them:

- interval input of the `'1-2'` and `'3 4:05:06'` forms, and `INTERVAL '1' DAY`;
- `x ISNULL` as a postfix operator;
- duplicate-alias and ambiguous ORDER BY names that are accepted instead of
  rejected (42712, 42702);
- `'NaN'::float8 / 0` and `'1._5'::numeric`;
- clipping multi-byte text to NAME;
- rounding of fractional interval units;
- zone names such as `CET` in timestamptz input;
- non-ASCII ILIKE folding and locale ordering (text orders as bytes, the C
  collation).

The wave-7 robustness audit records the crash, wrong-result and availability
findings (RB-*). The lanes fixing them document each result in their ZPM
`docs/SQL_*.md` page.
