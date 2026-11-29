"""Hosted A/B of dbMeter's original scan/analytics cases (diagnostic, not a qualification).

Same reviewer JDBC client, generators, SQL, data transfer and RAMSQL server
arguments as dbMeter's ci/live_benchmark.py; native PostgreSQL runs from the
same pinned image in the same job. Engines rotate per trial and only one is
active during timing. Bench branches only; never merged.

usage: python3 analytics_ab.py --dbmeter DIR --suite sales-subset \
         --engine r1=/path/ramsql --engine cand=/path/ramsql --engine nolanes=/path/ramsql@--lane-helpers,0 \
         --cases mixed:1,mixed:8 --perquery --trials 2 --ramp 5s --warmup 10s --duration 30s --out DIR
"""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import socket
import statistics
import subprocess
import time

SIZES = (100, 512, 1000, 10000, 100000, 1000000)
TABLES = ('regions', 'stores', 'categories', 'products', 'customers', 'sales')
PG_IMAGE = 'postgres:18.3-bookworm@sha256:80630f83606d8db77d30b3851b16a9f78be2d0d4dda6f7b82a1fdca5ebe3acba'
PG_PORT = 55620
RAMSQL_PORT = 55630
FOLDER = {'size-scaling': 'size-scaling', 'sales-subset': 'sales-agg-subset', 'sales-full': 'sales-agg'}
INTEGRAL = {'sales-full': [0, 0, 0, 0, 0, 6] + [0] * 26}
QUERIES = {'sales-subset': ['s1_region', 's2_category', 's3_top_products', 's4_segment_discount', 's5_high_value_customers', 's6_store_category_mix'],
           'sales-full': ['q1_region_month', 'q2_category_rank', 'q3_top_products', 'q4_segment_discount_rollup', 'q5_high_value_customers', 'q6_store_category_mix']}


def wait_port(port, child=None):
    until = time.monotonic() + 180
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


