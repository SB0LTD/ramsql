"""Huge pages and PK lookups (diagnostic): RAMSQL with and without transparent
huge pages, all six dbMeter size tables loaded (CI server arguments), the
s1000000_pk case at 1 and 8 clients. Records q/s, p99, server user/kernel
microseconds per query and AnonHugePages of the server.

Configs: base binary with system THP `madvise` (Ubuntu default, the store on
4 KiB pages), base binary with system THP `always`, candidate binary
(MADV_HUGEPAGE on the store) with THP `madvise`, and the candidate with
--no-huge-pages.

usage: python3 pk_thp.py --dbmeter DIR --base BIN --candidate BIN --out DIR [--trials 2]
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


def thp(mode, defrag):
    subprocess.run(['sudo', 'sh', '-c', f'echo {mode} > /sys/kernel/mm/transparent_hugepage/enabled; '
                    f'echo {defrag} > /sys/kernel/mm/transparent_hugepage/defrag'], check=True)
    return Path('/sys/kernel/mm/transparent_hugepage/enabled').read_text().strip()


def anon_huge(pid):
    try:
        for line in Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines():
            if line.startswith('AnonHugePages:'):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None


def rss(pid):
    for line in Path(f'/proc/{pid}/status').read_text().splitlines():
        if line.startswith('VmRSS:'):
            return int(line.split()[1]) * 1024
    return None


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--base', required=True)
    p.add_argument('--candidate', required=True)
    p.add_argument('--trials', type=int, default=2)
    p.add_argument('--duration', default='30s')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=str(out), engine=['x=' + a.base], trials=1, ramp='2s',
                                     warmup='8s', duration=a.duration, size=1000000))
    configs = [('base-thp-madvise', a.base, [], 'madvise', 'madvise'),
               ('base-thp-always', a.base, [], 'always', 'defer+madvise'),
               ('candidate-madv-hugepage', a.candidate, [], 'madvise', 'madvise'),
               ('candidate-no-huge-pages', a.candidate, ['--no-huge-pages'], 'madvise', 'madvise')]
    rows = []
    try:
        for trial in range(1, a.trials + 1):
            order = configs[(trial - 1) % len(configs):] + configs[:(trial - 1) % len(configs)]
            for label, binary, extra, mode, defrag in order:
                state = thp(mode, defrag)
                child, log = ab.ramsql(binary, extra, all_tables=True)
                try:
                    loaded_huge = anon_huge(child.pid)
                    for clients in (1, 8):
                        name = f'{label}-t{trial}-{clients}'
                        argv = ['java', '-Xms32m', '-Xmx256m', '-jar', str(ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                                '-c', str(ab.cfg['ramsql']), '--set', f'load.threads={clients}', '--set', 'load.warmup=8s',
                                '--set', 'load.duration=' + a.duration, '--set', 'load.rampUp=2s', '--node', 'local',
                                '--run-id', name, '--out', str(out / name), '--only', 's1000000_pk']
                        java = subprocess.Popen(argv, stdout=(out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=ab.root)
                        time.sleep(14)
                        s0, t0 = pk_prof.counters([child.pid]), time.monotonic()
                        time.sleep(12)
                        s1, t1 = pk_prof.counters([child.pid]), time.monotonic()
                        java.wait(180)
                        j = json.loads((out / name / 'local.json').read_text())
                        sc = j['scenarios']['s1000000_pk']
                        qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
                        n = qps * (t1 - t0)
                        row = dict(config=label, trial=trial, clients=clients, thp=state, qps=round(qps),
                                   p99=pk_ab.percentile(sc['latencyMicros'], 99), errors=sc['errors'],
                                   user_us=round((s1['user'] - s0['user']) * 1e6 / n, 3),
                                   sys_us=round((s1['system'] - s0['system']) * 1e6 / n, 3),
                                   anon_huge_loaded=loaded_huge, anon_huge=anon_huge(child.pid), rss=rss(child.pid))
                        print(json.dumps(row), flush=True)
                        rows.append(row)
                        (out / 'thp.json').write_text(json.dumps(rows, indent=1))
                finally:
                    child.terminate()
                    child.wait(30)
                    log.close()
    finally:
        thp('madvise', 'madvise')
    cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
    model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
    lines = [f'### Huge pages, s1000000_pk on {model}, {a.trials} trials of {a.duration}', '',
             '| config | clients | q/s (median) | p99 us | server user us/query | server sys us/query | AnonHugePages MiB | RSS MiB |',
             '|---|---|---|---|---|---|---|---|']
    for label, *_ in configs:
        for clients in (1, 8):
            rs = [r for r in rows if r['config'] == label and r['clients'] == clients]
            if not rs:
                continue
            med = lambda k: statistics.median(r[k] for r in rs)
            lines.append(f"| {label} | {clients} | {med('qps'):,.0f} | {med('p99'):.0f} | {med('user_us'):.3f} | {med('sys_us'):.3f} | "
                         f"{(rs[-1]['anon_huge'] or 0) / 2**20:,.0f} | {(rs[-1]['rss'] or 0) / 2**20:,.0f} |")
    text = '\n'.join(lines) + '\n'
    (out / 'thp.md').write_text(text)
    print(text)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as f:
            f.write(text)


if __name__ == '__main__':
    main()
