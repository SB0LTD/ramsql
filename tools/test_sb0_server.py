#!/usr/bin/env python3
"""Boot the full RAMSQL server as a native SB0X app on the Galaxy kernel in
QEMU and test it as the hosted server is tested: PostgreSQL clients over TCP
with SCRAM and TLS, a CancelRequest, concurrent clients, CHECKPOINT and an
online backup, then a hard kill (QEMU power-off) and a reboot of the same
disk that must keep every acknowledged row.

Inputs (Galaxy's server artifact, galaxy/scripts/build-server-artifact.sh):
  --stick        stick.img (UEFI loader + Galaxy kernel) the twin boots
  --galaxy-root  a Galaxy checkout, for galaxy/bench/qemu.sh (edk2 twin)
  --image        a prebuilt ramsql.sbx (else tools/build_sb0.py builds one)
Without --stick it skips with a clear message and exit status 0.

App disk (galaxy sb0_app_loader.sig, sb0_server_storage.sig): a 32 MiB FAT16
volume with APP.SBX and APP.MFT (profile=server, one arg= line per server
argument), then the storage window (the rest of the disk). The window holds
ZPM block_fs, the store db_file's SB0 backend mounts; the configuration files
the server opens by name (SCRAM verifier, TLS certificate and key) are seeded
with ZPM tools/sb0_block_fs_seed.sig, built from the pinned ZPM for the host.
Needs mkfs.fat and mtools, openssl and psycopg.
"""
import argparse
import json
import os
import re
import signal
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

FAT_VOLUME_MIB = 32
WINDOW_MIB = 480
HOST_PORT = 15432
PASSWORD = "sb0-native-secret"
CHECKPOINT_ID = "5b0" + "0" * 29
GALAXY_IMAGE_CEILING = 32 * 1024 * 1024  # galaxy sb0_app_loader: disk-app SB0X file


def skip(report, reason):
    print(f"SKIP RAMSQL SB0X server: {reason}", flush=True)
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"suite": "sb0x-server", "status": "skipped", "reason": reason}, indent=2) + "\n",
                          encoding="utf-8")
    return 0


