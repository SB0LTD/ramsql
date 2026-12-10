Network deployment (operations gate): `--listen-addresses` binds the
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
