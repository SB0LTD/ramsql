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
are installed. Passwords are used as bytes: printable ASCII passwords match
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
  user's verifier (StoredKey) and its credential generation: a changed
  verifier never fast-authenticates. A login whose role no longer exists or
  lost LOGIN removes the user's entry, so the next plain-TCP login needs TLS
  again.
- A client that asks for `mysql_native_password` gets an AuthSwitchRequest
  to `caching_sha2_password`.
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
  Integrated (SSPI) and federated authentication remain unavailable.

## Certificates and clients

The TLS stream is TLS 1.3 only, with one P-256 ECDSA leaf certificate
(`ecdsa_secp256r1_sha256`), X25519 key exchange and TLS_AES_128_GCM_SHA256.
RSA and Ed25519 keys are not supported. Tested clients
(`tools/test_auth_mysql_tds.py`):

| Client | Mode | Result |
| --- | --- | --- |
| PyMySQL 1.2 | verified TLS 1.3, full and fast authentication | works |
| mysql-connector-python 26.10 (pure) | verified TLS 1.3, `caching_sha2_password` and `mysql_native_password` (switched) | authentication works; its post-login `SET NAMES ... COLLATE` and `SET @@session.autocommit` are not parsed by the MySQL dialect, so the suite skips them |
| python-tds 1.17 | TLS in PRELOGIN | python-tds pins TLS 1.2 (`pytds.tls.create_context`); with a TLS 1.3 context it works. Its own host check reads DNS SANs only |
| Python `ssl` + python-tds | TDS 8 strict, ALPN `tds/8.0` | works |

Not tested here: Microsoft ODBC Driver 18 and other Schannel clients.
Microsoft documents TLS 1.3 for its drivers only with TDS 8 strict
encryption (`Encrypt=strict`); their TDS 7.x encryption expects TLS 1.2,
which RAMSQL does not offer. Schannel accepts P-256 ECDSA certificates; it
does not accept Ed25519 server certificates, which RAMSQL does not use.

## Pending

Role passwords stored in the catalog (`CREATE/ALTER ROLE ... PASSWORD`) are
not supported yet; credentials come from the files above and change only on
restart. The verifier source (`scram.Source`) and the fast-authentication
cache's generation are the plug-in points for catalog-stored verifiers and
their per-role change counter.
