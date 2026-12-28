"""Upgrade: files written by the published 0.4.9 and 0.5.1 binaries open in this
build.

  python tools/test_upgrade.py [--binary PATH] [--download]

Each committed fixture (tests/fixtures/upgrade-VERSION, from
tools/make_upgrade_fixture.py with that version's published x86-64 binary) holds an
ordinary WAL, its offline backup and a checkpoint stem (images with a WAL
suffix). Copies of each must answer the fixture's probes
exactly as that version did, accept writes, publish a generation in this build's image
format, retire the old superseded generations and reopen; an online backup of
the upgraded stem restores the same answers.

--download also fetches the published 0.4.9 archive for this platform from
GitHub, checks it against the release's SHA256SUMS.txt, writes a fresh fixture
with it and runs the same checks on that one.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_persistence import DurableServer  # noqa: E402
from test_server import rows  # noqa: E402
from test_checkpoint_runtime import selector  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
VERSIONS = ("0.4.9", "0.5.1")
RELEASE = "ci-v0.4.9-run.48004964555.1"
BASE_URL = f"https://github.com/SB0LTD/ramsql/releases/download/{RELEASE}/"


def answers(server, probes):
    out = []
    for sql in probes:
        pg = server.connect()
        try:
            out.append(rows(pg.ok(sql)))
        finally:
            pg.close()
    return out


def execute(server, sql):
    pg = server.connect()
    try:
        pg.ok(sql)
    finally:
        pg.close()


def stem_server(binary, stem, identity, *extra):
    class Server(DurableServer):
        def command(self):
            return [str(self.binary), "--serve", "--insecure-local", "--port", "0", "--checkpoint-stem", str(self.wal),
                    "--checkpoint-id", identity, *self.storage_options]
    return Server(binary, stem, storage_options=("--workers", "1", *extra))


def check_fixture(binary, fixture, work):
    expected = json.loads((fixture / "expected.json").read_text())
    for name, digest in expected["files"].items():
        actual = hashlib.sha256((fixture / name).read_bytes()).hexdigest()
        assert actual == digest, f"{name}: fixture bytes changed ({actual})"
    work.mkdir(parents=True)
    for name in expected["files"]:
        shutil.copyfile(fixture / name, work / name)
    result = {}
    for wal in ("plain.wal", "backup.wal"):
        with DurableServer(binary, work / wal, storage_options=("--workers", "1")) as server:
            got = answers(server, expected["probes"])
            assert got == expected["plain"], f"{wal}: {got} != {expected['plain']}"
            execute(server, "INSERT INTO ledger.accounts VALUES (10, 'upgraded', NULL, 1)")
        with DurableServer(binary, work / wal, storage_options=("--workers", "1")) as server:
            assert answers(server, ("SELECT name FROM ledger.accounts WHERE id = 10",)) == [[["upgraded"]]]
        result[wal] = "equal"

    stem = work / "stem"
    identity = expected["checkpoint_id"]
    old_generation = selector(stem)
    with stem_server(binary, stem, identity, "--checkpoint-keep", "0") as server:
        got = answers(server, expected["stem_probes"])
        assert got == expected["stem"], f"stem: {got} != {expected['stem']}"
    # Publish a generation in this build's format; the default keep (2)
    # retires 0.4.9's older generations at startup and after the rotation.
    with stem_server(binary, stem, identity, "--checkpoint-every", "1") as server:
        execute(server, "INSERT INTO accounts VALUES (10, 'upgraded', NULL, 1)")
    new_generation = selector(stem)
    assert new_generation == old_generation + 1, (old_generation, new_generation)
    left = sorted(p.name for p in work.iterdir() if p.name.startswith("stem.g"))
    assert left == [f"stem.g{old_generation}.image", f"stem.g{old_generation}.wal",
                    f"stem.g{new_generation}.image", f"stem.g{new_generation}.wal"], left
    probe_after = ("SELECT id, name FROM accounts ORDER BY id",)
    with stem_server(binary, stem, identity) as server:
        reopened = answers(server, probe_after)
        assert reopened[0][-1] == ["10", "upgraded"], reopened
    copy = subprocess.run([str(binary), "--checkpoint-stem", str(stem), "--checkpoint-id", identity,
                           "--backup-to", str(work / "copy")], capture_output=True, text=True, timeout=120)
    assert copy.returncode == 0, copy.stderr
    with stem_server(binary, work / "copy", identity) as server:
        assert answers(server, probe_after) == reopened
    result["stem"] = {"from_generation": old_generation, "to_generation": new_generation, "online_backup": "equal"}
    return result


def download(root):
    system = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}[platform.system()]
    machine = {"AMD64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64", "ARM64": "aarch64"}[platform.machine()]
    asset = f"ramsql-0.4.9-{machine}-{system}" + (".zip" if system == "windows" else ".tar.gz")
    sums = urllib.request.urlopen(BASE_URL + "SHA256SUMS.txt", timeout=60).read().decode()
    expected = next(line.split()[0] for line in sums.splitlines() if line.split()[-1].lstrip("*") == asset)
    data = urllib.request.urlopen(BASE_URL + asset, timeout=300).read()
    assert hashlib.sha256(data).hexdigest() == expected, f"{asset}: checksum mismatch"
    name = "ramsql.exe" if system == "windows" else "ramsql"
    target = root / "ramsql-0.4.9" / name
    target.parent.mkdir(parents=True)
    if asset.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            member = next(m for m in archive.namelist() if m.endswith("/" + name))
            target.write_bytes(archive.read(member))
    else:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            member = next(m for m in archive.getmembers() if m.name.endswith("/" + name) and m.isfile())
            target.write_bytes(archive.extractfile(member).read())
    target.chmod(0o755)
    return target


def main():
    args = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1] / "sig-out" / "bin"
    suffix = ".exe" if os.name == "nt" else ""
    args.add_argument("--binary", type=Path, default=root / ("ramsql" + suffix))
    args.add_argument("--download", action="store_true")
    options = args.parse_args()
    binary = options.binary.resolve()
    output = Path(tempfile.mkdtemp(prefix="ramsql-upgrade-"))
    report = {"suite": "upgrade", "from": VERSIONS, "evidence_directory": str(output)}
    report["committed_fixtures"] = {version: check_fixture(binary, FIXTURES / f"upgrade-{version}", output / f"committed-{version}")
                                    for version in VERSIONS}
    if options.download:
        old = download(output)
        fresh = output / "fresh-fixture"
        made = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "make_upgrade_fixture.py"),
                               "--binary", str(old), "--output", str(fresh)], capture_output=True, text=True, timeout=600)
        assert made.returncode == 0, made.stderr
        report["downloaded_fixture"] = check_fixture(binary, fresh, output / "downloaded")
    report["pass"] = True
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
