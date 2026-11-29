"""RAMSQL's response path on dbMeter's filter case (diagnostic).

RAMSQL runs with --reactor-stats under dbMeter's unchanged JDBC client
(s1000000_filter, ~1,003 rows of (id, val); s1000000_topn for contrast) at 1
and 8 clients. From the reactors' counters, per response: sends, bytes the
kernel accepted, partial sends, serve turns, wall time from a request's
arrival to its last byte in the kernel, and time inside the protocol session
(preparation, execution, encoding). /proc gives server and client CPU per
query; perf records the 1-client filter run (user and kernel symbols).

usage: python3 filter_prof.py --dbmeter DIR --ramsql label=BIN --perf PERF --out DIR
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time

import pk_ab
import pk_prof


def anon_huge_mib(pid):
    try:
        for line in open(f'/proc/{pid}/smaps_rollup'):
            if line.startswith('AnonHugePages:'):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def reactor_lines(path):
    rows = []
    for line in path.read_text(errors='replace').splitlines():
        if line.startswith('{"reactor_stats"'):
            rows.append(json.loads(line)['reactor_stats'])
    return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--ramsql', action='append', required=True)
    p.add_argument('--perf', default='perf')
    p.add_argument('--duration', default='20s')
    p.add_argument('--out', required=True)
    a = p.parse_args()
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    ab = pk_ab.AB(argparse.Namespace(dbmeter=a.dbmeter, out=str(out), engine=a.ramsql, trials=1, ramp='1s',
                                     warmup='4s', duration=a.duration, size=1000000))
    results = []
    for label in ab.engines:
        helptext = subprocess.run([ab.engines[label], '--help'], capture_output=True, text=True)
        stats_flag = ['--reactor-stats'] if 'reactor-stats' in (helptext.stdout + helptext.stderr) else []
        child, log = ab.ramsql(ab.engines[label], [*stats_flag, *ab.extras[label]], all_tables=False)
        server_log = out / 'ramsql-server.log'
        try:
            for case in ('s1000000_filter', 's1000000_topn'):
                for clients in (1, 8):
                    time.sleep(1.5)  # reactors go idle and report the load phase
                    mark = len(reactor_lines(server_log))
                    name = f'{label}-{case}-{clients}'
                    argv = ['java', '-Xms32m', '-Xmx512m', '-jar', str(ab.root / 'build/dbmeter.jar'), 'load', '--skip-setup',
                            '-c', str(ab.cfg['ramsql']), '--set', f'load.threads={clients}', '--set', 'load.warmup=4s',
                            '--set', 'load.duration=' + a.duration, '--set', 'load.rampUp=1s', '--node', 'local',
                            '--run-id', name, '--out', str(out / name), '--only', case]
                    java = subprocess.Popen(argv, stdout=(out / (name + '.log')).open('wb'), stderr=subprocess.STDOUT, cwd=ab.root)
                    time.sleep(7)
                    perf = None
                    if case == 's1000000_filter' and clients == 1:
                        perf = subprocess.Popen([a.perf, 'record', '-F', '10000', '-g', '-p', str(child.pid), '-o', str(out / f'{name}.data'),
                                                 '--', 'sleep', '8'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    s0, c0, t0 = pk_prof.counters([child.pid]), pk_prof.counters([java.pid]), time.monotonic()
                    time.sleep(10)
                    s1, c1, t1 = pk_prof.counters([child.pid]), pk_prof.counters([java.pid]), time.monotonic()
                    java.wait(int(a.duration.rstrip('s')) + 90)
                    if perf:
                        perf.wait(60)
                        report = subprocess.run([a.perf, 'report', '-i', str(out / f'{name}.data'), '--no-children', '--sort', 'dso,sym',
                                                 '--stdio'], capture_output=True, text=True).stdout
                        (out / f'{name}.perf.txt').write_text(report)
                        (out / f'{name}.data').unlink(missing_ok=True)
                    j = json.loads((out / name / 'local.json').read_text())
                    sc = j['scenarios'][case]
                    qps = sc['count'] / ((j['measuredEnd'] - j['measuredStart']) / 1000)
                    n = qps * (t1 - t0)
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline and len(reactor_lines(server_log)) <= mark:
                        time.sleep(0.2)
                    time.sleep(1.0)
                    stats = reactor_lines(server_log)[mark:]
                    total = {}
                    for s in stats:
                        for k, v in s.items():
                            if k != 'reactor':
                                total[k] = total.get(k, 0) + v
                    responses = max(total.get('responses', 0), 1)
                    row = dict(engine=label, case=case, clients=clients, qps=round(qps), errors=sc['errors'],
                               p50=pk_ab.percentile(sc['latencyMicros'], 50), p99=pk_ab.percentile(sc['latencyMicros'], 99),
                               S_user=round((s1['user'] - s0['user']) * 1e6 / n, 1), S_sys=round((s1['system'] - s0['system']) * 1e6 / n, 1),
                               C_user=round((c1['user'] - c0['user']) * 1e6 / n, 1), C_sys=round((c1['system'] - c0['system']) * 1e6 / n, 1),
                               responses=total.get('responses', 0),
                               sends_per_response=round(total.get('sends', 0) / responses, 3),
                               partial_per_response=round(total.get('partial_sends', 0) / responses, 3),
                               bytes_per_response=round(total.get('send_bytes', 0) / responses),
                               turns_per_response=round(total.get('turns', 0) / responses, 3),
                               recv_per_response=round(total.get('recv_data', 0) / responses, 3),
                               waits_per_response=round(total.get('waits', 0) / responses, 3),
                               response_us=round(total.get('response_ns', 0) / responses / 1000, 1),
                               session_us=round(total.get('session_ns', 0) / responses / 1000, 1),
                               prepares_per_response=round(total.get('prepares', 0) / responses, 3),
                               pages_released=total.get('pages_released'), anon_huge_mib=anon_huge_mib(child.pid))
                    print(json.dumps(row), flush=True)
                    results.append(row)
                    (out / 'filter_prof.json').write_text(json.dumps(results, indent=1))
        finally:
            child.terminate()
            child.wait(30)
            log.close()
    cpu = subprocess.run(['lscpu'], capture_output=True, text=True).stdout
    model = next((l.split(':', 1)[1].strip() for l in cpu.splitlines() if l.startswith('Model name')), '?')
    lines = [f'### RAMSQL response path on {model}', '',
             '| engine | case | clients | q/s | p50 us | S user/sys us | C user/sys us | sends/resp | partial/resp | bytes/resp | turns/resp | response us | session us |',
             '|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    for r in results:
        lines.append(f"| {r['engine']} | {r['case']} | {r['clients']} | {r['qps']:,} | {r['p50']:.0f} | {r['S_user']}/{r['S_sys']} | {r['C_user']}/{r['C_sys']} | "
                     f"{r['sends_per_response']} | {r['partial_per_response']} | {r['bytes_per_response']:,} | {r['turns_per_response']} | "
                     f"{r['response_us']} | {r['session_us']} |")
    text = '\n'.join(lines) + '\n'
    (out / 'filter_prof.md').write_text(text)
    print(text)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as f:
            f.write(text)


if __name__ == '__main__':
    main()
