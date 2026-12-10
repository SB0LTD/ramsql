Monitoring (operations gate): structured event lines on stderr
(`--log-level error|warning|info|debug`, `--log-format text|json`) for
startup, ready, shutdown_requested, shutdown, authentication, admission
refusals, checkpoints, WAL errors, memory exhaustion, invariant breaches and
panics; `--stats-interval SECONDS` writes the `ramsql_stat_server` counters
periodically. SQL views `ramsql_stat_server` and `ramsql_stat_memory` (ZPM
`activity.Registry` hooks). A graceful shutdown (SIGTERM, Ctrl-Break, service
stop) writes `shutdown_requested` and `shutdown reason=<source>`;
`--capabilities` reports the log settings and the lifecycle features.
Tested by `tools/test_monitoring.py` and `tools/test_lifecycle.py`.
