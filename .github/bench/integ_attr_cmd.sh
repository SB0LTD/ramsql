# Runs in a RAMSQL tree with sig-out/bin/ramsql built (ReleaseSafe).
cat > "$RUNNER_TEMP/slow.py" <<'PY'
import sys, time
sys.path.insert(0, 'tools')
import test_server
from test_server import PG, Server
from pathlib import Path
with Server(Path('sig-out/bin/ramsql'), max_clients=2) as server:
    pg = PG(server.raw())
    pg.startup()
    test_server.seed_control_query(pg)
    for _ in range(3):
        started = time.monotonic()
        pg.query(test_server.SLOW_CONTROL_QUERY)
        print('SLOW_CONTROL_QUERY ms %.2f' % ((time.monotonic() - started) * 1000), flush=True)
PY
python "$RUNNER_TEMP/slow.py" || echo "timing probe failed"
rc=0
python tools/test_server.py || rc=1
echo "test_server (1 worker) rc=$rc"
exit $rc
