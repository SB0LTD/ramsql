"""Hosted per-request CPU accounting and system-wide perf profiles (diagnostic).

For each engine and client count: run dbMeter's original s100000_pk load,
then during the measured phase sample /proc CPU time and context switches of
the server (all threads/processes) and of the JDBC client, and record a
system-wide `perf record -a -g` profile (kernel and user).

usage: python3 pk_prof.py --dbmeter DIR --engine label=/path/to/ramsql[:extra args] ... --out DIR
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

import pk_ab

TCK = os.sysconf('SC_CLK_TCK')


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


def counters(pids):
    user = system = vol = invol = 0
    for pid in pids:
        try:
            tasks = os.listdir(f'/proc/{pid}/task')
        except OSError:
            continue
        for tid in tasks:
            try:
                fields = open(f'/proc/{pid}/task/{tid}/stat').read().rsplit(')', 1)[1].split()
                status = open(f'/proc/{pid}/task/{tid}/status').read()
            except OSError:
                continue
            user += int(fields[11])
            system += int(fields[12])
            for line in status.splitlines():
                if line.startswith('voluntary_ctxt_switches'):
                    vol += int(line.split()[1])
                elif line.startswith('nonvoluntary_ctxt_switches'):
                    invol += int(line.split()[1])
    return dict(user=user / TCK, system=system / TCK, vol=vol, invol=invol)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--engine', action='append', required=True)
    p.add_argument('--clients', default='1,8')
    p.add_argument('--perf', default='perf')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=str(out), engine=a.engine,
                                     trials=1, ramp='1s', warmup='4s', duration='20s', size=100000))
    rows = []
    for label in list(ab.engines) + ['postgres']:
        for clients in map(int, a.clients.split(',')):
            if label == 'postgres':
                ab.postgres(True)
            else:
                child, log = ab.ramsql(ab.engines[label], ab.extras[label], all_tables=False)
            try:
                engine = 'postgres' if label == 'postgres' else 'ramsql'
                name = f'prof-{label}-{clients}'
                argv = ['java', '-Xms32m', '-Xmx256m', '-jar', str(ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                        '-c', str(ab.cfg[engine]), '--set', f'load.threads={clients}', '--set', 'load.warmup=4s',
                        '--set', 'load.duration=20s', '--set', 'load.rampUp=1s', '--node', 'local', '--run-id', name,
                        '--out', str(out / name), '--only', 's100000_pk']
                java = subprocess.Popen(argv, stdout=(out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=ab.root)
                time.sleep(9)
                server = pids_named('postgres') if label == 'postgres' else [child.pid]
                s0, c0, t0 = counters(server), counters([java.pid]), time.monotonic()
                perf = subprocess.Popen(['sudo', a.perf, 'record', '-a', '-g', '-F', '1999', '-o', str(out / (name + '.perf.data')),
                                         '--', 'sleep', '8'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                perf.wait(60)
                s1, c1, t1 = counters(server), counters([java.pid]), time.monotonic()
                java.wait(120)
                j = json.loads((out / name / 'local.json').read_text())
                sc = j['scenarios']['s100000_pk']
                qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
                n = qps * (t1 - t0)
                row = dict(engine=label, clients=clients, qps=round(qps), p99=pk_ab.percentile(sc['latencyMicros'], 99),
                           server_user_us=round((s1['user'] - s0['user']) * 1e6 / n, 2),
                           server_sys_us=round((s1['system'] - s0['system']) * 1e6 / n, 2),
                           server_vcsw=round((s1['vol'] - s0['vol']) / n, 3), server_ivcsw=round((s1['invol'] - s0['invol']) / n, 3),
                           client_user_us=round((c1['user'] - c0['user']) * 1e6 / n, 2),
                           client_sys_us=round((c1['system'] - c0['system']) * 1e6 / n, 2),
                           client_vcsw=round((c1['vol'] - c0['vol']) / n, 3), client_ivcsw=round((c1['invol'] - c0['invol']) / n, 3))
                print(json.dumps(row), flush=True)
                rows.append(row)
                data = out / (name + '.perf.data')
                subprocess.run(['sudo', 'chmod', 'a+r', str(data)])
                for sort, suffix in (('comm,dso', 'dso'), ('comm,sym', 'sym')):
                    with (out / f'{name}.{suffix}.txt').open('w') as report:
                        subprocess.run([a.perf, 'report', '-i', str(data), '--no-children', '--sort', sort, '--stdio',
                                        '--percent-limit', '0.3', '-g', 'none'], stdout=report, stderr=subprocess.DEVNULL)
                data.unlink()
            finally:
                if label == 'postgres':
                    ab.postgres(False)
                else:
                    child.terminate()
                    child.wait(30)
                    log.close()
    (out / 'cpu.json').write_text(json.dumps(rows, indent=1))
    lines = ['| engine | clients | q/s | p99 us | server user/sys us | server vcsw/ivcsw | client user/sys us | client vcsw/ivcsw |',
             '|---|---|---|---|---|---|---|---|']
    for r in rows:
        lines.append(f"| {r['engine']} | {r['clients']} | {r['qps']:,} | {r['p99']} | {r['server_user_us']}/{r['server_sys_us']} | "
                     f"{r['server_vcsw']}/{r['server_ivcsw']} | {r['client_user_us']}/{r['client_sys_us']} | {r['client_vcsw']}/{r['client_ivcsw']} |")
    text = '### Per-request CPU (s100000_pk, 20 s loads, profiled 8 s window)\n\n' + '\n'.join(lines) + '\n'
    (out / 'cpu.md').write_text(text)
    print(text)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as f:
            f.write(text)


if __name__ == '__main__':
    main()
