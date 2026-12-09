# Required PostgreSQL TLS

Configure both `--tls-cert-der PATH` and `--tls-key-raw PATH` with the normal SCRAM
verifier options. This selects a TLS-required PostgreSQL loopback listener.
Workers are chosen automatically as on the plaintext listener (`--workers N`
sets them). The acceptor owns each TLS slot until the first decrypted
PostgreSQL startup frame and closes unfinished admission attempts after at
most one second. A worker owns subsequent TLS traffic and the PostgreSQL
session. The certificate is one DER-encoded P-256 server leaf, at most 16 KiB.
The key file contains the matching 32-byte P-256 private scalar. Keep the
scalar file accessible only to the server user. The sample proof generates an
ephemeral CA and instrumented leaf outside the uploaded evidence directory.

## Negotiation

Clients reach TLS 1.3 in either of PostgreSQL's two ways:

- **SSLRequest** (every libpq; `sslnegotiation=postgres`, the default): the
  server answers `S`, then TLS starts. An ALPN offer, if any, must be
  `postgresql`. The listener may decline one GSS encryption request with `N`
  before SSLRequest.
- **Direct** (libpq 17+ `sslnegotiation=direct`): the ClientHello is the first
  byte. ALPN `postgresql` is required, as in PostgreSQL; a ClientHello without
  it gets a `missing_extension` alert, one with another protocol a
  `no_application_protocol` alert.

Plaintext startup, plaintext cancellation, repeated GSS requests and direct
TLS after a GSS refusal are closed without a PostgreSQL byte.
Configure stock clients with `sslmode=verify-full`, the issuing CA,
`gssencmode=disable`, and `channel_binding=require` when supported. The server offers
SCRAM-SHA-256-PLUS using the signature-hash digest of the exact leaf DER served
by TLS. Authenticated TLS clients that disable channel binding can still use
ordinary SCRAM-SHA-256. Clients must verify the configured hostname. Key
exchange is X25519 or P-256 with a HelloRetryRequest for clients that offer a
share for another group first.

## Workers, cache and placement

TLS memory is reserved for the configured connection slots at startup and
charged to the server region ledger. `--capabilities` shows the configured TLS
policy, TLS bytes per slot and the chosen workers. Under overload the server
closes new sockets without sending plaintext. Encrypted cancellation requires
a free slot and is processed by the acceptor independently of SQL worker
availability. When a TLS session has closed and its worker is releasing the
slot, the acceptor can wait one poll interval for that release.

The shared read cache (`--read-cache-bytes`) serves TLS sessions as it does
plaintext ones (only sessions eligible for detached reads use it). With
`--reactor-cpu-locality` (Linux) an idle TLS session (no buffered ciphertext,
plaintext or output) moves to the reactor of its receive CPU like a
plaintext session; its TLS slot stays in place. Cluster mode
(`--database-cluster`, one worker) accepts TLS with per-database role logins.
MySQL and TDS listeners
(`--mysql-port`, `--mssql-port`, `--protocol mysql|mssql`) share the
certificate, key and slots and negotiate TLS in-band; see
[MySQL and TDS password logins](MYSQL_TDS_AUTHENTICATION.md).

## Qualification

`tools/test_postgres_tls.py` runs on Linux x64 and arm64, macOS and Windows
Server, in native CI and on the exact release archive's binary (its report
is part of the release evidence), with two and four workers: stock `psql` and
libpq (verify-full, SCRAM-SHA-256-PLUS, COPY both ways, prepared statements,
encrypted cancellation of blocked and CPU-bound statements), libpq direct TLS,
ALPN refusals, an OpenSSL client KeyUpdate, slot saturation and retirement,
durable reopen, automatic workers, the read cache and (Linux) a TLS locality
handoff.

## Limits

TLS 1.3 only, one P-256 ECDSA certificate (no chain, RSA or Ed25519), cipher
TLS_AES_128_GCM_SHA256, no client certificates, no session resumption or
0-RTT. The listener binds loopback addresses. `--flow-map-fd` (kernel flow
steering of plaintext packets) cannot apply to encrypted traffic and is
refused with TLS. Offline commands (`--backup-to`, `--bootstrap-checkpoint`)
open no listener and refuse TLS options.

With both TLS options omitted, the existing PostgreSQL negotiation and plaintext
policy apply.
