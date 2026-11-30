"""Hosted measurement of the integrated candidate on dbMeter's 16 timed cases
(diagnostic, not a qualification; bench branches only, never merged).

Same reviewer JDBC client, generators, SQL, data transfer and RAMSQL server
arguments as dbMeter's ci/live_benchmark.py; native PostgreSQL runs from the
same pinned image in the same job. Engines rotate per trial and only one is
active during timing. During the measured phase the /proc CPU time of the
server (all threads/processes) and of the JDBC client is sampled.

Derived from the lanes' .github/bench/analytics_ab.py and pk_prof.py.

usage: python3 integ_ab.py --dbmeter DIR --suite size-scaling --part 100000 \
         --engine cand=/path/ramsql --trials 3 --ramp 5s --warmup 15s --duration 60s --out DIR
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
TCK = os.sysconf('SC_CLK_TCK')


def seconds(text):
    return int(text.rstrip('s'))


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


def pids_named(name):
    out = []
    for entry in os.listdir('/proc'):
        if entry.isdigit():
            try:
                if open(f'/proc/{entry}/comm').read().strip() == name:
                    out.append(int(entry))
            except OSError:
                pass
    return out


def switches(pids):
    """Voluntary and involuntary context switches of every thread of the given processes."""
    voluntary = involuntary = 0
    for pid in pids:
        try:
            tasks = os.listdir(f'/proc/{pid}/task')
        except OSError:
            continue
        for tid in tasks:
            try:
                for line in open(f'/proc/{pid}/task/{tid}/status'):
                    if line.startswith('voluntary_ctxt_switches:'):
                        voluntary += int(line.split()[1])
                    elif line.startswith('nonvoluntary_ctxt_switches:'):
                        involuntary += int(line.split()[1])
            except OSError:
                continue
    return voluntary, involuntary


def cpu_seconds(pids):
    """User and system CPU seconds, and minor plus major page faults, of every thread of the given processes."""
    user = system = faults = 0
    for pid in pids:
        try:
            tasks = os.listdir(f'/proc/{pid}/task')
        except OSError:
            continue
        for tid in tasks:
            try:
                fields = open(f'/proc/{pid}/task/{tid}/stat').read().rsplit(')', 1)[1].split()
            except OSError:
                continue
            user += int(fields[11])
            system += int(fields[12])
            faults += int(fields[7]) + int(fields[9])
    return user / TCK, system / TCK, faults


def cpu_model():
    cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
    return next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')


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
            self.engines[label] = (binary, [x for x in extra.split(',') if x])
        if a.suite == 'size-scaling':
            # dbMeter's order for one size partition (ci/live_benchmark.py cases()).
            self.cases = [(f's{a.part}_{kind}', clients) for kind in ('pk', 'filter', 'topn') for clients in (1, 8)]
        else:
            self.cases = [('mixed', 1), ('mixed', 8)]
        if a.cases:
            wanted = set(a.cases.split(','))
            self.cases = [(case, clients) for case, clients in self.cases if f'{case}/{clients}' in wanted]
            if not self.cases:
                raise SystemExit(f'--cases {a.cases} names no case of this suite')
        self.pg_created = False
        self.data_files = []
        self.model = cpu_model()
        self.cpus = len(os.sched_getaffinity(0))

    def java_argv(self, verb, engine, tail=(), skip_setup=True):
        argv = ['java', '-Duser.timezone=UTC', '-Xms32m', '-Xmx256m', '-jar', str(self.root / 'build/dbmeter.jar'), verb]
        if skip_setup:
            argv.append('--skip-setup')
        return argv + ['-c', str(self.cfg[engine]), *tail]

    def java(self, verb, engine, tail=(), skip_setup=True, log=None):
        with (log or (self.work / f'{verb}-{engine}.log')).open('ab') as f:
            return subprocess.run(self.java_argv(verb, engine, tail, skip_setup), stdout=f, stderr=subprocess.STDOUT,
                                  cwd=self.root, timeout=7200).returncode

    def pg_exec(self, *argv, stdin=None, stdout=None):
        return subprocess.run(['docker', 'exec', '-i', 'integ-pg', *argv], stdin=stdin, stdout=stdout, check=True)

    def postgres(self, start):
        if start:
            if not self.pg_created:
                subprocess.run(['docker', 'rm', '-f', 'integ-pg'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(['docker', 'create', '--name', 'integ-pg', '--network', 'host', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust',
                                '-e', f'PGPORT={PG_PORT}', PG_IMAGE, 'postgres', '-c', f'port={PG_PORT}',
                                '-c', 'listen_addresses=127.0.0.1'], check=True, stdout=subprocess.DEVNULL)
                self.pg_created = True
            subprocess.run(['docker', 'start', 'integ-pg'], check=True, stdout=subprocess.DEVNULL)
            wait_port(PG_PORT)
            for _ in range(600):
                if subprocess.run(['docker', 'exec', 'integ-pg', 'pg_isready', '-h', '127.0.0.1', '-p', str(PG_PORT), '-U', 'postgres'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(.1)
        else:
            subprocess.run(['docker', 'stop', '-t', '30', 'integ-pg'], check=True, stdout=subprocess.DEVNULL)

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
            fresh_seed(f, self.work / ('fresh-' + f.name))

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
        workers = min(8, self.cpus)
        argv = [binary, '--serve', '--memory', '--insecure-local', '--port', str(RAMSQL_PORT), '--workers', str(workers),
                '--max-clients', '12', '--idle-ms', '300000', '--table-rows', ','.join(map(str, rows)),
                '--table-versions', ','.join(map(str, versions)), '--work-rows', '4096' if self.a.suite == 'size-scaling' else '65536',
                '--result-rows', '2048']
        if self.a.suite in INTEGRAL:
            argv += ['--table-integral-words', ','.join(map(str, INTEGRAL[self.a.suite] + [0] * (caps['tables'] - 32)))]
        argv += extra
        (self.out / f'ramsql-{label}-arguments.txt').write_text(' '.join(argv[1:]) + '\n')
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
        memory = ''
        try:
            rollup = Path(f'/proc/{child.pid}/smaps_rollup').read_text()
            memory = ', '.join(f'{l.split()[0]} {l.split()[1]} kB' for l in rollup.splitlines() if l.startswith(('Rss:', 'AnonHugePages:')))
        except OSError:
            pass
        selected = []
        if self.a.suite == 'size-scaling':
            # The original correctness checks; the capability probes are reported by dbMeter separately.
            selected = ['--only', ','.join(f's{n}_{k}' for n in SIZES for k in ('a_pk', 'b_filter', 'c_topn', 'd_last'))]
        rc = self.java('check', 'ramsql', selected + ['--junit', str(self.work / f'ramsql-{label}-checks.xml')], log=self.out / f'check-{label}.log')
        tail = (self.out / f'check-{label}.log').read_text(errors='replace').strip().splitlines()[-1:]
        print(f'{label}: loaded in {loaded:.1f}s, {memory}, checks rc={rc} {tail}', flush=True)
        if rc:
            raise RuntimeError(f'{label} failed the original checks')
        return child, log

    def load(self, engine, label, case, clients, trial, server_pids, only=None, duration=None, warmup=None, ramp=None):
        name = f'{label}-t{trial}-{case}{"-" + only if only else ""}-{clients}'
        target = self.out / 'runs' / name
        ramp, warmup, duration = ramp or self.a.ramp, warmup or self.a.warmup, duration or self.a.duration
        tail = ['--set', f'load.threads={clients}', '--set', 'load.warmup=' + warmup,
                '--set', 'load.duration=' + duration, '--set', 'load.rampUp=' + ramp,
                '--set', 'run.databaseLabel=' + label, '--node', 'local', '--run-id', name, '--out', str(target)]
        if case != 'mixed':
            tail += ['--only', case]
        elif only:
            tail += ['--only', only]
        (self.out / 'runs').mkdir(exist_ok=True)
        lead, span = seconds(ramp) + seconds(warmup), seconds(duration)
        margin = 3 if span >= 20 else 1
        with (self.out / 'runs' / (name + '.log')).open('ab') as log:
            started = time.monotonic()
            java = subprocess.Popen(self.java_argv('load', engine, tail), stdout=log, stderr=subprocess.STDOUT, cwd=self.root)
            window = None
            try:
                java.wait(lead + margin)
            except subprocess.TimeoutExpired:
                pids = server_pids()
                s0, c0, w0, e0 = cpu_seconds(pids), cpu_seconds([java.pid]), time.monotonic(), time.time()
                sw0, cw0 = switches(pids), switches([java.pid])
                try:
                    java.wait(max(.1, started + lead + span - margin - time.monotonic()))
                except subprocess.TimeoutExpired:
                    s1, c1, w1, e1 = cpu_seconds(pids), cpu_seconds([java.pid]), time.monotonic(), time.time()
                    sw1, cw1 = switches(pids), switches([java.pid])
                    window = (s0, c0, w0, e0, s1, c1, w1, e1)
            code = java.wait(7200)
        j = json.loads((target / 'local.json').read_text())
        secs = (j['measuredEnd'] - j['measuredStart']) / 1000
        scenarios = j['scenarios']
        count = sum(s['count'] for s in scenarios.values())
        r = dict(label=label, case=f'{case}/{clients}' if not only else f'{only}/{clients}', trial=trial, code=code, count=count,
                 errors=sum(s['errors'] for s in scenarios.values()), qps=count / secs,
                 p50=percentile([s['latencyMicros'] for s in scenarios.values()], 50),
                 p99=percentile([s['latencyMicros'] for s in scenarios.values()], 99),
                 max_us=max(s['latencyMicros'].get('max', 0) for s in scenarios.values()))
        if window and count:
            s0, c0, w0, e0, s1, c1, w1, e1 = window
            n = r['qps'] * (w1 - w0)
            inside = j['measuredStart'] / 1000 <= e0 and e1 <= j['measuredEnd'] / 1000
            r.update(cpu_window_inside=inside, cpu_window_s=round(w1 - w0, 2),
                     S_user=round((s1[0] - s0[0]) * 1e6 / n, 2), S_sys=round((s1[1] - s0[1]) * 1e6 / n, 2),
                     C_user=round((c1[0] - c0[0]) * 1e6 / n, 2), C_sys=round((c1[1] - c0[1]) * 1e6 / n, 2),
                     S_cores=round((s1[0] - s0[0] + s1[1] - s0[1]) / (w1 - w0), 2),
                     C_cores=round((c1[0] - c0[0] + c1[1] - c0[1]) / (w1 - w0), 2),
                     S_faults=s1[2] - s0[2], S_faults_per_query=round((s1[2] - s0[2]) / n, 5),
                     S_voluntary_per_query=round((sw1[0] - sw0[0]) / n, 4), S_involuntary_per_query=round((sw1[1] - sw0[1]) / n, 4),
                     C_voluntary_per_query=round((cw1[0] - cw0[0]) / n, 4), C_involuntary_per_query=round((cw1[1] - cw0[1]) / n, 4))
        if only or self.a.suite in QUERIES:
            r['queries'] = {k: dict(qps=s['count'] / secs, mean_us=s['latencyMicros']['sum'] / max(s['count'], 1),
                                    p99=percentile(s['latencyMicros'], 99)) for k, s in scenarios.items()}
        print(json.dumps({k: v for k, v in r.items() if k != 'queries'}), flush=True)
        return r

    def run_engine(self, label, trial):
        out = []
        if label == 'postgres':
            self.postgres(True)
            try:
                out += [self.load('postgres', label, c, n, trial, lambda: pids_named('postgres')) for c, n in self.cases]
            finally:
                self.postgres(False)
            return out
        child, log = self.ramsql(label)
        try:
            out += [self.load('ramsql', label, c, n, trial, lambda: [child.pid]) for c, n in self.cases]
            if self.a.perquery and trial == self.a.trials and self.a.suite in QUERIES:
                for q in QUERIES[self.a.suite]:
                    out.append(self.load('ramsql', label, 'mixed', 1, trial, lambda: [child.pid], only=q,
                                         duration=self.a.perquery_duration, warmup='3s', ramp='0s'))
        finally:
            child.terminate()
            child.wait(60)
            log.close()
        return out

    def save(self, results):
        (self.out / 'results.json').write_text(json.dumps(dict(
            suite=self.a.suite, part=self.a.part, cpu_model=self.model, cpus=self.cpus, kernel=os.uname().release,
            policy=dict(trials=self.a.trials, ramp=self.a.ramp, warmup=self.a.warmup, duration=self.a.duration),
            revision=os.environ.get('CANDIDATE_REVISION', ''), run_id=os.environ.get('GITHUB_RUN_ID', ''),
            job=os.environ.get('BENCH_JOB', ''), results=results), indent=1))

    def run(self):
        print(f'runner: {self.model}, {self.cpus} CPUs, kernel {os.uname().release}', flush=True)
        self.setup()
        labels = list(self.engines) + ['postgres']
        results = []
        for trial in range(1, self.a.trials + 1):
            order = labels[(trial - 1) % len(labels):] + labels[:(trial - 1) % len(labels)]
            for label in order:
                results += self.run_engine(label, trial)
                self.save(results)
        self.report(results, labels)

    def report(self, results, labels):
        scope = self.a.suite + (f' {self.a.part}' if self.a.suite == 'size-scaling' else '')
        lines = [f'### {scope} on {self.model} ({self.cpus} CPUs), {self.a.trials} trials {self.a.ramp}/{self.a.warmup}/{self.a.duration}', '',
                 '| case | engine | median q/s | min | max | p50 us | p99 us | errors | server CPU us/q (user/sys) | client CPU us/q (user/sys) | server page faults/q | vs PG | min > PG max | p99 <= 1.1x PG |',
                 '|---|---|---|---|---|---|---|---|---|---|---|---|---|---|']
        timed = [f'{c}/{n}' for c, n in self.cases]
        for case in timed:
            rows = {label: [r for r in results if r['case'] == case and r['label'] == label] for label in labels}
            pg = rows.get('postgres') or []
            for label in labels:
                rs = rows[label]
                if not rs:
                    continue
                q = [r['qps'] for r in rs]
                med = lambda k: statistics.median(r[k] for r in rs if k in r) if any(k in r for r in rs) else float('nan')
                gate = ['-', '-', '-']
                if label != 'postgres' and pg:
                    pq = [r['qps'] for r in pg]
                    gate = [f'{statistics.median(q) / statistics.median(pq):.2f}x', 'yes' if min(q) > max(pq) else 'NO',
                            'yes' if med('p99') <= 1.1 * statistics.median(r['p99'] for r in pg) else 'NO']
                lines.append(f"| {case} | {label} | {statistics.median(q):,.1f} | {min(q):,.1f} | {max(q):,.1f} | {med('p50'):,.0f} | {med('p99'):,.0f} | "
                             f"{sum(r['errors'] for r in rs)} | {med('S_user'):.1f}/{med('S_sys'):.1f} | {med('C_user'):.1f}/{med('C_sys'):.1f} | {med('S_faults_per_query'):.4f} | "
                             + ' | '.join(gate) + ' |')
        single = [r for r in results if r['case'] not in timed]
        if single:
            lines += ['', '| query alone, 1 client | engine | q/s | mean ms | p99 ms |', '|---|---|---|---|---|']
            lines += [f"| {r['case']} | {r['label']} | {r['qps']:,.1f} | {1000 / r['qps']:.2f} | {r['p99'] / 1000:.2f} |" for r in single if r['qps']]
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
    p.add_argument('--part', type=int, default=0, choices=(0, 100000, 1000000))
    p.add_argument('--engine', action='append', required=True)
    p.add_argument('--perquery', action='store_true')
    p.add_argument('--perquery-duration', default='10s')
    p.add_argument('--trials', type=int, default=3)
    p.add_argument('--ramp', default='5s')
    p.add_argument('--warmup', default='15s')
    p.add_argument('--duration', default='60s')
    p.add_argument('--cases', default='', help='comma-separated case/clients to run, e.g. s100000_pk/8 (default: all of the suite)')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    if (a.suite == 'size-scaling') != (a.part != 0):
        p.error('--part is required for size-scaling only')
    AB(a).run()
