"""Per-query perf profiles of RAMSQL engines on dbMeter's analytics cases (diagnostic).

For each engine and each query (one client, the query alone), the server runs
under `perf record -g` for a fixed window while dbMeter's unchanged client
drives it; the report lists the hottest symbols. Bench branches only.

usage: python3 analytics_prof.py --dbmeter DIR --suite sales-subset --perf PERF \
         --engine r1=/path/ramsql --engine cand=/path/ramsql --out DIR
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).parent))
import analytics_ab  # noqa: E402

CASES = {'size-scaling': [('s1000000_filter', None), ('s1000000_topn', None)],
         'sales-subset': [('mixed', q) for q in analytics_ab.QUERIES['sales-subset']],
         'sales-full': [('mixed', q) for q in analytics_ab.QUERIES['sales-full']]}


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--dbmeter', required=True)
    p.add_argument('--suite', required=True)
    p.add_argument('--perf', required=True)
    p.add_argument('--engine', action='append', required=True)
    p.add_argument('--seconds', type=int, default=8)
    p.add_argument('--out', required=True)
    a = p.parse_args()
    ab_args = argparse.Namespace(dbmeter=a.dbmeter, suite=a.suite, engine=a.engine, cases='', perquery=False,
                                 perquery_duration='10s', no_postgres=True, trials=1, ramp='0s', warmup='3s',
                                 duration=f'{a.seconds + 6}s', out=a.out)
    ab = analytics_ab.AB(ab_args)
    ab.setup()
    lines = [f'### perf profiles, {a.suite}', '']
    for label in ab.engines:
        child, log = ab.ramsql(label)
        try:
            for case, only in CASES[a.suite]:
                name = f'{label}-{only or case}'
                data = Path(a.out) / f'{name}.perf.data'
                runner = threading.Thread(target=ab.load, args=('ramsql', label, case, 1, 1, only))
                runner.start()
                time.sleep(4)
                subprocess.run(['sudo', a.perf, 'record', '-F', '999', '-g', '-p', str(child.pid), '-o', str(data), '--', 'sleep', str(a.seconds)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                runner.join()
                report = subprocess.run(['sudo', a.perf, 'report', '-i', str(data), '--stdio', '--no-children', '--sort', 'symbol',
                                         '--percent-limit', '1.5', '-g', 'none'], capture_output=True, text=True).stdout
                top = [l for l in report.splitlines() if l.strip() and not l.startswith('#')][:18]
                lines += [f'#### {name}', '```'] + [l[:200] for l in top] + ['```', '']
                (Path(a.out) / f'{name}.txt').write_text(report)
                subprocess.run(['sudo', 'rm', '-f', str(data)])
        finally:
            child.terminate()
            child.wait(60)
            log.close()
    text = '\n'.join(lines) + '\n'
    print(text)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as f:
            f.write(text)


if __name__ == '__main__':
    main()
