"""Decide what one CI run does: which jobs, on which machines.

Pull requests and pushes to main run a sample of the native suite and build
every release package, unless the changed files cannot affect them. A full
run (workflow_dispatch, the release, the nightly rotation) runs everything it
was asked for. A changed file this script does not know selects every job, so
a wrong guess costs minutes and never a missing check.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from release_matrix import ROOT, install_matrix

EVERYTHING = frozenset(("native", "packages", "sb0", "dialects"))

# First match wins; no match means EVERYTHING.
RULES = [
    # The committed Galaxy run decides whether the SB0X server is releasable.
    (r"compatibility/evidence/sb0x-server-runtime\.json", ("sb0",)),
    # Prose, the website and recorded results. The plan job's own tests still
    # package the bundled documents.
    (r"(docs|ramsql\.com|benchmarks|compatibility|examples)/.*|[^/]+\.md", ()),
    (r"tools/(build_sb0|test_sb0|test_sb0_server|test_build_sb0|native_toolchain)\.py|tools/test_sb0_loader\.sig"
     r"|\.github/workflows/sb0\.yml", ("sb0",)),
    (r"tools/(package_release|release_matrix|prepare_sig_runtime|qualify_postgres|create_verifier)\.py",
     ("native", "packages", "sb0")),
    (r"tools/(build_packages|test_package_install)\.py|packaging/.*|\.github/workflows/packages\.yml|LICENSE", ("packages",)),
    (r"tools/clients/.*|tools/(install_client_drivers|run_dialect_tests)\.py|tools/test_(mysql|tds|tsql)_\w+\.py"
     r"|\.github/workflows/dialects\.yml", ("native", "dialects")),
    # Other tools and tests drive the binary; they are not part of it.
    (r"tools/.*|tests/.*", ("native",)),
    (r"\.github/workflows/(batches|conformance|postgres|rotation)\.yml", ()),
]

# How each native machine divides the full suite. macOS machines are scarce
# (GitHub gives an account five at a time, and has cancelled jobs it found no
# machine for), so there several lanes share one: 6 jobs, not 16. Contract
# groups are paired by their measured times, a long one with a short one.
CONTRACT_GROUPS = [str(shard) for shard in range(1, 9)]
PROFILES = ["debug", "fast", "replay", "wide"]
RUNTIME_LANES = ["clients", "reads", "durability"]
NATIVE = {
    # power: block-device faults, Linux only (sudo, device mapper).
    "ubuntu-latest": {"shared_build": False, "contracts": CONTRACT_GROUPS, "profiles": PROFILES,
                      "runtime": RUNTIME_LANES + ["power"]},
    "ubuntu-24.04-arm": {"shared_build": False, "contracts": CONTRACT_GROUPS, "profiles": PROFILES,
                         "runtime": RUNTIME_LANES + ["power"]},
    "macos-latest": {"shared_build": True, "contracts": ["1 4", "2 5", "3 8", "6 7"],
                     "profiles": [" ".join(PROFILES)], "runtime": [" ".join(RUNTIME_LANES)]},
    "windows-latest": {"shared_build": False, "contracts": CONTRACT_GROUPS, "profiles": PROFILES,
                       "runtime": RUNTIME_LANES},
}

# Packages installed and logged into on their own system. Linux packages are
# installed by the job that builds them.
INSTALLS = {
    "pull_request": ["x86_64-windows"],
    "push": ["x86_64-windows", "aarch64-windows", "aarch64-macos"],
    "workflow_dispatch": ["x86_64-windows", "aarch64-windows", "aarch64-macos", "x86_64-macos"],
}


def needed(files: list[str] | None) -> set[str]:
    """Jobs the changed files can affect; everything when they are unknown."""
    if files is None:
        return set(EVERYTHING)
    jobs: set[str] = set()
    for name in files:
        for pattern, selected in RULES:
            if re.fullmatch(pattern, name):
                jobs.update(selected)
                break
        else:
            return set(EVERYTHING)
    return jobs


def native_matrix(systems: list[str], full: bool) -> dict:
    include = []
    for system in systems:
        entry = dict(NATIVE[system], os=system)
        if not full:
            entry["runtime"] = ["clients"]
        include.append(entry)
    return {"include": include}


def plan(*, event: str, called: bool, native_os: str = "", files: list[str] | None = None) -> dict:
    """`called` is a workflow_call: the caller builds the packages itself."""
    if native_os and native_os not in NATIVE:
        raise ValueError(f"unknown native machine: {native_os}")
    full = called or event == "workflow_dispatch"
    if called or native_os:
        jobs = {"native"}
    elif full:
        jobs = set(EVERYTHING)
    else:
        jobs = needed(files)
    systems = [native_os] if native_os else list(NATIVE) if full else ["ubuntu-latest"]
    return {"full": full, **{job: job in jobs for job in sorted(EVERYTHING)},
            "native_matrix": native_matrix(systems, full),
            "install_matrix": install_matrix(INSTALLS.get(event, INSTALLS["pull_request"]))}


def changed_files(base: str) -> list[str] | None:
    """Files that differ from `base`, or None when git cannot tell."""
    if not re.fullmatch(r"HEAD\^1|[0-9a-f]{40}", base) or set(base) == {"0"}:
        return None
    result = subprocess.run(["git", "-C", str(ROOT), "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        print(f"cannot compare with {base}: {result.stderr.strip()}")
        return None
    return [name for name in result.stdout.split("\0") if name]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--event", required=True)
    parser.add_argument("--called", action="store_true", help="this is a workflow_call from another workflow")
    parser.add_argument("--native-os", default="")
    parser.add_argument("--base", default="", help="commit the change is compared with; empty selects every job")
    args = parser.parse_args()
    files = changed_files(args.base) if args.base else None
    result = plan(event=args.event, called=args.called, native_os=args.native_os, files=files)
    lines = "".join(f"{key}={value if isinstance(value, str) else json.dumps(value, separators=(',', ':'))}\n"
                    for key, value in result.items())
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8", newline="\n") as output:
            output.write(lines)
    selected = [job for job in sorted(EVERYTHING) if result[job]]
    note = ("Jobs selected: " + (", ".join(selected) or "none, only documents changed")
            + (f" (from {len(files)} changed files)" if files is not None else " (all changes assumed)"))
    print(note)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8", newline="\n") as summary:
            summary.write(note + "\n")


if __name__ == "__main__":
    main()
