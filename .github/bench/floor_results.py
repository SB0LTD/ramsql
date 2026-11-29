"""Transport floor for multi-row results (diagnostic): PostgreSQL vs the
zero-engine floor server (canned, correctly shaped results) vs RAMSQL, with
dbMeter's unchanged JDBC client, s1000000_filter (~1,003 rows) and
s1000000_topn (10 rows), 1 and 8 clients.

During the measured phase, /proc CPU time and context switches of the server
(all its threads/processes) and of the JDBC client are sampled: C = client
CPU per query, S = server CPU per query (user/kernel, microseconds).

usage: python3 floor_results.py --dbmeter DIR --floor BIN --ramsql label=BIN[:args] ...
         --trials N --duration 20s --out DIR
"""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import time

import pk_ab
import pk_prof

FLOOR_PORT = 55640
CASES = ('s1000000_filter', 's1000000_topn')
FLOORS = (('floor-spin-w4', ['--strategy', 'spin', '--workers', '4']),
          ('floor-block-w4', ['--strategy', 'block', '--workers', '4']))


class Matrix:
    def __init__(self, a):
        self.a = a
        self.ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=a.out, engine=a.ramsql, trials=1, ramp='1s',
                                              warmup='4s', duration=a.duration, size=1000000))
        self.out = Path(a.out).resolve()
        cfg = self.ab.cfg['ramsql'].read_text().replace(f':{pk_ab.RAMSQL_PORT}/', f':{FLOOR_PORT}/')
        self.floor_cfg = self.out / 'floor.properties'
        self.floor_cfg.write_text(cfg)
        self.rows = []

    def measure(self, label, cfg, case, clients, server_pids):
        name = f'{label}-{case}-{clients}'
        target = self.out / name
        argv = ['java', '-Xms32m', '-Xmx512m', '-jar', str(self.ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                '-c', str(cfg), '--set', f'load.threads={clients}', '--set', 'load.warmup=4s',
                '--set', 'load.duration=' + self.a.duration, '--set', 'load.rampUp=1s', '--node', 'local',
                '--run-id', name, '--out', str(target), '--only', case]
        java = subprocess.Popen(argv, stdout=(self.out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=self.ab.root)
        time.sleep(7)
        pids = server_pids()
        s0, c0, t0 = pk_prof.counters(pids), pk_prof.counters([java.pid]), time.monotonic()
        time.sleep(self.a.window)
        s1, c1, t1 = pk_prof.counters(pids), pk_prof.counters([java.pid]), time.monotonic()
        try:
            java.wait(int(self.a.duration.rstrip('s')) + 90)
        except subprocess.TimeoutExpired:
            java.kill()
            java.wait()
            print(json.dumps(dict(label=label, case=case, clients=clients, error='timeout')), flush=True)
            return
        try:
            j = json.loads((target / 'local.json').read_text())
        except OSError:
            print(json.dumps(dict(label=label, case=case, clients=clients, error='no report')), flush=True)
            return
        sc = j['scenarios'][case]
        qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
        n = qps * (t1 - t0)
        if n <= 0:
            return
        row = dict(label=label, case=case, clients=clients, qps=round(qps), errors=sc['errors'],
                   p50=pk_ab.percentile(sc['latencyMicros'], 50), p99=pk_ab.percentile(sc['latencyMicros'], 99),
                   S_user=round((s1['user'] - s0['user']) * 1e6 / n, 1), S_sys=round((s1['system'] - s0['system']) * 1e6 / n, 1),
                   C_user=round((c1['user'] - c0['user']) * 1e6 / n, 1), C_sys=round((c1['system'] - c0['system']) * 1e6 / n, 1),
                   S_vcsw=round((s1['vol'] - s0['vol']) / n, 3), C_vcsw=round((c1['vol'] - c0['vol']) / n, 3))
        print(json.dumps(row), flush=True)
        self.rows.append(row)
        (self.out / 'results.json').write_text(json.dumps(self.rows, indent=1))

    def run(self):
        for trial in range(self.a.trials):
            self.ab.postgres(True)
            try:
                for case in CASES:
                    for clients in (1, 8):
                        self.measure('postgres', self.ab.cfg['postgres'], case, clients, lambda: pk_prof.pids_named('postgres'))
            finally:
                self.ab.postgres(False)
            for label, args in FLOORS:
                log = (self.out / 'floor-server.log').open('ab')
                child = subprocess.Popen([self.a.floor, '--port', str(FLOOR_PORT), *args], stdout=log, stderr=subprocess.STDOUT)
                try:
                    pk_ab.wait_port(FLOOR_PORT, child)
                    for case in CASES:
                        for clients in (1, 8):
                            self.measure(label, self.floor_cfg, case, clients, lambda: [child.pid])
                finally:
                    child.kill()
                    child.wait(30)
                    log.close()
            for label in self.ab.engines:
                child, log = self.ab.ramsql(self.ab.engines[label], self.ab.extras[label], all_tables=False)
                try:
                    for case in CASES:
                        for clients in (1, 8):
                            self.measure(label, self.ab.cfg['ramsql'], case, clients, lambda: [child.pid])
                finally:
                    child.terminate()
                    child.wait(30)
                    log.close()
        self.summary()

    def summary(self):
        cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
        model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
        groups = {}
        for r in self.rows:
            groups.setdefault((r['case'], r['clients'], r['label']), []).append(r)
        lines = [f'### Multi-row transport floor on {model} ({len(os.sched_getaffinity(0))} CPUs, kernel {os.uname().release}), '
                 f'{self.a.trials} trial(s), {self.a.duration} measured', '',
                 '| case | clients | config | q/s (median) | vs PG | vs floor-spin | p50/p99 us | C user/sys us | S user/sys us | C+S us |',
                 '|---|---|---|---|---|---|---|---|---|---|']
        for case in CASES:
            for clients in (1, 8):
                med_q = lambda label: statistics.median(r['qps'] for r in groups.get((case, clients, label), [{'qps': 0}]))
                pg, floor = med_q('postgres') or 1, med_q('floor-spin-w4') or 1
                for (c, n, label), rs in sorted(groups.items()):
                    if c != case or n != clients:
                        continue
                    med = lambda k: statistics.median(r[k] for r in rs)
                    q = med('qps')
                    lines.append(f"| {case} | {clients} | {label} | {q:,.0f} | {q / pg:.2f}x | {q / floor:.2f} | {med('p50'):.0f}/{med('p99'):.0f} | "
                                 f"{med('C_user'):.1f}/{med('C_sys'):.1f} | {med('S_user'):.1f}/{med('S_sys'):.1f} | "
                                 f"{med('C_user') + med('C_sys') + med('S_user') + med('S_sys'):.1f} |")
        text = '\n'.join(lines) + '\n'
        (self.out / 'results.md').write_text(text)
        print(text)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as f:
                f.write(text)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--floor', required=True)
    p.add_argument('--ramsql', action='append', default=[])
    p.add_argument('--trials', type=int, default=2)
    p.add_argument('--duration', default='20s')
    p.add_argument('--window', type=float, default=10)
    p.add_argument('--out', required=True)
    Matrix(p.parse_args()).run()
