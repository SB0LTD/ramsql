#!/usr/bin/env python3
"""Boot the full RAMSQL server as a native SB0X app under QEMU and test it as
the hosted server is tested: PostgreSQL clients over TCP with SCRAM and TLS,
a CancelRequest, concurrent clients, CHECKPOINT and an online backup, then a
hard kill and a reboot of the same disk that must keep every committed row.

DRAFT for the eventual CI shape. It needs pieces that are still being built:
  * a Galaxy/Nexus kernel image for QEMU virt that loads APP.SBX with
    profile=server (storage window + virtio-net), passed with --kernel;
  * the kernel lane's Boot Handoff Block argument block (APP.MFT `arg=` lines,
    see src/platform/sb0_entry.sig);
  * ZPM's SB0 platform backends (tcp_server, db_file with named extents,
    entropy, clock, page_region) and a ramsql.sbx that the Sig compiler can
    build (tools/build_sb0.py --format sb0x).
Without --kernel it skips with a clear message and exit status 0.

Disk layout (galaxy src/kernel/sb0_app_loader.sig, sb0_server_storage.sig):
  [FAT16 superfloppy volume: APP.SBX, APP.MFT][storage window, storage_mib]
The window's first extent directory is PROVISIONAL (seed_window below): it
must match ZPM db_file's SB0 backend once that lands.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

SECTOR = 512
FAT_VOLUME_BYTES = 64 * 1024 * 1024
WINDOW_MIB = 256
HOST_PORT = 15432
PASSWORD = "sb0-native-secret"
CHECKPOINT_ID = "5b0" + "0" * 29
GALAXY_IMAGE_CEILING = 16 * 1024 * 1024  # galaxy sb0_app_loader MAX_IMAGE_BYTES


def skip(report, reason):
    print(f"SKIP RAMSQL SB0X server: {reason}", flush=True)
    if report:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"suite": "sb0x-server", "status": "skipped", "reason": reason}, indent=2) + "\n",
                          encoding="utf-8")
    return 0


def short_name(name):
    stem, _, ext = name.upper().partition(".")
    if not 1 <= len(stem) <= 8 or len(ext) > 3:
        raise ValueError(f"not an 8.3 name: {name}")
    return stem.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")


def fat16_volume(files, volume_bytes=FAT_VOLUME_BYTES):
    """A FAT16 superfloppy (boot sector at LBA 0, as galaxy fat16.sig reads
    it) holding `files` ({8.3 name: bytes}) contiguously in the root."""
    spc, reserved, fats, root_entries = 8, 1, 2, 512
    total = volume_bytes // SECTOR
    root_sectors = root_entries * 32 // SECTOR
    fat_sectors = ((total // spc + 2) * 2 + SECTOR - 1) // SECTOR
    data_start = reserved + fats * fat_sectors + root_sectors
    clusters = (total - data_start) // spc
    if not 4085 <= clusters < 65525:
        raise ValueError("volume size is not FAT16")
    image = bytearray(volume_bytes)
    boot = bytearray(SECTOR)
    boot[0:3] = b"\xeb\x3c\x90"
    boot[3:11] = b"RAMSQL  "
    struct.pack_into("<HBHBHHBHHHII", boot, 11, SECTOR, spc, reserved, fats, root_entries,
                     total if total < 65536 else 0, 0xF8, fat_sectors, 63, 255, 0, total if total >= 65536 else 0)
    boot[36] = 0x80
    boot[38] = 0x29
    boot[39:43] = b"\x5b\x05\x00\x00"
    boot[43:54] = b"RAMSQL SB0 "
    boot[54:62] = b"FAT16   "
    boot[510:512] = b"\x55\xaa"
    image[0:SECTOR] = boot
    fat = bytearray(fat_sectors * SECTOR)
    struct.pack_into("<HH", fat, 0, 0xFFF8, 0xFFFF)
    root = bytearray(root_sectors * SECTOR)
    cluster_bytes = spc * SECTOR
    cluster = 2
    for index, (name, data) in enumerate(files.items()):
        count = max(1, (len(data) + cluster_bytes - 1) // cluster_bytes)
        if cluster + count - 2 > clusters:
            raise ValueError("FAT volume too small")
        for i in range(count):
            struct.pack_into("<H", fat, 2 * (cluster + i), 0xFFFF if i == count - 1 else cluster + i + 1)
        entry = short_name(name) + bytes([0x20]) + bytes(10) + struct.pack("<HHHI", 0, 0, cluster, len(data))
        root[32 * index:32 * index + 32] = entry
        offset = (data_start + (cluster - 2) * spc) * SECTOR
        image[offset:offset + len(data)] = data
        cluster += count
    for copy in range(fats):
        start = (reserved + copy * fat_sectors) * SECTOR
        image[start:start + len(fat)] = fat
    start = (reserved + fats * fat_sectors) * SECTOR
    image[start:start + len(root)] = root
    return bytes(image)


def seed_window(files, window_bytes):
    """PROVISIONAL named-extent directory for ZPM db_file's SB0 backend:
    "SB0W" u32 version=1, u32 count, then per file a 64-byte name (NUL padded),
    u64 offset, u64 length; payloads follow at 4 KiB alignment. Replace with
    ZPM's format (and its seeding tool) when the backend lands."""
    window = bytearray(window_bytes)
    header = bytearray(b"SB0W" + struct.pack("<II", 1, len(files)))
    offset = 64 * 1024
    for name, data in files.items():
        encoded = name.encode("utf-8")
        if len(encoded) > 63:
            raise ValueError("extent name too long")
        header += encoded.ljust(64, b"\0") + struct.pack("<QQ", offset, len(data))
        window[offset:offset + len(data)] = data
        offset = (offset + len(data) + 4095) // 4096 * 4096
    if len(header) > 64 * 1024:
        raise ValueError("too many seeded extents")
    window[:len(header)] = header
    return window


