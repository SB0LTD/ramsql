"""Transport floor matrix (diagnostic): PostgreSQL vs zero-engine floor server
per I/O strategy vs RAMSQL, dbMeter's unchanged JDBC client, s100000_pk.

For each config: start the server, run a dbMeter load (1 s ramp, 4 s warmup,
DURATION measured), and during the measured phase sample /proc CPU time and
context switches of the server (all threads/processes) and of the JDBC
client. C = client CPU per query, S = server CPU per query.

usage: python3 floor_matrix.py --dbmeter DIR --floor BIN --ramsql label=BIN[:args] ...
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


def floor_configs():
    rows = []
    for strategy in ('block', 'spin', 'spec', 'affine', 'uring', 'uspin'):
        rows.append((f'floor-{strategy}-w4', ['--strategy', strategy, '--workers', '4'], (1, 8)))
    for strategy in ('block', 'spin', 'spec', 'affine', 'uring', 'uspin'):
        for workers in (1, 2):
            rows.append((f'floor-{strategy}-w{workers}', ['--strategy', strategy, '--workers', str(workers)], (8,)))
    rows.append(('floor-block-inf-w4', ['--strategy', 'block', '--workers', '4', '--poll-timeout-ms', '-1'], (1, 8)))
    rows.append(('floor-affine-w8', ['--strategy', 'affine', '--workers', '8'], (8,)))
    return rows


class Matrix:
    def __init__(self, a):
        self.a = a
        self.ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=a.out, engine=a.ramsql, trials=1, ramp='1s',
                                              warmup='4s', duration=a.duration, size=100000))
        self.out = Path(a.out).resolve()
        cfg = self.ab.cfg['ramsql'].read_text().replace(f':{pk_ab.RAMSQL_PORT}/', f':{FLOOR_PORT}/')
        self.floor_cfg = self.out / 'floor.properties'
        self.floor_cfg.write_text(cfg)
        self.rows = []

    def measure(self, label, cfg, clients, server_pids, server_child=None):
        name = f'{label}-{clients}'
        target = self.out / name
        argv = ['java', '-Xms32m', '-Xmx256m', '-jar', str(self.ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                '-c', str(cfg), '--set', f'load.threads={clients}', '--set', 'load.warmup=4s',
                '--set', 'load.duration=' + self.a.duration, '--set', 'load.rampUp=1s', '--node', 'local',
                '--run-id', name, '--out', str(target), '--only', 's100000_pk']
        java = subprocess.Popen(argv, stdout=(self.out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=self.ab.root)
        time.sleep(7)
        pids = server_pids()
        s0, c0, t0 = pk_prof.counters(pids), pk_prof.counters([java.pid]), time.monotonic()
        time.sleep(self.a.window)
        s1, c1, t1 = pk_prof.counters(pids), pk_prof.counters([java.pid]), time.monotonic()
        try:
            java.wait(int(self.a.duration.rstrip('s')) + 60)
        except subprocess.TimeoutExpired:
            java.kill()
            java.wait()
            print(json.dumps(dict(label=label, clients=clients, error='timeout')), flush=True)
            return
        try:
            j = json.loads((target / 'local.json').read_text())
        except OSError:
            print(json.dumps(dict(label=label, clients=clients, error='no report')), flush=True)
            return
        sc = j['scenarios']['s100000_pk']
        qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
        n = qps * (t1 - t0)
        if n <= 0:
            return
        row = dict(label=label, clients=clients, qps=round(qps), errors=sc['errors'],
                   p50=pk_ab.percentile(sc['latencyMicros'], 50), p99=pk_ab.percentile(sc['latencyMicros'], 99),
                   S_user=round((s1['user'] - s0['user']) * 1e6 / n, 2), S_sys=round((s1['system'] - s0['system']) * 1e6 / n, 2),
                   C_user=round((c1['user'] - c0['user']) * 1e6 / n, 2), C_sys=round((c1['system'] - c0['system']) * 1e6 / n, 2),
                   S_vcsw=round((s1['vol'] - s0['vol']) / n, 3), S_ivcsw=round((s1['invol'] - s0['invol']) / n, 3),
                   C_vcsw=round((c1['vol'] - c0['vol']) / n, 3), C_ivcsw=round((c1['invol'] - c0['invol']) / n, 3))
        print(json.dumps(row), flush=True)
        self.rows.append(row)
        (self.out / 'matrix.json').write_text(json.dumps(self.rows, indent=1))

    def run(self):
        for trial in range(self.a.trials):
            # PostgreSQL
            self.ab.postgres(True)
            try:
                for clients in (1, 8):
                    self.measure('postgres', self.ab.cfg['postgres'], clients, lambda: pk_prof.pids_named('postgres'))
            finally:
                self.ab.postgres(False)
            # Floor server per strategy
            for label, args, client_counts in floor_configs():
                for clients in client_counts:
                    log = (self.out / 'floor-server.log').open('ab')
                    child = subprocess.Popen([self.a.floor, '--port', str(FLOOR_PORT), *args], stdout=log, stderr=subprocess.STDOUT)
                    try:
                        pk_ab.wait_port(FLOOR_PORT, child)
                        self.measure(label, self.floor_cfg, clients, lambda: [child.pid])
                    finally:
                        child.kill()
                        child.wait(30)
                        log.close()
            # RAMSQL per strategy (its reactor options)
            for label in self.ab.engines:
                child, log = self.ab.ramsql(self.ab.engines[label], self.ab.extras[label], all_tables=False)
                try:
                    for clients in (1, 8):
                        self.measure(label, self.ab.cfg['ramsql'], clients, lambda: [child.pid])
                finally:
                    child.terminate()
                    child.wait(30)
                    log.close()
        self.summary()

    def summary(self):
        cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
        model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
        kernel = os.uname().release
        groups = {}
        for r in self.rows:
            groups.setdefault((r['label'], r['clients']), []).append(r)
        pg = {c: statistics.median(r['qps'] for r in groups.get(('postgres', c), [{'qps': 1}])) for c in (1, 8)}
        lines = [f'### Transport floor on {model} ({len(os.sched_getaffinity(0))} CPUs, kernel {kernel}), '
                 f'{self.a.trials} trial(s), {self.a.duration} measured', '',
                 '| config | clients | q/s (median) | vs PG | p99 us | C user/sys us | S user/sys us | C+S us | S vcsw/ivcsw |',
                 '|---|---|---|---|---|---|---|---|---|']
        for (label, clients), rs in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            med = lambda k: statistics.median(r[k] for r in rs)
            q = med('qps')
            lines.append(f"| {label} | {clients} | {q:,.0f} | {q / pg[clients]:.2f}x | {med('p99'):.0f} | "
                         f"{med('C_user'):.2f}/{med('C_sys'):.2f} | {med('S_user'):.2f}/{med('S_sys'):.2f} | "
                         f"{med('C_user') + med('C_sys') + med('S_user') + med('S_sys'):.2f} | "
                         f"{med('S_vcsw'):.2f}/{med('S_ivcsw'):.2f} |")
        text = '\n'.join(lines) + '\n'
        (self.out / 'matrix.md').write_text(text)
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
