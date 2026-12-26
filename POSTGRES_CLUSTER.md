# PostgreSQL durable database cluster

`--database-cluster` selects a PostgreSQL-only server of several databases.
`--workers` applies as for one database. Use `--create-data` to initialize it, then reopen it with the same
`--data` base path and without `--create-data`. For example:

```sh
ramsql --database-cluster --data ./example --create-data --insecure-local
ramsql --database-cluster --data ./example --insecure-local
```

The base path names an `example.cluster` journal and an
`example.db-<oid>.wal` per database. Leave the journal and its database WALs
together when stopping or moving the server. The ordinary single-database
WAL path retains its established behavior. Offline backup is currently
single-database only.

Connect to the initial `postgres` database. A simple Query frame containing
`CREATE DATABASE name` creates a database from `template1`. Open a connection
to `template1` to add objects that new databases should inherit. Its storage
is provisioned on the first connection. `CREATE DATABASE name TEMPLATE template0`
uses the pristine UTF-8, C-locale template. An existing database may also be
named explicitly as the source. The source must have no other connections
or outstanding prepared transactions. The destination is published after
its WAL has been flushed and replayed.
`DROP DATABASE [IF EXISTS] name` requires the target to have no connections or
prepared transactions. The initial database is retained. Both commands require
an idle transaction state. `CREATE DATABASE` takes `OWNER`, `TEMPLATE`,
`TABLESPACE`, `CONNECTION LIMIT`, `ALLOW_CONNECTIONS` and `IS_TEMPLATE`.
`ALTER DATABASE` changes the name, owner, tablespace, connection limit,
flags and settings; it is an ordinary statement, transactional and allowed
in PL/pgSQL.

## Roles and other shared objects

Roles, memberships, role and database settings, tablespaces and the
databases' own attributes and grants belong to the cluster. Every database's
Store holds all of them, so privilege checks and queries never look
outside their own Store. A transaction that changes them commits in every
open database: it is durable in its own WAL first, then in the others, and
opening the cluster brings a Store that missed the last change up to date.
One transaction at a time may change shared objects; a second one fails
with `55P03`. `PREPARE TRANSACTION` refuses such changes (`0A000`).

With `--auth-verifier-file` alone the server accepts only the configured
`--auth-user` over verified SCRAM (or explicit loopback trust). With
`--auth-credentials-file`, or `--auth-catalog-role` and a verifier, every
login binds a role. See
[roles in a database cluster](docs/MYSQL_TDS_AUTHENTICATION.md#roles-in-a-database-cluster).

A cluster written by 0.5.0 or older opens unchanged. If its databases have
different roles, the server says so and each keeps its own.

## Capacity and recovery

Capacity is four ordinary databases
including `postgres`, plus the writable template. Each open Store has its
own configured table and workspace budget. The protected `template0`
requires no Store or WAL.

Prepared transaction identifiers and `--max-prepared-transactions` apply to
the entire cluster. Resolve each prepared transaction through its owning
database. Opening the cluster validates the recovered identifiers and grant
before admitting connections. Check for outstanding prepared transactions
before lowering the grant. The `pg_prepared_xacts` administrative view is
still pending.

The cluster journal records an OID reservation before file provisioning. An
acknowledged CREATE means the database WAL's cluster/OID identity and the
journal publication record are durable. The journal keeps the name a database was
created with; the shared objects hold its current name and owner. DROP commits a tombstone before
reclaiming the Store and attempting file removal. A failed or interrupted
provisioning may leave an unreferenced WAL. OID reservations keep these files
separate from subsequent databases. Recovery requires matching identity
records on every published Store before the listener starts.

Database creation supports UTF-8, the C locale, the libc locale provider
and the default tablespace's files. Prepared database utility statements
and forced drops remain open. The `pg_database`
catalog exposes ordinary database identities, ownership and both
template flags. Older clusters with an ordinary database named
`template0` or `template1` retain that database's identity and contents.
Cluster mode accepts one SCRAM verifier, a credentials file or catalog
role binding, and PostgreSQL TLS (`--tls-cert-der`, `--tls-key-raw`), and
has no MySQL or TDS listener. Checkpoints, online backup and group commit
are single-database only: a database's WAL grows until it is recreated.
