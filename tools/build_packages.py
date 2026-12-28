"""Build and package the hosted release targets of one family.

`compile` runs the pinned Sig compiler once per target; `package` writes the
deterministic archives and verifies them as their users would receive them.
.github/workflows/packages.yml calls both for pull requests and for releases,
so a package that cannot be built or verified shows before the merge.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess

import package_release
from release_matrix import ROOT, target

OPTIMIZE = ("ReleaseFast", "ReleaseSafe")


def hosted(slug: str) -> dict:
    entry = target(slug)
    if entry["kind"] != "hosted":
        raise ValueError(f"{slug} is not a hosted target; tools/build_sb0.py builds it")
    return entry


def prefix(slug: str) -> str:
    return f".sig-cache/release/{slug}"


def compile_command(entry: dict, optimize: str, sig: str) -> list[str]:
    # An explicit target selects the portable CPU baseline, never the build
    # machine's own instruction set. Table banks are the default: 4,096 tables
    # and 1,600 columns.
    command = [sig, "build", f"-Doptimize={optimize}", "--prefix", prefix(entry["slug"]),
               f"-Dtarget={entry['triple']}", "-Dintegral-version-banks=true", "-Dtext-bytes=200",
               f"-Dlink-libc={'true' if entry['runtime'] == 'macos' else 'false'}"]
    if entry["runtime"] == "linux":
        command.append("-Dstrip=true")  # keep ELF debug sections out of the package
    return command


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("compile")
    build.add_argument("--sig", default=os.environ.get("SIG", "sig"))
    pack = commands.add_parser("package")
    pack.add_argument("--output", type=Path, default=Path("dist"))
    pack.add_argument("--revision", required=True)
    pack.add_argument("--source-date-epoch", type=int, required=True)
    for command in (build, pack):
        command.add_argument("--targets", nargs="+", required=True)
        command.add_argument("--optimize", choices=OPTIMIZE, required=True)
    args = parser.parse_args()
    entries = [hosted(slug) for slug in args.targets]
    if args.command == "compile":
        for entry in entries:
            print(f"::group::Compile {entry['slug']}", flush=True)
            subprocess.run(compile_command(entry, args.optimize, args.sig), cwd=ROOT, check=True)
            print("::endgroup::", flush=True)
        return
    for entry in entries:
        slug = entry["slug"]
        directory = ROOT / prefix(slug)
        # tools/build-pg-local.sh of the pinned ZPM builds the launcher first.
        launcher = directory / package_release.LOCAL_LAUNCHER if slug == "x86_64-linux" else None
        package_release.package(argparse.Namespace(
            target=slug, binary=directory / "bin" / entry["binary"], output=args.output, revision=args.revision,
            source_date_epoch=args.source_date_epoch, optimize=args.optimize, verification=None,
            local_launcher=launcher))
        checked = package_release.verify_package(args.output, slug, args.revision)
        print(f"packaged and verified {checked['archive']}", flush=True)


if __name__ == "__main__":
    main()
