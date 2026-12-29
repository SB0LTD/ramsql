"""Say what a workflow run proved, what failed and what never ran.

The last job of a run calls this. GitHub marks a run failed both when a test
fails and when it cancels a job it found no machine for (macOS machines run
short). The two need different answers, so this names each job and its reason,
gives the command that runs only those jobs again, and fails unless every
selected job passed. A job that did not run is never counted as passed.

Environment: GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_API_URL, GH_TOKEN (with
actions: read and checks: read), NEEDS (toJSON(needs)), RUN_CANCELLED.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request

PASSED, SKIPPED, FAILED, NO_MACHINE, CANCELLED = "passed", "skipped", "failed", "no machine", "cancelled"
NEVER_ASSIGNED = "not acquired by Runner"


def classify(job: dict, annotations: list[str]) -> tuple[str, str]:
    """(outcome, reason) of one job of the jobs API."""
    conclusion = job.get("conclusion")
    if conclusion == "success":
        return PASSED, ""
    if conclusion == "skipped":
        return SKIPPED, ""
    started = bool(job.get("runner_id")) or bool(job.get("steps"))
    if conclusion == "cancelled" and not started and any(NEVER_ASSIGNED in text for text in annotations):
        labels = ", ".join(job.get("labels") or []) or "requested"
        return NO_MACHINE, f"GitHub had no {labels} machine to give; none of its tests ran"
    if conclusion == "cancelled":
        return CANCELLED, "cancelled while it ran" if started else "cancelled before it started; none of its tests ran"
    failing = [step.get("name", "?") for step in job.get("steps") or [] if step.get("conclusion") in ("failure", "timed_out")]
    if failing:
        return FAILED, "failed in: " + "; ".join(failing)
    return FAILED, f"ended as {conclusion or job.get('status') or 'unknown'}"


def report(jobs: list[tuple[dict, list[str]]], needs: dict, *, run_id: str, repository: str,
           cancelled: bool) -> tuple[list[str], list[str], bool]:
    """(summary lines, annotation lines, whether everything selected passed)."""
    outcomes = [(job["name"], *classify(job, notes)) for job, notes in jobs]
    groups = {kind: [(name, reason) for name, outcome, reason in outcomes if outcome == kind]
              for kind in (PASSED, SKIPPED, FAILED, NO_MACHINE, CANCELLED)}
    unproved = groups[FAILED] + groups[NO_MACHINE] + groups[CANCELLED]
    # The jobs API must not talk us into a pass GitHub itself does not see.
    needs_failed = sorted(name for name, entry in needs.items() if entry.get("result") not in ("success", "skipped"))
    good = bool(groups[PASSED]) and not unproved and not needs_failed and not cancelled
    lines = ["## " + ("Every selected job passed" if good else "Not everything passed"), "",
             f"{len(groups[PASSED])} passed, {len(groups[FAILED])} failed, {len(groups[NO_MACHINE])} never got a machine, "
             f"{len(groups[CANCELLED])} cancelled, {len(groups[SKIPPED])} not selected.", ""]
    notes = []
    if cancelled:
        lines += ["This run was cancelled, usually because a newer commit replaced it. It proves nothing about its commit.", ""]
    for title, kind in (("Failed", FAILED), ("Did not run: no machine", NO_MACHINE), ("Cancelled", CANCELLED)):
        if groups[kind]:
            lines += [f"### {title}", "", "| Job | Why |", "| --- | --- |"]
            lines += [f"| {name.replace('|', '/')} | {reason.replace('|', '/')} |" for name, reason in groups[kind]] + [""]
            if not cancelled:
                notes += [f"::error title={title}::{name}: {reason}" for name, reason in groups[kind]]
    if not unproved and needs_failed and not cancelled:
        lines += ["These parts did not succeed: " + ", ".join(needs_failed), ""]
        notes.append("::error title=Not passed::" + ", ".join(needs_failed))
    if groups[NO_MACHINE] and not groups[FAILED]:
        lines += ["No test failed. The jobs above still have to run before this commit counts as tested.", ""]
    if unproved and not cancelled:
        lines += ["Run only these jobs again (the ones that passed keep their results):", "", "```sh",
                  f"gh run rerun {run_id} --failed --repo {repository}", "```", ""]
    return lines, notes, good


def get(path: str):
    request = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", "https://api.github.com") + path,
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ramsql-ci"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == 5:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 5:
                raise
        time.sleep(2 ** attempt)


def run_jobs(repository: str, run_id: str, self_name: str) -> list[tuple[dict, list[str]]]:
    """The latest attempt of every job but this one, with annotations where they matter."""
    jobs, page = [], 1
    # GitHub answers 502 to pages of 100 on the release run, every time.
    while True:
        batch = get(f"/repos/{repository}/actions/runs/{run_id}/jobs?filter=latest&per_page=30&page={page}")
        jobs += batch["jobs"]
        if not batch["jobs"] or len(jobs) >= batch["total_count"]:
            break
        page += 1
    result = []
    for job in jobs:
        if job["name"] == self_name:
            continue
        notes = []
        if job.get("conclusion") == "cancelled" and not job.get("runner_id"):
            try:
                notes = [note.get("message") or "" for note in get(f"/repos/{repository}/check-runs/{job['id']}/annotations")]
            except (OSError, ValueError) as error:  # the job is still reported as cancelled
                print(f"no annotations for {job['name']}: {error}")
        result.append((job, notes))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--self", dest="self_name", required=True, help="name of the job that runs this")
    args = parser.parse_args()
    repository, run_id = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_RUN_ID"]
    lines, notes, good = report(run_jobs(repository, run_id, args.self_name), json.loads(os.environ["NEEDS"]),
                                run_id=run_id, repository=repository,
                                cancelled=os.environ.get("RUN_CANCELLED") == "true")
    print("\n".join(lines + notes), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8", newline="\n") as summary:
            summary.write("\n".join(lines) + "\n")
    raise SystemExit(0 if good else 1)


if __name__ == "__main__":
    main()
