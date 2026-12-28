# MySQL and TDS password logins

The MySQL and SQL Server (TDS) listeners accept password logins when the
server has PostgreSQL credentials and TLS configured:

```sh
./ramsql --data ramsql.wal --auth-credentials-file roles.credentials \
  --tls-cert-der leaf.der --tls-key-raw leaf.scalar --mysql-port 3306 --mssql-port 1433
```

`--auth-user` with `--auth-verifier-file` (optionally `--auth-catalog-role`)
works as well, and `--protocol mysql` or `--protocol mssql` can be the primary
listener. Without TLS, startup fails with `AuthenticationRequiresTls`: both
protocols send the password itself during login, so it never crosses plain
TCP. `--insecure-local` keeps the empty-password local trust and cannot be
combined with TLS. `--capabilities` reports `"mysql_tds_authentication": true`
for such a configuration.

## Verification

There are no separate MySQL or SQL Server password hashes. The password the
client sends over TLS is checked against the user's SCRAM-SHA-256 verifier:
PBKDF2-HMAC-SHA-256 with the verifier's salt and iteration count, then the
derived StoredKey and ServerKey are compared in constant time. Unknown users
are checked against a stand-in verifier with the same salt length and
iteration count, so a wrong password and an unknown user take one path and
return the same error. With `--auth-credentials-file` or
`--auth-catalog-role` the session then binds the catalog role exactly as a
PostgreSQL login does: the role must exist, allow login and hold CONNECT,
its privileges and row security apply, and its `ALTER ROLE ... SET` defaults
are installed (see [role passwords set in SQL](#role-passwords-set-in-sql)
for the role checks). Passwords are used as bytes: printable ASCII passwords match
what PostgreSQL clients derive; non-ASCII passwords match only if the
verifier was created from the same unnormalized bytes.

Each login runs PBKDF2 on the reactor that owns the connection (about 4096
SHA-256 HMAC rounds for the usual iteration count). TLS mode uses one worker.

## MySQL: caching_sha2_password

- The greeting advertises `CLIENT_SSL` and `caching_sha2_password` with a
  fresh 20-byte nonce from the system CSPRNG.
- After an SSLRequest the connection switches to TLS 1.3 with the same
  certificate and key as PostgreSQL.
- A cache miss requests full authentication (`0x01 0x04`), and the password
  arrives inside TLS. A plain-TCP cache miss is refused with error 1045
  (`full authentication requires TLS`); RAMSQL has no RSA key exchange.
- After a successful full authentication RAMSQL keeps SHA256(SHA256(password))
  for that user. Later logins can then use the scramble alone
  (`XOR(SHA256(pw), SHA256(SHA256(SHA256(pw)) || nonce))`, answered with
  `0x01 0x03`), over TLS or plain TCP, as MySQL does.
- The cache has one fixed entry per catalog object slot, allocated with the
  server (no heap), and is emptied on restart. Each entry is tied to the
  user's verifier (StoredKey) and the catalog's role generation: a changed
  password or any role change never fast-authenticates. A login whose role no longer exists or
  lost LOGIN removes the user's entry, so the next plain-TCP login needs TLS
  again.
- A client that asks for `mysql_native_password` gets an AuthSwitchRequest
  to `caching_sha2_password`.
- COM_CHANGE_USER is a full login over the open connection: the server sends
  a new nonce, and a refused login closes the connection.
- Use the client's verified TLS mode (`ssl={"ca": ...}` in PyMySQL,
  `ssl_ca` with `ssl_verify_cert` in mysql-connector). PyMySQL 1.2 otherwise
  upgrades to TLS without verifying the certificate when the server offers
  it.

## TDS

- PRELOGIN answers `ENCRYPT_ON` (client ON or REQ) or `ENCRYPT_REQ`
  (client OFF), so the whole session is encrypted, including after a
  "login only" request. The TLS handshake travels in PRELOGIN (0x12) packets
  as [MS-TDS] describes; then TLS records go directly on the socket.
- A client that cannot encrypt (`ENCRYPT_NOT_SUP`) receives `ENCRYPT_REQ`
  and the connection closes before LOGIN7, so no password is sent.
- TDS 8 strict: a connection that starts with a TLS ClientHello is TLS
  from the first byte; ALPN `tds/8.0` is offered. PRELOGIN and LOGIN7 then
  run inside TLS.
- LOGIN7 passwords are de-obfuscated (XOR 0xA5, swap nibbles), converted from
  UTF-16 and verified as above. Failures return error 18456 and close.
  Integrated (SSPI) and federated authentication remain unavailable: a
  LOGIN7 with integrated security or a FEDAUTH feature is refused (18456).
