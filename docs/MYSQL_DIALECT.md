# MySQL SQL on the MySQL port

Statements that arrive on the MySQL port are read as MySQL 8 SQL: ZPM's MySQL
dialect layer translates each one and the engine runs the translation. The
PostgreSQL and TDS ports are not affected. The target is the SQL of ordinary
MySQL applications: WordPress, Laravel, Django and `mysqldump` files.

## What works

- **Definitions:** every type but the spatial ones, `AUTO_INCREMENT`,
  `UNSIGNED`, ENUM and SET, `ON UPDATE CURRENT_TIMESTAMP`, generated columns,
  CHECK, keys with prefixes and expressions, foreign keys, comments, `CREATE
  TABLE ... LIKE` and `AS`, `ALTER TABLE` with several changes, RENAME, views
  and databases.
- **Queries:** joins, `GROUP BY` with `WITH ROLLUP` and
  `ONLY_FULL_GROUP_BY`, `LIMIT a, b`, UNION, CTEs, window functions,
  `REGEXP`, `<=>`, JSON paths with `->` and `->>`, `GROUP_CONCAT`, and MySQL's
  string, date, number and JSON functions.
- **Writes:** `INSERT ... ON DUPLICATE KEY UPDATE`, `INSERT IGNORE`, `INSERT
  ... SET`, REPLACE, UPDATE and DELETE with ORDER BY and LIMIT or over several
  tables, and the strict and non-strict modes.
- **Session:** SET, SQL_MODE, user variables, SHOW, DESCRIBE, EXPLAIN,
  `information_schema`, warnings, USE and transactions.

What it refuses, where an answer differs from MySQL's, and its fixed sizes are
in ZPM's `docs/SQL_MYSQL_DIALECT.md`. The ones met most often:

- FULLTEXT and SPATIAL keys, partitions, triggers, routines and `JSON_TABLE`
  are refused with an error.
- A table has at most 8 keys.
- Collations ending in `_ci` ignore case but not accents.
- A new column always goes last; FIRST and AFTER give a warning.
- TIME values run from 00:00:00 to 23:59:59.999999.
- Transactions are REPEATABLE READ. Writing a row that changed since the
  transaction began gives error 1213; run the transaction again.

A database named in SQL is a schema of the RAMSQL database, and `ramsql` is
its schema `public`. The same tables are open to PostgreSQL clients, which see
the MySQL types as domains of the schema `ramsql_mysql`. A table made there
can be read from the MySQL port too.

## Loading a dump

```sh
mysqldump --no-tablespaces --skip-triggers --net-buffer-length=16384 shop > shop.sql
mysql --host 127.0.0.1 --port 3306 ramsql < shop.sql
```

One statement may have 65,532 bytes; `--net-buffer-length` keeps the dump's
INSERTs below that. The dump switches `foreign_key_checks` off, which
needs a superuser role (or `--insecure-local`).

A foreign key may name a table that comes later in the dump. It is stored with
its own table from the start, so `SHOW CREATE TABLE` lists it and a restart
keeps it, and it is checked as soon as that table exists. If you load a dump
over existing tables that views read, drop the views first: a table that a view
reads is not dropped.

## Tests

```sh
python tools/test_mysql_dialect.py --binary PATH --report mysql-dialect.json
```

The expected answers in it are MySQL 8's. With
`RAMSQL_MYSQL_REFERENCE=mysql://user:password@host:port` every statement also
runs on that server and the answers are compared. A missing driver skips the
run, or fails it with `RAMSQL_REQUIRE_CLIENTS=1`.
