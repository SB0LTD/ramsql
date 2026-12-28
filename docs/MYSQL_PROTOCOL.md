# The MySQL port

RAMSQL speaks MySQL's client/server protocol (protocol 10, 4.1 packets) on
`--mysql-port`, or as the primary listener with `--protocol mysql`. The code is
ZPM `src/db/mysql.sig` and the `src/db/mysql_*.sig` files beside it; the
listener, KILL and shutdown are in `src/server.sig`. Logins:
[MySQL and TDS password logins](MYSQL_TDS_AUTHENTICATION.md).

The server names itself `8.4.0-RAMSQL`. Drivers and object mappers choose
features by that number; Django 6.1 refuses anything before 8.4.

## Commands

| Command | Behaviour |
| --- | --- |
| COM_QUERY | One statement, or several with CLIENT_MULTI_STATEMENTS or COM_SET_OPTION. Without either, a second statement is a syntax error (1064). An error ends the packet. |
| COM_STMT_PREPARE, EXECUTE, CLOSE, RESET | Binary parameters and rows of every type. 256 statements, 192 KiB of statement text for each connection (then 1461). |
| COM_STMT_SEND_LONG_DATA | Up to 64 KiB waiting for the EXECUTEs of a connection. |
| COM_STMT_FETCH | Read-only cursors. A result larger than 192 KiB is sent as ordinary rows instead, which the protocol allows for any cursor request. |
| COM_INIT_DB, COM_FIELD_LIST, COM_PING, COM_QUIT | COM_FIELD_LIST names every default NULL. |
| COM_STATISTICS | Uptime, connections and statements of this server. |
| COM_PROCESS_KILL, `KILL [CONNECTION \| QUERY] id` | See below. |
| COM_CHANGE_USER | A new login with a new nonce; a refused one closes the connection. |
| COM_RESET_CONNECTION | Rolls back, and drops prepared statements, temporary tables, settings and user variables. |

Not supported: compression, `LOAD DATA LOCAL` (always refused with 3948),
query attributes, optional metadata, replication commands.

A statement in a prepared statement is planned when it runs. RAMSQL keeps no
plan or result of it.

## Results

- Column definitions carry the base table, the base column, NOT NULL, key and
  AUTO_INCREMENT flags, declared lengths and scales. RAMSQL works them out only
  for MySQL sessions, with one more parse of the SELECT.
- CLIENT_DEPRECATE_EOF, CLIENT_FOUND_ROWS and CLIENT_SESSION_TRACK (the
  character sets, autocommit and the database) follow the client's flags.
- A result of any size is sent in parts while the client reads it.
- An UPDATE counts the rows it changed, or the ones it matched with
  CLIENT_FOUND_ROWS. Its message has both numbers.
- PostgreSQL types without a MySQL counterpart (arrays, ranges, intervals,
  ...) are text columns. NaN, infinities and years after 9999 have no MySQL
  form: the statement fails with 1264 or 1292 instead of showing another value.

## Limits

A packet may have 65,532 bytes; `@@max_allowed_packet` says so. A longer one,
16 MiB chains included, is dropped and answered with error 1153, and the
connection goes on.

Text is stored as UTF-8. A client may use utf8mb4, utf8mb3, ascii, binary or
latin1 (converted both ways); another character set is refused with 1115.

## KILL

A connection's id is its client slot plus one, as `CONNECTION_ID()` and the
handshake give it. `KILL QUERY` ends the running or waiting statement with
error 1317 at its next execution checkpoint. `KILL` also rolls back and closes
the connection. A user may kill connections of the same user; any other needs a
superuser role. Without passwords (`--insecure-local`) every user is the same.

## Tests

- ZPM contracts `mysql` and `mysql_statements` (`sig build
  run-contract-mysql_statements`).
- `python tools/test_mysql_clients.py --binary PATH`: PyMySQL,
  mysql-connector-python, mysqlclient, Connector/J, mysql2, go-sql-driver,
  MySqlConnector, SQLAlchemy and Django, all unmodified, and the statements
  Laravel sends. The comments at its top list what each one sends by itself.
  With `RAMSQL_MYSQL_REFERENCE` every observation is compared with a real MySQL.
- `python tools/test_auth_mysql_tds.py --binary PATH`: logins over TLS.
