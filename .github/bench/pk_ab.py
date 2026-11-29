"""Hosted A/B of dbMeter's original PK cases (diagnostic, not a qualification).

Same reviewer JDBC client, SQL, data and RAMSQL server arguments as dbMeter's
live campaign; native PostgreSQL runs in the same pinned Docker image. Engines
rotate per trial and only one is active during timing.

usage: python3 pk_ab.py --dbmeter DIR --size N --engine label=/path/to/ramsql ...
         --trials 3 --ramp 5s --warmup 15s --duration 60s --out DIR
"""
import argparse
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import time

SIZES = (100, 512, 1000, 10000, 100000, 1000000)
PG_IMAGE = 'postgres:18.3-bookworm@sha256:80630f83606d8db77d30b3851b16a9f78be2d0d4dda6f7b82a1fdca5ebe3acba'
PG_PORT = 55620
RAMSQL_PORT = 55630


def wait_port(port, child=None):
    until = time.monotonic() + 120
    while time.monotonic() < until:
        with socket.socket() as c:
            c.settimeout(.2)
            if c.connect_ex(('127.0.0.1', port)) == 0:
                return
        if child is not None and child.poll() is not None:
            raise RuntimeError('server exited')
        time.sleep(.1)
    raise TimeoutError('not ready')


def overlay(original, output, updates):
    lines = []
    for line in original.read_text().splitlines():
        if '=' not in line or line.lstrip().startswith('#'):
            lines.append(line)
            continue
        key, value = line.split('=', 1)
        if key in updates:
            value = updates.pop(key)
        elif key.endswith(('.file', '.expect.csv')):
            value = (original.parent / value).resolve().as_posix()
        lines.append(key + '=' + value)
    lines += [k + '=' + v for k, v in updates.items()]
    output.write_text('\n'.join(lines) + '\n')
    return output