- LOGIN7's `fExtension` flag only announces a FeatureExt block (Microsoft's
  drivers always send one, e.g. UTF-8 support and session recovery). RAMSQL
  reads it bounds-checked and acknowledges only what it provides; a feature
  that FEATUREEXTACK does not name is off.
- What a session can do after its login (RPC procedures, bulk load, types,
  Attention, limits): [the TDS module](modules/zpm-db/tds.md#what-a-session-can-do).
- Packet size follows SQL Server: 0 selects 4096 and other requests are
  clamped to 512..32767; the chosen size is reported in a packet-size
  ENVCHANGE.

## Certificates and clients

The TLS stream is TLS 1.3 only, with one P-256 ECDSA leaf certificate
(`ecdsa_secp256r1_sha256`), X25519 or P-256 (secp256r1) ECDHE key exchange
(X25519 preferred; P-256 for clients that offer only NIST groups, such as
Windows Server 2025 and other FIPS-configured systems) and
TLS_AES_128_GCM_SHA256. A client that lists X25519 or P-256 but sends a key
share only for another group (OpenSSL `-groups P-384:P-256`) gets a
HelloRetryRequest for X25519, else P-256; a client that lists neither is
refused before any password is sent.
RSA and Ed25519 keys are not supported. Tested clients
(`tools/test_auth_mysql_tds.py`):

| Client | Mode | Result |
| --- | --- | --- |
| PyMySQL 1.2 | verified TLS 1.3, full and fast authentication | works |
| mysql-connector-python 26.10 (pure) | verified TLS 1.3, `caching_sha2_password` and `mysql_native_password` (switched) | authentication works. From 0.5.2 the suite runs its post-login `SET NAMES ... COLLATE` and `SET @@session.autocommit` as sent, and `COM_CHANGE_USER` |
| python-tds 1.17 | TLS in PRELOGIN | python-tds pins TLS 1.2 (`pytds.tls.create_context`); with a TLS 1.3 context it works. Its own host check reads DNS SANs only |
| Python `ssl` + python-tds | TDS 8 strict, ALPN `tds/8.0` | works |
| Microsoft ODBC Driver 18 (pyodbc 5.5) | `Encrypt=strict` with `ServerCertificate` pinned; `Encrypt=yes`, `optional` and `no` (still fully encrypted) with `TrustServerCertificate`; packet sizes 512 and 32767 | all modes work on Windows 11, Windows Server 2025 (which offers only NIST key-exchange groups, so P-256 ECDHE) and Ubuntu x64/arm64 (CI run 48269040646). Wrong passwords, empty passwords, unknown users and integrated logins are refused. CI requires the driver on Linux and Windows (`--require-odbc`); TDS 7.x modes are reported per platform |

Microsoft documents TLS 1.3 for its drivers only with TDS 8 strict
encryption (`Encrypt=strict`), and RAMSQL offers no TLS 1.2. In practice
ODBC Driver 18 negotiates TLS 1.3 for TDS 7.4 encryption too on every
platform tested; a client that offers only TLS 1.2 should use `Encrypt=strict`. The suite trusts the test
certificate with `TrustServerCertificate` there because the test CA is not in
the operating system store; in strict mode the driver verifies the pinned
certificate itself. Schannel accepts P-256 ECDSA certificates; it does not
accept Ed25519 server certificates, which RAMSQL does not use.

Logging in is the scope here. Past login, the SQL Server listener speaks
RAMSQL's SQL with a few T-SQL forms: ODBC applications that rely on T-SQL
types (`nvarchar`, `datetime`), `N'...'` literals, `@@VERSION`,
`sp_prepexec` parameters or the catalog procedures (`sp_tables`) do not run
unchanged yet.

## Role passwords set in SQL

With role binding (`--auth-credentials-file`, or `--auth-catalog-role` with
`--auth-verifier-file`) logins on all three protocols also use the passwords
that `CREATE ROLE ... PASSWORD` and `ALTER ROLE ... PASSWORD` store in
`pg_authid.rolpassword`. No extra option is needed, and none allows a login
without a password:

- A role whose `rolpassword` is a SCRAM-SHA-256 secret logs in with that
  password only. A credentials-file entry for the same role no longer
  applies.
- A role without a SQL-set password keeps the configured credentials. The
  bootstrap superuser (`ramsql`, or the `--auth-user` of a verifier file)
  is always in this group, so it can still log in to set passwords.
- Any other role cannot log in: a role created with `LOGIN` but no password
  and no credentials entry is refused like a wrong password.
- An `md5` `rolpassword` (`password_encryption = md5`) is refused on every
  protocol, as PostgreSQL's `scram-sha-256` method refuses it. Set the
  password again with `password_encryption = scram-sha-256` (the default).
- `VALID UNTIL` in the past fails like a wrong password. `'infinity'` never
  expires. A finite `VALID UNTIL` counts as expired if the platform has no
  wall clock.
- Changes take effect at the next login, without a restart, and survive a
  restart with the WAL. In a database cluster (`--database-cluster`) roles
  belong to the whole cluster: see [roles in a database cluster](#roles-in-a-database-cluster).
- A PostgreSQL SCRAM challenge carries the salt and iteration count of the
  password it checks. SQL-set secrets use PostgreSQL's 16-byte salt and 4096
  rounds; unknown users get the credentials' stand-in, whose profile is the
  credentials file's. When the two profiles differ, a client can tell a role
  with a SQL-set password from an unknown name (PostgreSQL reveals the same
  for roles with non-default iteration counts).

After the password, every protocol applies PostgreSQL's login checks to the
role:

| Check | PostgreSQL | MySQL | TDS |
| --- | --- | --- | --- |
| No such role, wrong or expired password, md5 secret | `28P01` password authentication failed | 1045 | 18456 |
| `NOLOGIN` | AuthenticationOk, then FATAL `28000` role "x" is not permitted to log in | 3118 (account is locked) | 18470 (login disabled) |
| `CONNECTION LIMIT` reached | AuthenticationOk, then FATAL `53300` too many connections for role "x" | 1203 (`max_user_connections`) | 18456 with the reason |
| No `CONNECT` on the database | FATAL `42501` | 1044 | 4060 |

python-tds stops at once only for 18456 and 18486-18488; it retries a login
refused with 18470 until its login timeout and then raises `TimeoutError`
(the refusal is its cause).

`CONNECTION LIMIT` counts the role's open sessions on every listener;
superusers are exempt, as in PostgreSQL. `ALTER ROLE ... SET` defaults
apply to MySQL and TDS sessions as well, below what a PostgreSQL startup
packet sets.

The MySQL fast-authentication cache is keyed by the catalog's role
generation, which changes with any committed role, membership or role
setting change. After `ALTER ROLE ... PASSWORD`, a rename, `DROP ROLE` or
`NOLOGIN`, cached entries no longer match: the next login needs full
authentication over TLS. The generation restarts with the server, and so
does the cache.

## Roles in a database cluster

`--database-cluster` (PostgreSQL only) accepts the same role binding:
`--auth-credentials-file`, or `--auth-catalog-role` with `--auth-user` and
`--auth-verifier-file`, on an existing cluster (not with `--create-data`).
As in PostgreSQL, roles belong to the cluster: `CREATE ROLE`, `ALTER ROLE`,
memberships and passwords count in every database, whichever one the
statement ran in. Table grants and policies belong to their database.

- The startup user must be a role of the cluster. Its SQL-set SCRAM
  password, or else the credentials (file or verifier), is checked once,
  during SCRAM. An unknown user fails with `28P01` after the same work as a
  wrong password (the credentials' stand-in salt and rounds).
- After the password, the database's `ALLOW_CONNECTIONS` (`55000`) and
  `CONNECTION LIMIT` (`53300`; superusers are exempt), the role's `NOLOGIN`
  (`28000`) and `CONNECTION LIMIT` (`53300`; its sessions in every
  database) and `CONNECT` on that database (`42501`) are checked. The
  session then runs as the role: grants and row security apply.
- A database that does not exist answers `3D000` only after a valid
  password from the credentials; SQL-set passwords are read from the
  database a login names, so they cannot authenticate there (`28P01`).
- The credentials are not checked against the catalog at startup: a file
  entry without a role only fails at login.
- `CREATE DATABASE` needs a superuser or `CREATEDB`; `DROP DATABASE` and
  `ALTER DATABASE` need the database's owner or a superuser (`42501`).
- A cluster written by 0.5.0 or older kept roles per database. It opens
  with shared roles when its databases have the same ones. When they differ,
  the server says so at startup and every database keeps its own, with the
  old rules: make the roles equal in each database and restart.
- `--tls-cert-der` and `--tls-key-raw` work in cluster mode (TLS 1.3 with
  SCRAM-SHA-256-PLUS), as for a single database.

SQL-set passwords are hashed in the server from the plaintext of the
statement (or stored as written when the statement gives a SCRAM secret).
Send such statements over TLS, or compute the verifier on the client and
give the `SCRAM-SHA-256$...` string. MySQL and TDS cleartext passwords are
compared byte for byte with the SCRAM secret: printable ASCII passwords
behave as in PostgreSQL; non-ASCII passwords set in SQL are SASLprep-
normalized by the server and match only clients sending the same form.