def manifest(arguments):
    lines = ["name=ramsql", "profile=server"]
    for argument in arguments:
        if "\n" in argument or "\0" in argument:
            raise ValueError("arguments are single lines")
        lines.append(f"arg={argument}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_seed_tool(zpm, host_sig, work):
    """ZPM's block_fs seeder for the host, from the same ZPM as the image."""
    library = re.search(r'\.lib_dir = "((?:[^"\\]|\\.)*)"', subprocess.check_output([host_sig, "env"], text=True))
    if not library:
        raise RuntimeError("cannot find the host Sig library directory")
    lib = Path(re.sub(r"\\(.)", r"\1", library.group(1)))
    tool = work / "sb0_block_fs_seed"
    subprocess.run([host_sig, "build-exe", "-OReleaseSafe", "--dep", "sb0_block_fs", "--dep", "sig",
                    f"-Mroot={zpm / 'tools/sb0_block_fs_seed.sig'}",
                    f"-Msb0_block_fs={zpm / 'src/platform/sb0/block_fs.sig'}", f"-Msig={lib / 'sig/sig.sig'}",
                    f"-femit-bin={tool}"], check=True, cwd=work)
    return tool


def mtools(*command):
    subprocess.run(list(command), check=True, env={**os.environ, "MTOOLS_SKIP_CHECK": "1"})


def write_disk(path, work, image, arguments, seed_tool, seeded):
    window = WINDOW_MIB * 1024 * 1024
    with path.open("wb") as file:
        file.truncate((FAT_VOLUME_MIB + WINDOW_MIB) * 1024 * 1024)
    subprocess.run(["mkfs.fat", "-F", "16", "-n", "RAMSQL", str(path), str(FAT_VOLUME_MIB * 1024)], check=True,
                   stdout=subprocess.DEVNULL)
    (work / "APP.SBX").write_bytes(image)
    rewrite_manifest(path, work, arguments)
    mtools("mcopy", "-i", str(path), str(work / "APP.SBX"), "::APP.SBX")
    pairs = []
    for name, data in seeded.items():
        (work / f"seed-{name}").write_bytes(data)
        pairs.append(f"{name}={work / f'seed-{name}'}")
    head = work / "window-head.bin"
    head.unlink(missing_ok=True)
    subprocess.run([str(seed_tool), str(head), str(window), *pairs], check=True)
    with path.open("r+b") as file:
        file.seek(FAT_VOLUME_MIB * 1024 * 1024)
        file.write(head.read_bytes())


def rewrite_manifest(path, work, arguments):
    """New APP.MFT for the next boot; the storage window is left as it is."""
    (work / "APP.MFT").write_bytes(manifest(arguments))
    mtools("mcopy", "-o", "-i", str(path), str(work / "APP.MFT"), "::APP.MFT")


class Machine:
    """One boot of the Galaxy twin (galaxy/bench/qemu.sh: edk2, virtio-blk
    app disk, virtio-net with a host forward, 2 CPUs); serial in serial.log.
    kill() is a power cut: QEMU ends without a shutdown."""

    def __init__(self, galaxy, stick, disk, run, port=HOST_PORT):
        self.command = ["bash", str(galaxy / "galaxy/bench/qemu.sh"), "twin", str(stick), "--no-usb-input",
                        "--virtio-net", "--appdisk", str(disk)]
        self.env = {**os.environ, "RUN": str(run), "RTC_BASE": "utc", "SMP": os.environ.get("SB0_SMP", "2"),
                    "HOSTFWD": f",hostfwd=tcp:127.0.0.1:{port}-:5432"}
        self.run = run
        self.serial = run / "serial.log"
        self.port = port
        self.process = None

    def __enter__(self):
        self.run.mkdir(parents=True, exist_ok=True)
        self.serial.unlink(missing_ok=True)
        self.output = (self.run / "qemu.out").open("ab")
        self.process = subprocess.Popen(self.command, env=self.env, stdin=subprocess.DEVNULL, stdout=self.output,
                                        stderr=subprocess.STDOUT, start_new_session=True)
        return self

    def lines(self):
        try:
            return self.serial.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []

    def check_failed(self):
        failed = [line for line in self.lines() if "RAMSQL-SB0X-ERROR" in line]
        if failed:
            raise AssertionError(f"server failed: {failed} (see {self.serial})")

    def wait_for(self, text, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in line for line in self.lines()):
                return
            self.check_failed()
            if self.process.poll() is not None:
                break
            time.sleep(0.5)
        raise AssertionError(f"no {text!r} on the serial console in {timeout} s (see {self.serial})")

    def wait_port(self, timeout):
        # QEMU's user network accepts on the host before the guest does:
        # wait for the server's readiness line, then for an SSLRequest answer.
        self.wait_for("ready to accept connections", timeout)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                    sock.sendall(bytes.fromhex("0000000804d2162f"))  # SSLRequest
                    if sock.recv(1) in (b"S", b"N"):
                        return
            except OSError:
                pass
            time.sleep(0.5)
        raise AssertionError(f"PostgreSQL did not answer on port {self.port} (see {self.serial})")

    def kill(self):
        if self.process and self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=30)

    def __exit__(self, *exc):
        self.kill()
        self.output.close()


def connect(psycopg, ca, **extra):
    return psycopg.connect(host="127.0.0.1", port=HOST_PORT, user="ramsql", password=PASSWORD, dbname="ramsql",
                           sslmode="verify-ca", sslrootcert=str(ca), connect_timeout=20, **extra)


WORKERS = 4