def percentile(h, pct):
    count = h['count']
    rank, seen = -(-pct * count // 100), 0
    for index, size in sorted((int(k), v) for k, v in h['buckets'].items()):
        seen += size
        if seen >= rank:
            low = index if index < 32 else (index % 32 + 32) << (index // 32 - 1)
            high = index if index < 32 else ((index % 32 + 33) << (index // 32 - 1)) - 1
            return max(h['min'], min(h['max'], (low + high) // 2))
    return h['max']


def psql(port, db, stdin):
    return subprocess.run(['docker', 'run', '--rm', '--network', 'host', '-i', '--entrypoint', 'psql', PG_IMAGE,
                           '-h', '127.0.0.1', '-p', str(port), '-U', 'postgres', '-d', db, '-q', '-v', 'ON_ERROR_STOP=1'],
                          input=stdin, capture_output=True)


class AB:
    def __init__(self, a):
        self.a = a
        self.root = Path(a.dbmeter).resolve()
        self.out = Path(a.out).resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        folder = self.root / 'examples/size-scaling'
        drv = (self.root / 'drivers/postgresql-42.7.4.jar').as_posix()
        self.cfg = {
            'ramsql': overlay(folder / 'ramsql.properties', self.out / 'ramsql.properties',
                              {'jdbc.url': f'jdbc:postgresql://127.0.0.1:{RAMSQL_PORT}/ramsql', 'jdbc.user': 'postgres',
                               'jdbc.password': '', 'driver.jar': drv}),
            'postgres': overlay(folder / 'pg.properties', self.out / 'postgres.properties',
                                {'jdbc.url': f'jdbc:postgresql://127.0.0.1:{PG_PORT}/postgres', 'jdbc.user': 'postgres',
                                 'jdbc.password': '', 'driver.jar': drv}),
        }
        self.engines = {e.split('=', 1)[0]: e.split('=', 1)[1].split(':', 1)[0] for e in a.engine}
        self.extras = {e.split('=', 1)[0]: (e.split(':', 1)[1].split() if ':' in e else []) for e in a.engine}
        self.pg_created = False

    def postgres(self, start):
        if start:
            if not self.pg_created:
                subprocess.run(['docker', 'create', '--name', 'pkab-pg', '--network', 'host', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust',
                                '-e', f'PGPORT={PG_PORT}', PG_IMAGE, 'postgres', '-c', f'port={PG_PORT}',
                                '-c', 'listen_addresses=127.0.0.1'], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(['docker', 'start', 'pkab-pg'], check=True, stdout=subprocess.DEVNULL)
            wait_port(PG_PORT)
            for _ in range(600):
                if subprocess.run(['docker', 'exec', 'pkab-pg', 'pg_isready', '-h', '127.0.0.1', '-p', str(PG_PORT), '-U', 'postgres'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(.1)
            if not self.pg_created:
                self.pg_created = True
                schema = (self.root / 'examples/size-scaling/sql/pg_schema.sql').read_bytes()
                r = psql(PG_PORT, 'postgres', schema)
                if r.returncode:
                    raise RuntimeError(r.stderr.decode()[-2000:])
        else:
            subprocess.run(['docker', 'stop', '-t', '30', 'pkab-pg'], check=True, stdout=subprocess.DEVNULL)

    def ramsql(self, binary, extra=(), all_tables=True):
        caps = json.loads(subprocess.check_output([binary, '--capabilities'], text=True))
        sizes = [n for n in SIZES if all_tables or n <= self.a.size]
        rows = sizes + [1] * (caps['tables'] - len(sizes))
        versions = [max(2, r * 2) for r in rows]
        workers = min(8, len(os.sched_getaffinity(0)))
        argv = [binary, '--serve', '--memory', '--insecure-local', '--port', str(RAMSQL_PORT), '--workers', str(workers),
                '--max-clients', '12', '--idle-ms', '300000', '--table-rows', ','.join(map(str, rows)),
                '--table-versions', ','.join(map(str, versions)), '--work-rows', '4096', '--result-rows', '2048', *extra]
        log = (self.out / 'ramsql-server.log').open('ab')
        child = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        wait_port(RAMSQL_PORT, child)
        for n in sizes:
            data = b''.join(line for line in (self.root / f'build/size-scaling/ramsql_load_t_{n}.sql').open('rb')
                            if not line.startswith(b'DROP TABLE'))
            r = psql(RAMSQL_PORT, 'ramsql', data)
            if r.returncode:
                raise RuntimeError(r.stderr.decode()[-2000:])
        return child, log

    def load(self, engine, label, case, clients, trial):
        name = f'{label}-t{trial}-{case}-{clients}'
        target = self.out / name
        argv = ['java', '-Xms32m', '-Xmx256m', '-jar', str(self.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                '-c', str(self.cfg[engine]), '--set', 'run.databaseLabel=' + label, '--set', f'load.threads={clients}',
                '--set', 'load.warmup=' + self.a.warmup, '--set', 'load.duration=' + self.a.duration,
                '--set', 'load.rampUp=' + self.a.ramp, '--node', 'local', '--run-id', name, '--out', str(target), '--only', case]
        with (self.out / (name + '.log')).open('wb') as log:
            code = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, cwd=self.root).returncode
        j = json.loads((target / 'local.json').read_text())
        sc = j['scenarios'][case]
        secs = (j['measuredEnd'] - j['measuredStart']) / 1000
        lat = sc['latencyMicros']
        r = dict(label=label, case=f'{case}/{clients}', trial=trial, code=code, count=sc['count'], errors=sc['errors'],
                 qps=sc['count'] / secs, p50=percentile(lat, 50), p99=percentile(lat, 99), max=lat['max'])
        print(json.dumps(r), flush=True)
        return r

    def run(self):
        cases = [(f's{self.a.size}_pk', c) for c in (1, 8)]
        labels = list(self.engines) + ['postgres']
        results = []
        for trial in range(1, self.a.trials + 1):
            order = labels[(trial - 1) % len(labels):] + labels[:(trial - 1) % len(labels)]
            for label in order:
                if label == 'postgres':
                    self.postgres(True)
                    try:
                        results += [self.load('postgres', label, c, n, trial) for c, n in cases]
                    finally:
                        self.postgres(False)
                else:
                    child, log = self.ramsql(self.engines[label], self.extras[label], all_tables=not self.a.small)
                    try:
                        results += [self.load('ramsql', label, c, n, trial) for c, n in cases]
                    finally:
                        child.terminate()
                        child.wait(30)
                        log.close()
                (self.out / 'results.json').write_text(json.dumps(results, indent=1))
        lines = [f"| case | engine | median q/s | min | max | median p99 us | errors | median vs PG |", '|---|---|---|---|---|---|---|---|']
        for case in sorted({r['case'] for r in results}):
            pg = statistics.median(r['qps'] for r in results if r['case'] == case and r['label'] == 'postgres')
            for label in labels:
                rs = [r for r in results if r['case'] == case and r['label'] == label]
                q = [r['qps'] for r in rs]
                lines.append(f"| {case} | {label} | {statistics.median(q):,.0f} | {min(q):,.0f} | {max(q):,.0f} | "
                             f"{statistics.median(r['p99'] for r in rs)} | {sum(r['errors'] for r in rs)} | "
                             f"{statistics.median(q) / pg:.2f}x |")
        cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
        model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
        text = f"### s{self.a.size}_pk on {model} ({len(os.sched_getaffinity(0))} CPUs), {self.a.trials} trials " \
               f"{self.a.ramp}/{self.a.warmup}/{self.a.duration}\n\n" + '\n'.join(lines) + '\n'
        (self.out / 'summary.md').write_text(text)
        print(text)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as f:
                f.write(text)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--size', type=int, required=True)
    p.add_argument('--engine', action='append', required=True)
    p.add_argument('--trials', type=int, default=3)
    p.add_argument('--ramp', default='5s')
    p.add_argument('--warmup', default='15s')
    p.add_argument('--duration', default='60s')
    p.add_argument('--small', action='store_true', help='load only tables up to --size (diagnostic tuning)')
    p.add_argument('--out', required=True)
    AB(p.parse_args()).run()
