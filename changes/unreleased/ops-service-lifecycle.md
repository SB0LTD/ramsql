RamSQL now stops gracefully and runs under service managers (OPERATIONS.md "Service lifecycle").

- SIGTERM/SIGINT, Windows Ctrl-C/Ctrl-Break/console close, and Windows service STOP/SHUTDOWN stop new connections, cancel a running statement, end every PostgreSQL session with FATAL 57P01 (open transactions roll back), close the rest after a 5 s grace period, join reactors and the checkpoint worker, close the WAL and exit 0. A second signal exits at once with status 1; recovery is unchanged.
- `--pid-file PATH` (exclusive create, removed at shutdown), a `ramsql: ready to accept connections` stderr line, and systemd `Type=notify` (READY=1, STOPPING=1).
- `ramsql --health [--host H] [--port N] [--timeout-ms N] [--user U]`: credential-free PostgreSQL probe like pg_isready (exit 0/1).
- `ramsql --service [--service-log PATH]` runs under the Windows Service Control Manager (`sc.exe create` documented).
- Example `packaging/systemd/ramsql.service` and `packaging/launchd/com.sb0.ramsql.plist`, included in Linux and macOS archives.
- Signals, console events, the service dispatcher, sd_notify and the bounded TCP client live in ZPM (`process_lifecycle`, `tcp_client`).

CI runs `tools/test_lifecycle.py` (inline, multi-protocol and parallel modes; Windows also installs a temporary service).
