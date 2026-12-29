"""Record or check the native SB0 compiler built from the pinned Sig source.

  record --root DIR   write DIR/toolchain.json after the code-generation probe
                      passed under QEMU (.github/workflows/sb0.yml)
  check  --root DIR   say whether DIR holds that compiler, complete and
                      unchanged, for today's pin; writes ready=true|false to
                      GITHUB_OUTPUT and removes an unusable directory

A cached compiler saves pull requests about five minutes. A release never
restores one: it always builds its compiler from source.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from package_release import native_bootstrap_toolchain, validate_toolchain
from release_matrix import NATIVE_SIG_REVISION, target


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def record(root: Path) -> dict:
    compiler = root / "bin/sig"
    result = {"schema": 1, "kind": "source-build",
              "source_repository": "https://github.com/SB0LTD/sig", "source_revision": NATIVE_SIG_REVISION,
              "library_revision": NATIVE_SIG_REVISION, "compiler_sha256": digest(compiler),
              "compiler_version": subprocess.check_output([str(compiler), "version"], text=True).strip(),
              "bootstrap": native_bootstrap_toolchain(), "llvm_backend": False,
              "build_command": "ci/build-sb0-codegen.sh BOOTSTRAP OUTPUT CACHE",
              "database_codegen_qemu": "passed"}
    validate_toolchain(result, target("aarch64-sb0-sb0x"))
    (root / "toolchain.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def usable(root: Path) -> str | None:
    """None when the compiler can be used, else the reason it cannot."""
    try:
        provenance = json.loads((root / "toolchain.json").read_text(encoding="utf-8"))
        validate_toolchain(provenance, target("aarch64-sb0-sb0x"))
        if provenance.get("kind") != "source-build":
            return "not the compiler built from the pinned source"
        if provenance.get("database_codegen_qemu") != "passed":
            return "its code-generation probe is not recorded as passed"
        if digest(root / "bin/sig") != provenance["compiler_sha256"]:
            return "the compiler's bytes differ from its record"
        if not (root / "lib/std/std.sig").is_file():
            return "its standard library is missing"
    except (OSError, ValueError, AttributeError) as error:
        return str(error)
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("record", "check"))
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "record":
        print(json.dumps(record(args.root), indent=2))
        return
    reason = usable(args.root)
    print("using the cached native compiler" if reason is None else f"building the native compiler: {reason}")
    if reason is not None and args.root.exists():
        shutil.rmtree(args.root)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8", newline="\n") as output:
        output.write(f"ready={'true' if reason is None else 'false'}\n")


if __name__ == "__main__":
    main()