def manifest(arguments, window_mib=WINDOW_MIB):
    lines = ["name=ramsql", "profile=server", f"storage_mib={window_mib}"]
    for argument in arguments:
        if "\n" in argument or "\0" in argument:
            raise ValueError("arguments are single lines")
        lines.append(f"arg={argument}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_disk(path, image, arguments, seeded, window_mib=WINDOW_MIB):
    volume = fat16_volume({"APP.SBX": image, "APP.MFT": manifest(arguments, window_mib)})
    with path.open("wb") as file:
        file.write(volume)
        file.write(seed_window(seeded, window_mib * 1024 * 1024))


def rewrite_manifest(path, image, arguments, window_mib=WINDOW_MIB):
    """New APP.MFT for the next boot; the storage window is left as it is."""
    volume = fat16_volume({"APP.SBX": image, "APP.MFT": manifest(arguments, window_mib)})
    with path.open("r+b") as file:
        file.write(volume)


class Machine:
    """One QEMU virt boot of the kernel with the disk, serial on stdout."""

    def __init__(self, qemu, kernel, disk, log, port=HOST_PORT):
        self.command = [qemu, "-M", "virt", "-cpu", "cortex-a72", "-smp", "2", "-m", "2048", "-nographic",
                        "-kernel", str(kernel),
                        "-drive", f"if=none,format=raw,file={disk},id=disk0", "-device", "virtio-blk-device,drive=disk0",
                        "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{port}-:5432", "-device", "virtio-net-device,netdev=net0",
                        "-device", "virtio-rng-device"]
        self.log = log
        self.port = port
        self.process = None
        self.lines = []
        self.reader = None

    def __enter__(self):
        self.output = self.log.open("ab")
        self.process = subprocess.Popen(self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def _read(self):
        for line in self.process.stdout:
            self.output.write(line)
            self.output.flush()
            self.lines.append(line.decode("utf-8", "replace").rstrip())

    def wait_for(self, text, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in line for line in self.lines):
                return
            if self.process.poll() is not None:
                break
            time.sleep(0.2)
        raise AssertionError(f"no {text!r} on the serial console in {timeout} s (see {self.log})")

    def wait_port(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any("RAMSQL-SB0X-ERROR" in line for line in self.lines):
                raise AssertionError(f"server failed: {[l for l in self.lines if 'RAMSQL-SB0X' in l]}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1) as sock:
                    sock.sendall(bytes.fromhex("0000000804d2162f"))  # SSLRequest: QEMU accepts before the guest does
                    if sock.recv(1) in (b"S", b"N"):
                        return
            except OSError:
                pass
            time.sleep(0.5)
        raise AssertionError(f"PostgreSQL did not answer on port {self.port} in {timeout} s (see {self.log})")

    def wait_exit(self, timeout):
        self.wait_for("exited lifecycle=", timeout)

    def kill(self):
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=30)

    def __exit__(self, *exc):
        self.kill()
        if self.reader:
            self.reader.join(timeout=5)
        self.output.close()


def connect(psycopg, ca, **extra):
    return psycopg.connect(host="127.0.0.1", port=HOST_PORT, user="ramsql", password=PASSWORD, dbname="ramsql",
                           sslmode="verify-ca", sslrootcert=str(ca), connect_timeout=20, **extra)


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
    # Concurrent clients, each committing its own rows.
    workers, per_worker, errors = 8, 25, []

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
        assert distinct == 9, distinct
        counts["assertions"] += 2


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kernel", type=Path, default=os.environ.get("SB0_KERNEL"),
                        help="Galaxy/Nexus kernel image for QEMU virt that runs disk apps (profile=server)")
    parser.add_argument("--image", type=Path, help="prebuilt ramsql.sbx; otherwise tools/build_sb0.py builds one")
    parser.add_argument("--qemu", default=os.environ.get("SB0_QEMU", shutil.which("qemu-system-aarch64")))
    parser.add_argument("--sig", default=os.environ.get("SIG", "sig"))
    parser.add_argument("--sig-lib-dir", type=Path, default=os.environ.get("SIG_LIB_DIR"))
    parser.add_argument("--boot-timeout", type=float, default=180.0)
    parser.add_argument("--keep", type=Path, help="keep the disk and serial logs in this directory")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not args.kernel:
        return skip(args.report, "no SB0 kernel image (--kernel or SB0_KERNEL); the full-server SB0X boot needs the "
                                 "Galaxy server profile, the BHB argument block and ZPM's SB0 platform backends")
    if not args.kernel.is_file():
        raise SystemExit(f"kernel image not found: {args.kernel}")
    if not args.qemu:
        raise SystemExit("qemu-system-aarch64 not found (--qemu or SB0_QEMU)")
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
        ca, cert, key = identity(work)
        verifier = make_verifier(PASSWORD.encode(), os.urandom(16))
        seeded = {"ramsql.scram": verifier + b"\n", "server.der": cert.read_bytes(), "server.key": key.read_bytes()}
        common = ["--workers", "1", "--auth-user", "ramsql", "--auth-verifier-file", "ramsql.scram",
                  "--tls-cert-der", "server.der", "--tls-key-raw", "server.key"]
        disk = work / "disk.img"

        def boot(arguments, name):
            counts["boots"] += 1
            rewrite_manifest(disk, image, arguments) if disk.exists() else write_disk(disk, image, arguments, seeded)
            return Machine(args.qemu, args.kernel, disk, work / f"{counts['boots']:02d}-{name}.log")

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
                   "--checkpoint-id", CHECKPOINT_ID], "bootstrap") as machine:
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
        with boot(["--checkpoint-stem", "ramsql", "--checkpoint-id", CHECKPOINT_ID, "--backup-to", "backup"],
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
              "image_bytes": len(image), "kernel": str(args.kernel)}
    print(json.dumps(result), flush=True)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
