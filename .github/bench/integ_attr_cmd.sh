# Runs in a RAMSQL tree with sig-out/bin/ramsql built (ReleaseSafe).
cat > "$RUNNER_TEMP/slow.py" <<'PY'
import sys, time
sys.path.insert(0, 'tools')
import test_server
from test_server import PG, Server
from pathlib import Path
CANDIDATES = {
    'SLOW_CONTROL_QUERY (tools/test_server.py)': test_server.SLOW_CONTROL_QUERY,
    'keyed on two enclosing rows': ("SELECT a.id FROM running_work a WHERE "
                                    "(SELECT COUNT(*) FROM running_work b WHERE "
                                    "(SELECT COUNT(*) FROM running_work c WHERE c.id < a.id + b.id) < 0) > 0"),
    'keyed on two enclosing rows, value column': ("SELECT a.id FROM running_work a WHERE "
                                                  "(SELECT COUNT(*) FROM running_work b WHERE "
                                                  "(SELECT COUNT(*) FROM running_work c WHERE c.value < a.value + b.value) < 0) > 0"),
}
with Server(Path('sig-out/bin/ramsql'), max_clients=2) as server:
    pg = PG(server.raw())
    pg.startup()
    test_server.seed_control_query(pg)
    for name, sql in CANDIDATES.items():
        for _ in range(2):
            started = time.monotonic()
            reply = pg.query(sql)
            tags = b''.join(tag for tag, _ in reply).decode()
            error = next((body[:120] for tag, body in reply if tag == b'E'), b'')
            print('%s: %.2f ms, reply %s %r' % (name, (time.monotonic() - started) * 1000, tags, error), flush=True)
PY
python "$RUNNER_TEMP/slow.py" || echo "timing probe failed"
rc=0
python tools/test_server.py || rc=1
echo "test_server (1 worker) rc=$rc"
exit $rc
