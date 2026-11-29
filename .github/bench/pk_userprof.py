"""Fine-grained user-space profile of RAMSQL's PK request path (diagnostic).

Runs RAMSQL (blocking reactors, --reactor-spin-us 0, so user time is request
work only) under dbMeter's unchanged s100000_pk load and records the server
process with perf at high frequency. Writes symbol and annotated reports.

usage: python3 pk_userprof.py --dbmeter DIR --ramsql BIN --perf PERF --out DIR [--clients 1]
"""
import argparse
import json
from pathlib import Path
import subprocess
import time

import pk_ab
import pk_prof


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--ramsql', action='append', required=True)
    p.add_argument('--perf', required=True)
    p.add_argument('--clients', default='1')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=str(out), engine=a.ramsql, trials=1, ramp='1s',
                                     warmup='4s', duration='25s', size=100000))
    for label in ab.engines:
        for clients in map(int, a.clients.split(',')):
            child, log = ab.ramsql(ab.engines[label], ab.extras[label], all_tables=False)
            try:
                name = f'{label}-{clients}'
                argv = ['java', '-Xms32m', '-Xmx256m', '-jar', str(ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                        '-c', str(ab.cfg['ramsql']), '--set', f'load.threads={clients}', '--set', 'load.warmup=4s',
                        '--set', 'load.duration=25s', '--set', 'load.rampUp=1s', '--node', 'local', '--run-id', name,
                        '--out', str(out / name), '--only', 's100000_pk']
                java = subprocess.Popen(argv, stdout=(out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=ab.root)
                time.sleep(8)
                s0, t0 = pk_prof.counters([child.pid]), time.monotonic()
                data = out / (name + '.perf.data')
                subprocess.run(['sudo', a.perf, 'record', '-F', '19999', '-g', '-p', str(child.pid), '-o', str(data),
                                '--', 'sleep', '12'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                s1, t1 = pk_prof.counters([child.pid]), time.monotonic()
                java.wait(120)
                j = json.loads((out / name / 'local.json').read_text())
                sc = j['scenarios']['s100000_pk']
                qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
                n = qps * (t1 - t0)
                info = dict(label=label, clients=clients, qps=round(qps),
                            user_us=round((s1['user'] - s0['user']) * 1e6 / n, 3), sys_us=round((s1['system'] - s0['system']) * 1e6 / n, 3))
                print(json.dumps(info), flush=True)
                (out / (name + '.json')).write_text(json.dumps(info))
                subprocess.run(['sudo', 'chmod', 'a+r', str(data)])
                with (out / f'{name}.user.txt').open('w') as f:
                    subprocess.run([a.perf, 'report', '-i', str(data), '--no-children', '--sort', 'dso,sym', '--stdio',
                                    '--percent-limit', '0.05', '-g', 'none'], stdout=f, stderr=subprocess.DEVNULL)
                with (out / f'{name}.callers.txt').open('w') as f:
                    subprocess.run([a.perf, 'report', '-i', str(data), '--children', '--sort', 'sym', '--stdio',
                                    '--percent-limit', '0.5', '-g', 'caller,0.5,callee,function,percent', '--dsos', 'ramsql'],
                                   stdout=f, stderr=subprocess.DEVNULL)
                syms = subprocess.run([a.perf, 'report', '-i', str(data), '--no-children', '--sort', 'sym', '--stdio',
                                       '--dsos', 'ramsql', '--percent-limit', '1', '-g', 'none', '-F', 'sym'],
                                      capture_output=True, text=True).stdout
                hot = [l.strip()[4:] for l in syms.splitlines() if l.strip().startswith('[.]')][:8]
                for i, sym in enumerate(hot):
                    with (out / f'{name}.annotate{i}.txt').open('w') as f:
                        subprocess.run([a.perf, 'annotate', '-i', str(data), '--stdio', '-s', sym],
                                       stdout=f, stderr=subprocess.DEVNULL)
                data.unlink()
            finally:
                child.terminate()
                child.wait(30)
                log.close()


if __name__ == '__main__':
    main()