def session_tests(psycopg, ca, counts):
    """SCRAM over TLS, a CancelRequest, concurrent clients and CHECKPOINT."""
    with connect(psycopg, ca, autocommit=True) as conn:
        assert conn.info.pgconn.ssl_in_use, "TLS was not negotiated"
        conn.execute("CREATE TABLE IF NOT EXISTS sb0_rows (id INTEGER PRIMARY KEY, worker INTEGER NOT NULL, note TEXT)")
        conn.execute("INSERT INTO sb0_rows VALUES (0, -1, 'first') ON CONFLICT (id) DO NOTHING")
        counts["assertions"] += 1
    # CancelRequest: a second TCP connection carrying the backend key.
    with connect(psycopg, ca, autocommit=True) as conn:
        cancelled = threading.Event()

        def cancel():
            time.sleep(1.0)
            conn.cancel_safe()
            cancelled.set()
        thread = threading.Thread(target=cancel)
        thread.start()
        try:
            conn.execute("SELECT pg_sleep(30)")
            raise AssertionError("pg_sleep was not cancelled")
        except psycopg.errors.QueryCanceled:
            counts["assertions"] += 1
        thread.join()
        assert cancelled.is_set()
    # Concurrent clients, each committing its own rows: four at once, with
    # the SB0 profile's six client slots (build_sb0.SB0_CAPACITY_ARGS).
    workers, per_worker, errors = WORKERS, 25, []

    def insert(worker):
        try:
            with connect(psycopg, ca, autocommit=True) as conn:
                for i in range(per_worker):
                    conn.execute("INSERT INTO sb0_rows VALUES (%s, %s, %s)", (1 + worker * per_worker + i, worker, f"w{worker}-{i}"))
        except Exception as error:  # noqa: BLE001 - report every worker's failure
            errors.append(f"worker {worker}: {error!r}")
    threads = [threading.Thread(target=insert, args=(w,)) for w in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not errors, errors
    with connect(psycopg, ca, autocommit=True) as conn:
        total = conn.execute("SELECT count(*) FROM sb0_rows").fetchone()[0]
        assert total == 1 + workers * per_worker, total
        conn.execute("CHECKPOINT")
        counts["assertions"] += 2
    return 1 + workers * per_worker


def verify_rows(psycopg, ca, expected, counts):
    with connect(psycopg, ca) as conn:
        total, distinct = conn.execute("SELECT count(*), count(DISTINCT worker) FROM sb0_rows").fetchone()
        assert total == expected, (total, expected)
        assert distinct == WORKERS + 1, distinct
        counts["assertions"] += 2


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stick", type=Path, default=os.environ.get("SB0_GALAXY_STICK"),
                        help="Galaxy server artifact stick.img (galaxy/scripts/build-server-artifact.sh)")
    parser.add_argument("--galaxy-root", type=Path, default=os.environ.get("SB0_GALAXY_ROOT"),
                        help="Galaxy checkout (galaxy/bench/qemu.sh)")
    parser.add_argument("--image", type=Path, help="prebuilt ramsql.sbx; otherwise tools/build_sb0.py builds one")
    parser.add_argument("--zpm-root", type=Path, help="ZPM source for the seed tool (default: the pinned archive)")
    parser.add_argument("--host-sig", default=os.environ.get("HOST_SIG", "sig"), help="Sig for host tools")
    parser.add_argument("--sig", default=os.environ.get("SIG", "sig"))
    parser.add_argument("--sig-lib-dir", type=Path, default=os.environ.get("SIG_LIB_DIR"))
    parser.add_argument("--boot-timeout", type=float, default=900.0)
    parser.add_argument("--keep", type=Path, help="keep the disk and serial logs in this directory")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not args.stick:
        return skip(args.report, "no Galaxy server artifact (--stick or SB0_GALAXY_STICK, from "
                                 "galaxy/scripts/build-server-artifact.sh)")
    if not args.stick.is_file():
        raise SystemExit(f"stick image not found: {args.stick}")
    if not args.galaxy_root or not (args.galaxy_root / "galaxy/bench/qemu.sh").is_file():
        raise SystemExit("--galaxy-root (or SB0_GALAXY_ROOT) must name a Galaxy checkout with galaxy/bench/qemu.sh")
    import psycopg  # noqa: E402 - only needed when the test runs
    from test_auth import make_verifier  # noqa: E402
    from test_postgres_tls import identity  # noqa: E402

    work = Path(tempfile.mkdtemp(prefix="ramsql-sb0-server-")) if not args.keep else args.keep.resolve()
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    counts = {"assertions": 0, "boots": 0}
    try:
        image_path = args.image
        if image_path is None:
            image_path = work / "ramsql.sbx"
            command = [sys.executable, str(ROOT / "tools/build_sb0.py"), "--format", "sb0x", "--app", "server",
                       "--output", str(image_path), "--sig", args.sig]
            if args.sig_lib_dir:
                command += ["--sig-lib-dir", str(args.sig_lib_dir)]
            subprocess.run(command, cwd=ROOT, check=True)
        image = image_path.read_bytes()
        assert image[:4] == b"SB0X", "not an SB0X image"
        if len(image) > GALAXY_IMAGE_CEILING:
            print(f"warning: ramsql.sbx is {len(image)} bytes, over the Galaxy loader's {GALAXY_IMAGE_CEILING}", flush=True)
        import build_sb0  # noqa: E402
        zpm = args.zpm_root.resolve() if args.zpm_root else build_sb0.resolve_zpm()
        seed_tool = build_seed_tool(zpm, args.host_sig, work)
        stick = work / "stick.img"
        shutil.copyfile(args.stick, stick)
        ca, cert, key = identity(work)
        verifier = make_verifier(PASSWORD.encode(), os.urandom(16))
        seeded = {"ramsql.scram": verifier + b"\n", "server.der": cert.read_bytes(), "server.key": key.read_bytes()}
        capacity = list(build_sb0.SB0_CAPACITY_ARGS)
        common = [*capacity, "--workers", "1", "--auth-user", "ramsql", "--auth-verifier-file", "ramsql.scram",
                  "--tls-cert-der", "server.der", "--tls-key-raw", "server.key"]
        disk = work / "disk.img"

        def boot(arguments, name):
            counts["boots"] += 1
            if disk.exists():
                rewrite_manifest(disk, work, arguments)
            else:
                write_disk(disk, work, image, arguments, seed_tool, seeded)
            return Machine(args.galaxy_root.resolve(), stick, disk, work / f"{counts['boots']:02d}-{name}")

        # 1. Durable WAL server: sessions, then a hard kill (no shutdown).
        with boot(["--serve", "--data", "ramsql.wal", "--create-data", *common], "wal") as machine:
            machine.wait_port(args.boot_timeout)
            expected = session_tests(psycopg, ca, counts)
            machine.kill()
        # 2. Reboot the same disk: every committed row is back.
        with boot(["--serve", "--data", "ramsql.wal", *common], "wal-reboot") as machine:
            machine.wait_port(args.boot_timeout)
            verify_rows(psycopg, ca, expected, counts)
        # 3. Checkpointed storage from that WAL (the process exits when done).
        with boot(["--data", "ramsql.wal", "--bootstrap-checkpoint", "--checkpoint-stem", "ramsql",
                   "--checkpoint-id", CHECKPOINT_ID, *capacity], "bootstrap") as machine:
            machine.wait_for("RAMSQL checkpoint bootstrap complete", args.boot_timeout)
        # 4. Serve from the checkpoint, CHECKPOINT, then kill.
        checkpointed = ["--serve", "--checkpoint-stem", "ramsql", "--checkpoint-id", CHECKPOINT_ID, *common]
        with boot(checkpointed, "checkpoint") as machine:
            machine.wait_port(args.boot_timeout)
            verify_rows(psycopg, ca, expected, counts)
            with connect(psycopg, ca, autocommit=True) as conn:
                conn.execute("CHECKPOINT")
            machine.kill()
        # 5. Online backup of the checkpointed database (a second process
        #    on a hosted system; its own boot here).
        with boot(["--checkpoint-stem", "ramsql", "--checkpoint-id", CHECKPOINT_ID, "--backup-to", "backup", *capacity],
                  "backup") as machine:
            machine.wait_for("RAMSQL online backup complete", args.boot_timeout)
        # 6. The backup serves the same rows.
        with boot(["--serve", "--checkpoint-stem", "backup", "--checkpoint-id", CHECKPOINT_ID, *common],
                  "backup-serve") as machine:
            machine.wait_port(args.boot_timeout)
            verify_rows(psycopg, ca, expected, counts)
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
    result = {"suite": "sb0x-server", "pass": True, "status": "passed", "boots": counts["boots"],
              "assertions": counts["assertions"], "seconds": round(time.monotonic() - started, 3),
              "image_bytes": len(image), "stick": str(args.stick)}
    print(json.dumps(result), flush=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