def percentile(histograms, pct):
    if isinstance(histograms, dict):
        histograms = [histograms]
    buckets, count, lo, hi = {}, 0, None, 0
    for h in histograms:
        count += h['count']
        if h['count']:
            lo = h['min'] if lo is None else min(lo, h['min'])
            hi = max(hi, h['max'])
        for k, v in h['buckets'].items():
            buckets[int(k)] = buckets.get(int(k), 0) + v
    if count == 0:
        return 0
    rank, seen = -(-pct * count // 100), 0
    for index, size in sorted(buckets.items()):
        seen += size
        if seen >= rank:
            low = index if index < 32 else (index % 32 + 32) << (index // 32 - 1)
            high = index if index < 32 else ((index % 32 + 33) << (index // 32 - 1)) - 1
            return max(lo, min(hi, (low + high) // 2))
    return hi


def fresh_seed(original, target):
    with original.open('rb') as source, target.open('wb') as output:
        for line in source:
            if re.fullmatch(rb'DROP TABLE ([a-z_0-9]+);\s*', line):
                continue
            output.write(line)


class AB:
    def __init__(self, a):
        self.a = a
        self.root = Path(a.dbmeter).resolve()
        self.out = Path(a.out).resolve()
        self.out.mkdir(parents=True, exist_ok=True)
        self.work = self.out / 'work'
        self.work.mkdir(exist_ok=True)
        self.folder = self.root / 'examples' / FOLDER[a.suite]
        drv = (self.root / 'drivers/postgresql-42.7.4.jar').as_posix()
        pg_name = 'postgres.properties' if a.suite == 'sales-full' else 'pg.properties'
        self.cfg = {
            'ramsql': overlay(self.folder / 'ramsql.properties', self.work / 'ramsql.properties',
                              {'jdbc.url': f'jdbc:postgresql://127.0.0.1:{RAMSQL_PORT}/ramsql', 'jdbc.user': 'postgres',
                               'jdbc.password': '', 'driver.jar': drv}),
            'postgres': overlay(self.folder / pg_name, self.work / 'postgres.properties',
                                {'jdbc.url': f'jdbc:postgresql://127.0.0.1:{PG_PORT}/postgres', 'jdbc.user': 'postgres',
                                 'jdbc.password': '', 'driver.jar': drv}),
        }
        self.engines = {}
        for spec in a.engine:
            label, rest = spec.split('=', 1)
            binary, _, extra = rest.partition('@')
            self.engines[label] = (binary, [a for a in extra.split(',') if a])
        self.cases = [(c.split(':')[0], int(c.split(':')[1])) for c in a.cases.split(',') if c]
        self.pg_created = False
        self.data_files = []

    def java(self, verb, engine, tail=(), skip_setup=True, log=None):
        argv = ['java', '-Duser.timezone=UTC', '-Xms32m', '-Xmx256m', '-jar', str(self.root / 'build/dbmeter.jar'), verb]
        if skip_setup:
            argv.append('--skip-setup')
        argv += ['-c', str(self.cfg[engine]), *tail]
        with (log or (self.work / f'{verb}-{engine}.log')).open('ab') as f:
            return subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT, cwd=self.root, timeout=7200).returncode

    def pg_exec(self, *argv, stdin=None, stdout=None):
        return subprocess.run(['docker', 'exec', '-i', 'anab-pg', *argv], stdin=stdin, stdout=stdout, check=True)

    def postgres(self, start):
        if start:
            if not self.pg_created:
                # A previous step of the same job leaves its stopped container behind.
                subprocess.run(['docker', 'rm', '-f', 'anab-pg'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(['docker', 'create', '--name', 'anab-pg', '--network', 'host', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust',
                                '-e', f'PGPORT={PG_PORT}', PG_IMAGE, 'postgres', '-c', f'port={PG_PORT}',
                                '-c', 'listen_addresses=127.0.0.1'], check=True, stdout=subprocess.DEVNULL)
                self.pg_created = True
            subprocess.run(['docker', 'start', 'anab-pg'], check=True, stdout=subprocess.DEVNULL)
            wait_port(PG_PORT)
            for _ in range(600):
                if subprocess.run(['docker', 'exec', 'anab-pg', 'pg_isready', '-h', '127.0.0.1', '-p', str(PG_PORT), '-U', 'postgres'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(.1)
        else:
            subprocess.run(['docker', 'stop', '-t', '30', 'anab-pg'], check=True, stdout=subprocess.DEVNULL)

    def export_full(self):
        output = self.work / 'ramsql-full.sql'
        definitions = {'regions': 'id INT PRIMARY KEY,name TEXT NOT NULL', 'stores': 'id INT PRIMARY KEY,region_id INT NOT NULL,name TEXT NOT NULL',
                       'categories': 'id INT PRIMARY KEY,name TEXT NOT NULL', 'products': 'id INT PRIMARY KEY,category_id INT NOT NULL,unit_price_cents INT NOT NULL',
                       'customers': 'id INT PRIMARY KEY,segment TEXT NOT NULL',
                       'sales': 'id BIGINT PRIMARY KEY,product_id INT NOT NULL,store_id INT NOT NULL,customer_id INT NOT NULL,sale_date DATE NOT NULL,quantity INT NOT NULL,discount_pct INT NOT NULL,amount_cents BIGINT NOT NULL'}
        quoted = {'regions': {1}, 'stores': {2}, 'categories': {1}, 'products': set(), 'customers': {1}, 'sales': {4}}
        with output.open('w') as sql:
            for table in TABLES:
                path = self.work / (table + '.csv')
                with path.open('wb') as stream:
                    self.pg_exec('psql', '-U', 'postgres', '-p', str(PG_PORT), '-d', 'postgres', '-q', '-v', 'ON_ERROR_STOP=1', '-c',
                                 f'COPY (SELECT * FROM dbmeter_agg.{table} ORDER BY id) TO STDOUT WITH CSV HEADER', stdout=stream)
                sql.write(f'CREATE TABLE {table} ({definitions[table]});\n')
                batch = []
                with path.open(newline='') as stream:
                    rows = csv.reader(stream)
                    next(rows)
                    for row in rows:
                        values = ["'" + v.replace("'", "''") + "'" if i in quoted[table] else str(int(v)) for i, v in enumerate(row)]
                        batch.append('(' + ','.join(values) + ')')
                        if len(batch) == 50:
                            sql.write(f'INSERT INTO {table} VALUES ' + ','.join(batch) + ';\n')
                            batch.clear()
                    if batch:
                        sql.write(f'INSERT INTO {table} VALUES ' + ','.join(batch) + ';\n')
                path.unlink()
        return output

    def setup(self):
        generator = self.folder / ('gen_expected.py' if self.a.suite == 'sales-full' else 'gen.py')
        subprocess.run(['python3', '-I', str(generator)], check=True, cwd=self.root, stdout=subprocess.DEVNULL)
        self.postgres(True)
        try:
            rc = self.java('check', 'postgres', ['--junit', str(self.work / 'postgres-checks.xml')], skip_setup=False)
            print('postgres setup+checks rc', rc, flush=True)
            if rc:
                raise RuntimeError('original PostgreSQL checks failed')
            if self.a.suite == 'sales-full':
                self.data_files = [self.export_full()]
            elif self.a.suite == 'sales-subset':
                self.data_files = [self.root / 'build/sales-agg-subset/ramsql_load.sql']
            else:
                self.data_files = [self.root / f'build/size-scaling/ramsql_load_t_{n}.sql' for n in SIZES]
        finally:
            self.postgres(False)
        for f in self.data_files:
            prepared = self.work / ('fresh-' + f.name)
            fresh_seed(f, prepared)

    def ramsql(self, label):
        binary, extra = self.engines[label]
        caps = json.loads(subprocess.check_output([binary, '--capabilities'], text=True))
        if self.a.suite == 'size-scaling':
            rows = list(SIZES)
        else:
            rows = [5, 200, 20, 1000, 50000, 1000000 if self.a.suite == 'sales-subset' else 5000000]
        rows += [1] * (caps['tables'] - len(rows))
        versions = [max(2, r * 2) for r in rows]
        if self.a.suite == 'sales-full':
            versions[5] = rows[5] + 65536
        workers = min(8, len(os.sched_getaffinity(0)))
        argv = [binary, '--serve', '--memory', '--insecure-local', '--port', str(RAMSQL_PORT), '--workers', str(workers),
                '--max-clients', '12', '--idle-ms', '300000', '--table-rows', ','.join(map(str, rows)),
                '--table-versions', ','.join(map(str, versions)), '--work-rows', '4096' if self.a.suite == 'size-scaling' else '65536',
                '--result-rows', '2048', *extra]
        if self.a.suite in INTEGRAL:
            argv += ['--table-integral-words', ','.join(map(str, INTEGRAL[self.a.suite] + [0] * (caps['tables'] - 32)))]
        log = (self.out / f'ramsql-{label}-server.log').open('ab')
        child = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        wait_port(RAMSQL_PORT, child)
        t0 = time.monotonic()
        for f in self.data_files:
            prepared = self.work / ('fresh-' + f.name)
            with prepared.open('rb') as stream:
                r = subprocess.run(['docker', 'run', '--rm', '--network', 'host', '-i', '--entrypoint', 'psql', PG_IMAGE,
                                    '-h', '127.0.0.1', '-p', str(RAMSQL_PORT), '-U', 'postgres', '-d', 'ramsql', '-q', '-v', 'ON_ERROR_STOP=1'],
                                   stdin=stream, capture_output=True)
            if r.returncode:
                raise RuntimeError(r.stderr.decode()[-2000:])
        loaded = time.monotonic() - t0
        try:
            rollup = Path(f'/proc/{child.pid}/smaps_rollup').read_text()
            huge = [l.split() for l in rollup.splitlines() if l.startswith(('Rss:', 'AnonHugePages:'))]
            print(f'{label}: ' + ', '.join(f'{k} {v} kB' for k, v, *_ in huge), flush=True)
        except OSError:
            pass
        selected = []
        if self.a.suite == 'size-scaling':
            # The original correctness checks; the capability probes are reported by dbMeter separately.
            selected = ['--only', ','.join(f's{n}_{k}' for n in SIZES for k in ('a_pk', 'b_filter', 'c_topn', 'd_last'))]
        rc = self.java('check', 'ramsql', selected + ['--junit', str(self.work / f'ramsql-{label}-checks.xml')], log=self.out / f'check-{label}.log')
        tail = (self.out / f'check-{label}.log').read_text(errors='replace').strip().splitlines()[-1:]
        print(f'{label}: loaded in {loaded:.1f}s, checks rc={rc} {tail}', flush=True)
        if rc:
            raise RuntimeError(f'{label} failed the original checks')
        return child, log

    def load(self, engine, label, case, clients, trial, only=None, duration=None, warmup=None, ramp=None):
        name = f'{label}-t{trial}-{case}{"-" + only if only else ""}-{clients}'
        target = self.out / 'runs' / name
        tail = ['--set', f'load.threads={clients}', '--set', 'load.warmup=' + (warmup or self.a.warmup),
                '--set', 'load.duration=' + (duration or self.a.duration), '--set', 'load.rampUp=' + (ramp or self.a.ramp),
                '--set', 'run.databaseLabel=' + label, '--node', 'local', '--run-id', name, '--out', str(target)]
        if case != 'mixed':
            tail += ['--only', case]
        elif only:
            tail += ['--only', only]
        (self.out / 'runs').mkdir(exist_ok=True)
        code = self.java('load', engine, tail, log=self.out / 'runs' / (name + '.log'))
        j = json.loads((target / 'local.json').read_text())
        secs = (j['measuredEnd'] - j['measuredStart']) / 1000
        scenarios = j['scenarios']
        count = sum(s['count'] for s in scenarios.values())
        r = dict(label=label, case=f'{case}/{clients}' if not only else f'{only}/{clients}', trial=trial, code=code, count=count,
                 errors=sum(s['errors'] for s in scenarios.values()), qps=count / secs,
                 p50=percentile([s['latencyMicros'] for s in scenarios.values()], 50),
                 p99=percentile([s['latencyMicros'] for s in scenarios.values()], 99),
                 queries={k: dict(qps=s['count'] / secs, mean_us=s['latencyMicros']['sum'] / max(s['count'], 1),
                                  p99=percentile(s['latencyMicros'], 99)) for k, s in scenarios.items()})
        print(json.dumps({k: v for k, v in r.items() if k != 'queries'}), flush=True)
        return r

    def run_engine(self, label, trial):
        out = []
        if label == 'postgres':
            self.postgres(True)
            try:
                out += [self.load('postgres', label, c, n, trial) for c, n in self.cases]
            finally:
                self.postgres(False)
            return out
        child, log = self.ramsql(label)
        try:
            out += [self.load('ramsql', label, c, n, trial) for c, n in self.cases]
            if self.a.perquery and trial == 1 and self.a.suite in QUERIES:
                for q in QUERIES[self.a.suite]:
                    out.append(self.load('ramsql', label, 'mixed', 1, trial, only=q, duration=self.a.perquery_duration, warmup='3s', ramp='0s'))
        finally:
            child.terminate()
            child.wait(60)
            log.close()
        return out

    def run(self):
        self.setup()
        labels = list(self.engines) + (['postgres'] if not self.a.no_postgres else [])
        results = []
        for trial in range(1, self.a.trials + 1):
            order = labels[(trial - 1) % len(labels):] + labels[:(trial - 1) % len(labels)]
            for label in order:
                results += self.run_engine(label, trial)
                (self.out / 'results.json').write_text(json.dumps(results, indent=1))
        self.report(results, labels)

    def report(self, results, labels):
        cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
        model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
        first = labels[0]
        lines = [f'### {self.a.suite} on {model} ({len(os.sched_getaffinity(0))} CPUs), {self.a.trials} trials {self.a.ramp}/{self.a.warmup}/{self.a.duration}', '',
                 f'| case | engine | median q/s | min | max | median p99 ms | errors | vs {first} | vs PG |', '|---|---|---|---|---|---|---|---|---|']
        for case in sorted({r['case'] for r in results}, key=lambda c: (c.split('/')[0], int(c.split('/')[1]))):
            med = {}
            for label in labels:
                rs = [r for r in results if r['case'] == case and r['label'] == label]
                if rs:
                    med[label] = statistics.median(r['qps'] for r in rs)
            for label in labels:
                rs = [r for r in results if r['case'] == case and r['label'] == label]
                if not rs:
                    continue
                q = [r['qps'] for r in rs]
                vs_first = f"{med[label] / med[first]:.2f}x" if first in med else '-'
                vs_pg = f"{med[label] / med['postgres']:.1f}x" if 'postgres' in med else '-'
                lines.append(f"| {case} | {label} | {med[label]:,.1f} | {min(q):,.1f} | {max(q):,.1f} | "
                             f"{statistics.median(r['p99'] for r in rs) / 1000:.2f} | {sum(r['errors'] for r in rs)} | {vs_first} | {vs_pg} |")
        text = '\n'.join(lines) + '\n'
        (self.out / 'summary.md').write_text(text)
        print(text)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as f:
                f.write(text + '\n')


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--suite', required=True, choices=sorted(FOLDER))
    p.add_argument('--engine', action='append', required=True)
    p.add_argument('--cases', required=True)
    p.add_argument('--perquery', action='store_true')
    p.add_argument('--perquery-duration', default='10s')
    p.add_argument('--no-postgres', action='store_true')
    p.add_argument('--trials', type=int, default=2)
    p.add_argument('--ramp', default='5s')
    p.add_argument('--warmup', default='10s')
    p.add_argument('--duration', default='30s')
    p.add_argument('--out', required=True)
    AB(p.parse_args()).run()
