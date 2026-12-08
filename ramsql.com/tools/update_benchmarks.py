"""Refresh public/benchmarks/data from dbMeter's benchmark-results branch.

Usage: python tools/update_benchmarks.py [RESULTS_COMMIT]   (from ramsql.com/; needs the GitHub CLI)
Without a commit, walks the branch back to the newest run whose suites are all
valid evidence and were all measured in that same run (no reference results
reused from another VM), so a broken or mixed run never replaces a good one.
Copies cacheproof/latest/<suite>.json at that commit and writes data/index.json
with the run, the results commit and the update time. Then redraw the
social cards (tools/: `PW_CHANNEL=msedge node build-assets.mjs og`, which also
rewrites the /benchmarks preview meta tags) and deploy with
`firebase deploy --only hosting`.
"""
import json
from pathlib import Path
import subprocess
import sys
import time

REPO = 'benor1470/dbMeter'
BRANCH = 'benchmark-results'
SUITES = ('mix', 'scale', 'concurrency', 'skew', 'writes')
OUT = Path(__file__).resolve().parents[1] / 'public/benchmarks/data'


def gh(*args):
    run = subprocess.run(['gh', 'api', *args], capture_output=True, text=True, encoding='utf-8', timeout=60)
    if run.returncode:
        raise RuntimeError(run.stderr.strip() or run.stdout.strip())
    return run.stdout


def suites_at(commit):
    found = {}
    for suite in SUITES:
        try:
            text = gh('-H', 'Accept: application/vnd.github.raw+json',
                      f'repos/{REPO}/contents/cacheproof/latest/{suite}.json?ref={commit}')
        except RuntimeError as error:
            if 'Not Found' in str(error):
                continue
            raise
        found[suite] = json.loads(text)
    return found


def qualified(found):
    """One run, every suite valid, every engine measured in that run, all suites present."""
    runs = {summary.get('run_url') for summary in found.values()}
    return (len(found) == len(SUITES) and len(runs) == 1 and None not in runs and
            all(summary['valid'] and summary.get('profile') == 'qualification' and
                not any((summary.get('sources') or {}).values()) for summary in found.values()))


def main():
    if len(sys.argv) > 1:
        commit, found = sys.argv[1], suites_at(sys.argv[1])
    else:
        history = json.loads(gh(f'repos/{REPO}/commits?sha={BRANCH}&per_page=100'))
        for entry in history:
            if not entry['commit']['message'].startswith('run '):
                continue   # a run's last commit records it; per-suite commits come before
            commit, found = entry['sha'], suites_at(entry['sha'])
            if qualified(found):
                break
        else:
            raise SystemExit('no fully qualified run in the last 100 results commits')
    if not found:
        raise SystemExit('no cache-proof summaries found')
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob('*.json'):
        old.unlink()
    for suite, summary in found.items():
        (OUT / f'{suite}.json').write_text(json.dumps(summary, separators=(',', ':')) + '\n', encoding='utf-8')
    run_url = next(iter(found.values())).get('run_url')
    index = dict(suites=list(found), results_commit=commit, run_url=run_url,
                 published=time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()))
    (OUT / 'index.json').write_text(json.dumps(index, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(index))


if __name__ == '__main__':
    main()
