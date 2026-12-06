"""Record or verify the exact binaries shared by the native CI jobs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("record", "verify"))
    args = parser.parse_args()

    directory = Path("sig-out/bin")
    manifest = directory / "native-ci.json"
    suffix = ".exe" if os.name == "nt" else ""
    names = ["ramsql" + suffix]
    if os.environ["NATIVE_CI_FULL"] == "true":
        names.append("contract-checkpoint-startup" + suffix)
    binaries = [directory / name for name in names]
    evidence = {
        "source": os.environ["GITHUB_SHA"],
        "os": os.environ["RUNNER_OS"],
        "arch": os.environ["RUNNER_ARCH"],
        "files": {},
    }
    for binary in binaries:
        with binary.open("rb") as source:
            evidence["files"][binary.name] = hashlib.file_digest(source, "sha256").hexdigest()
    if args.action == "record":
        manifest.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    else:
        if json.loads(manifest.read_text(encoding="utf-8")) != evidence:
            raise SystemExit("Native CI binary manifest differs from the source, host or downloaded bytes")
        if os.name != "nt":
            for binary in binaries:
                binary.chmod(binary.stat().st_mode | stat.S_IXUSR)


if __name__ == "__main__":
    main()
