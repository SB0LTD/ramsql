"""Power interruption, directory synchronization and storage device faults (Linux).

  sudo python3 tools/test_power_failure.py [--binary PATH] [--sections syscall,device,power]
      [--filesystems ext4,xfs] [--random-points N] [--require-log-writes] [--require-strace]
      [--report PATH]

A process kill keeps the OS page cache, so it proves nothing about a power cut.
These cases take the storage away underneath a running server instead. Every
case ends with a restart that must open the database and pass the same check:
each writer's committed transactions are exactly 1..k (no holes), every one
whole (three ledger rows and the head pointer that names it, or none of them),
k at least the last one acknowledged before the fault and at most the last
one sent. The workload commits from several connections while checkpoint
generations rotate (CHECKPOINT and background rotations on the checkpoint
worker, with retirement) and online backups copy them.

syscall  strace --inject (no LD_PRELOAD, the shipped binary unchanged), with
         no power loss, so every acknowledged commit must survive:
         * EIO from each directory fsync in turn. On Linux the database files
           are synced with fdatasync; fsync is used only on directories
           (zpm db_file syncParent after every create, rename and removal),
           so the n-th fsync is the n-th directory sync of that thread.
         * EIO from each rename in turn (generation image, WAL, manifest).
         * EIO from each fdatasync in turn (commit flush, image, new WAL).
         * EIO and ENOSPC from writes to the WAL and to the pending image.
         * The same faults in an online backup process: it must fail with a
           message, the server keeps running unharmed, and a backup whose
           manifest was published (renamed before the failed sync) opens.
         A fault the server reports as uncertain (writes disabled) must stop
         every later commit until restart.
device   loop device + device mapper (root): dm-flakey error_writes switched
         on at a random moment mid-workload (EIO for WAL appends, syncs and
         images; every commit after it fails, the writer fails closed),
         a full filesystem (ENOSPC for WAL appends, then for a checkpoint
         image: the rotation is deferred and its temporaries removed; on xfs
         the nearly full filesystem refuses the image file's creation), and
         power cuts by dm-flakey drop_writes at random moments of a
         free-running workload (the device silently loses every later write).
power    dm-log-writes records every write, flush and FUA of a workload from
         mkfs onward, with a mark after each batch of acknowledgements. The
         log is replayed into a fresh image up to every flush/FUA entry and
         to random entries between them (a power cut that lost a suffix of
         the writes not yet flushed, including renames whose directory sync
         had not happened); each image is mounted (journal recovery) and the
         server must open it with every commit acknowledged before the last
         mark. Online backups whose manifest exists must open too. Both the
         single-WAL (--data) and the checkpoint (--checkpoint-stem) layouts,
         on ext4 and xfs.

The format never refuses a power-cut state: recovery repairs a physically
incomplete final append. A refusal at any cut point is a failure, except
before the stem's first manifest is published (bootstrap), which is outside
the recorded window.
"""
import argparse
import errno
import json
import os
from pathlib import Path
import queue
import random
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

import test_server as wire
from postgres_profile import options as postgres_profile_options

IDENTITY = "00112233445566778899aabbccddeeff"
PARTS = 3
WIDTH = 120  # under -Dtext-bytes (128): the row stays inline
ROW_BUDGET = 600  # transactions per writer: 4 writers x 600 x PARTS fit --rows 8192
STORAGE = ("--rows", "8192", "--versions", "16384")
UNCERTAIN = "writes disabled"
LOG_FLUSH, LOG_FUA, LOG_DISCARD, LOG_MARK = 1, 2, 4, 8
LOG_MAGIC = 0x6a736677736872

assertions = 0
results = {"cases": [], "failures": []}


def check(condition, message):
    global assertions
    assertions += 1
    if not condition:
        raise AssertionError(message)


def privileged(*command, check_status=True, quiet=False):
    prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
    done = subprocess.run([*prefix, *map(str, command)], capture_output=True, text=True, timeout=120)
    if check_status and done.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, command))}: {done.stderr.strip() or done.stdout.strip()}")
    if not quiet and done.returncode != 0:
        print(f"  ({command[0]}: {done.stderr.strip()})")
    return done


# ---------------------------------------------------------------- server ---

class Server:
    """A RAMSQL server in its own process group (strace and the server die together)."""

    live = set()  # started and not yet killed: release() stops them before an unmount

    def __init__(self, binary, *, wal=None, stem=None, create=False, options=(), prefix=()):
        self.binary, self.wal, self.stem, self.create = binary, wal, stem, create
        self.options, self.prefix = tuple(options), tuple(prefix)
        self.process = None
        self.port = None
        self.stderr = []

    def command(self):
        base = [str(self.binary), "--serve", "--insecure-local", "--port", "0", "--idle-ms", "30000",
                "--max-clients", "16", *STORAGE]
        if self.stem is not None:
            base += ["--checkpoint-stem", str(self.stem), "--checkpoint-id", IDENTITY]
        else:
            base += ["--data", str(self.wal), *(["--create-data"] if self.create else [])]
        return [*self.prefix, *base, *postgres_profile_options(), *self.options]

    def start(self, timeout=40):
        """True when the listener is up; False when the process exited first."""
        self.process = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, bufsize=1, start_new_session=True)
        Server.live.add(self)
        lines = queue.Queue()

        def out():
            for line in self.process.stdout:
                lines.put(line)
            lines.put(None)

        def err():
            for line in self.process.stderr:
                self.stderr.append(line.rstrip())

        self.readers = [threading.Thread(target=out, daemon=True), threading.Thread(target=err, daemon=True)]
        for reader in self.readers:
            reader.start()
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                self.kill()
                raise AssertionError(f"server neither listened nor exited: {self.stderr[-5:]!r}")
            if line is None:
                self.process.wait(timeout=10)
                for reader in self.readers:
                    reader.join(timeout=2)
                return False
            match = re.fullmatch(r"RAMSQL postgres 127\.0\.0\.1:(\d+)\n", line)
            if match:
                self.port = int(match.group(1))
                return True

    def running(self):
        return self.process is not None and self.process.poll() is None

    def kill(self):
        Server.live.discard(self)
        if self.process is None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=20)
        for reader in self.readers:
            reader.join(timeout=2)
        self.process.stdout.close()
        self.process.stderr.close()

    def uncertain(self):
        return any(UNCERTAIN in line for line in self.stderr)

    def __enter__(self):
        check(self.start(), f"startup refused: {self.stderr[-5:]!r}")
        return self

    def __exit__(self, *_):
        self.kill()


def connect(port, timeout=10):
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    pg = wire.PG(sock)
    try:
        pg.startup()
    except BaseException:
        sock.close()
        raise
    return pg


def attempt(pg, sql):
    """('ok', rows) | ('error', sqlstate/message) | ('lost', reason)."""
    try:
        messages = pg.query(sql)
    except (OSError, EOFError, AssertionError) as exc:
        return "lost", str(exc)
    errors = wire.errors(messages)
    if errors:
        return "error", f"{errors[0].get('C')} {errors[0].get('M')}"
    if messages[-1] != (b"Z", b"I"):
        return "error", f"transaction status {messages[-1]!r}"
    return "ok", wire.rows(messages)


def run_sql(port, sql, expected=None):
    pg = connect(port)
    try:
        return wire.rows(pg.ok(sql, expected))
    finally:
        pg.close()


# ------------------------------------------------------------- workload ---

def schema_statements(writers):
    heads = ", ".join(f"({w}, 0)" for w in range(writers))
    return ["CREATE TABLE ledger (id INT PRIMARY KEY, writer INT, seq INT, part INT, pad TEXT)",
            "CREATE TABLE heads (writer INT PRIMARY KEY, seq INT)",
            f"INSERT INTO heads VALUES {heads}"]


def pad_text(writer, seq, width):
    return (f"w{writer}s{seq}-" * (width // 6 + 1))[:width]


def transaction(writer, seq, width):
    values = ", ".join(f"({(writer * 100000 + seq) * 4 + part}, {writer}, {seq}, {part}, '{pad_text(writer, seq, width)}')"
                       for part in range(PARTS))
    return (f"BEGIN; INSERT INTO ledger VALUES {values}; "
            f"UPDATE heads SET seq = {seq} WHERE writer = {writer}; COMMIT")


def verify_state(port, writers, required, sent, width, label):
    """Committed transactions are whole and exactly 1..k per writer."""
    ledger = run_sql(port, "SELECT writer, seq, part, pad FROM ledger ORDER BY id")
    heads = {int(w): int(s) for w, s in run_sql(port, "SELECT writer, seq FROM heads ORDER BY writer")}
    check(sorted(heads) == list(range(writers)), f"{label}: heads rows {sorted(heads)!r}")
    found = {}
    for writer, seq, part, pad in ledger:
        writer, seq, part = int(writer), int(seq), int(part)
        check(pad == pad_text(writer, seq, width), f"{label}: damaged row {writer}/{seq}/{part}")
        found.setdefault(writer, {}).setdefault(seq, set()).add(part)
    counts = {}
    for writer in range(writers):
        seqs = found.get(writer, {})
        k = len(seqs)
        check(sorted(seqs) == list(range(1, k + 1)), f"{label}: writer {writer} has holes {sorted(seqs)[:20]!r}")
        for seq, parts in seqs.items():
            check(parts == set(range(PARTS)), f"{label}: writer {writer} transaction {seq} torn: parts {sorted(parts)}")
        check(heads[writer] == k, f"{label}: writer {writer} head {heads[writer]} but {k} transactions")
        check(k >= required.get(writer, 0), f"{label}: writer {writer} lost acknowledged commits: "
                                            f"{k} recovered, {required.get(writer, 0)} acknowledged")
        check(k <= sent.get(writer, 0), f"{label}: writer {writer} has {k} transactions, only {sent.get(writer, 0)} sent")
        counts[writer] = k
    return counts


class Workload:
    """Writers commit consecutive transactions on their own connection until
    told to stop, they reach `limit`, or a commit is not acknowledged."""

    def __init__(self, port, writers, limit, width, start=None, pause=0.0):
        self.port, self.writers, self.limit, self.width, self.pause = port, writers, limit, width, pause
        self.lock = threading.Lock()
        self.acked = {w: (start or {}).get(w, 0) for w in range(writers)}
        self.sent = dict(self.acked)
        self.failures = {}
        self.ack_times = []
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=self.run, args=(w,), daemon=True) for w in range(writers)]

    def run(self, writer):
        try:
            pg = connect(self.port)
        except (OSError, EOFError, AssertionError) as exc:
            with self.lock:
                self.failures[writer] = ("lost", str(exc))
            return
        try:
            while not self.stop.is_set():
                with self.lock:
                    seq = self.sent[writer] + 1
                    if seq > self.limit:
                        return
                    self.sent[writer] = seq
                outcome, detail = attempt(pg, transaction(writer, seq, self.width))
                with self.lock:
                    if outcome != "ok":
                        self.failures[writer] = (outcome, detail)
                        return
                    self.acked[writer] = seq
                    self.ack_times.append(time.monotonic())
                if self.pause:
                    time.sleep(self.pause)
        finally:
            pg.close()

    def snapshot(self):
        with self.lock:
            return dict(self.acked)

    def start_all(self):
        for thread in self.threads:
            thread.start()
        return self

    def join(self, timeout=120):
        for thread in self.threads:
            thread.join(timeout=timeout)
            check(not thread.is_alive(), "a writer did not finish")


def prepare_database(binary, root, mode, writers):
    """A database on `root`: a single WAL, or a bootstrapped checkpoint stem."""
    root.mkdir(parents=True, exist_ok=True)
    wal = root / "ramsql.wal"
    with Server(binary, wal=wal, create=True, options=("--workers", "1")) as server:
        for sql in schema_statements(writers):
            run_sql(server.port, sql)
    if mode == "wal":
        return {"wal": wal}
    stem = root / "stem"
    done = subprocess.run([str(binary), "--data", str(wal), "--bootstrap-checkpoint", *STORAGE,
                           "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY],
                          capture_output=True, text=True, timeout=60)
    check(done.returncode == 0, f"bootstrap failed: {done.stderr}")
    wal.unlink()
    return {"stem": stem}


def backup(binary, stem, target, prefix=(), timeout=60):
    return subprocess.run([*prefix, str(binary), "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY,
                           *STORAGE, "--backup-to", str(target)], capture_output=True, text=True, timeout=timeout)


def manifest_of(stem):
    return Path(str(stem) + ".manifest")


def generation(stem):
    data = manifest_of(stem).read_bytes()
    check(len(data) == 160 and data[:8] == b"RAMSQLM1", f"manifest {data[:8]!r}")
    return struct.unpack_from("<Q", data, 48)[0]


def record(name, **details):
    results["cases"].append({"case": name, **details})


def case(name, body):
    """Run one case; a failed check is recorded and the run goes on."""
    try:
        body()
    except AssertionError as exc:
        results["failures"].append(f"{name}: {exc}")
        print(f"  FAIL {name}: {exc}")


# ------------------------------------------------------- syscall faults ---

def strace_prefix(trace, inject, log, path=None):
    command = ["strace", "-f", "-qq", "-y", "-o", str(log), "-e", f"trace={trace}"]
    if inject:
        command += ["-e", f"inject={inject}"]
    if path is not None:
        command += ["-P", str(path)]
    return command


def per_thread_calls(log, syscall):
    counts = {}
    for line in Path(log).read_text(errors="replace").splitlines():
        match = re.match(r"(\d+)\s+" + syscall + r"\(", line)
        if match:
            counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    return max(counts.values(), default=0)


SCRIPT_WRITERS = 1
SCRIPT_WIDTH = 120


def scripted_run(binary, root, prefix, options=()):
    """One connection: commits and CHECKPOINTs in a fixed order. Returns the
    server, the outcome of every step and the acknowledged count."""
    db = prepare_database(binary, root, "checkpoint", SCRIPT_WRITERS)
    server = Server(binary, stem=db["stem"], prefix=prefix,
                    options=("--workers", "1", "--checkpoint-keep", "2", *options))
    steps = []
    acked = 0
    sent = 0
    if not server.start():
        return db, server, steps, acked, sent, False
    try:
        pg = connect(server.port)
        try:
            for _ in range(4):
                for _ in range(2):
                    # A failed commit is retried with the same number: it was
                    # not acknowledged, so it may or may not have been logged,
                    # but a later acknowledged one must not leave a hole.
                    sent = acked + 1
                    outcome, detail = attempt(pg, transaction(0, sent, SCRIPT_WIDTH))
                    steps.append(("commit", outcome, detail if outcome != "ok" else ""))
                    if outcome == "ok":
                        acked = sent
                    elif outcome == "lost":
                        break
                if steps and steps[-1][1] == "lost":
                    break
                outcome, detail = attempt(pg, "CHECKPOINT")
                steps.append(("checkpoint", outcome, detail if outcome != "ok" else ""))
                if outcome == "lost":
                    break
        finally:
            pg.close()
        time.sleep(0.2)
    finally:
        server.kill()
    return db, server, steps, acked, sent, True


def judge_scripted(binary, name, db, server, steps, acked, sent, started):
    """No power loss here: every acknowledged commit must survive, and an
    uncertain fault must have stopped every later commit."""
    faults = [i for i, step in enumerate(steps) if step[1] != "ok"]
    if server.uncertain() and faults:
        later = [step for step in steps[faults[0] + 1:] if step[0] == "commit" and step[1] == "ok"]
        check(not later, f"{name}: commits acknowledged after writes were disabled: {steps!r}")
    if not started:
        check(server.process.returncode not in (0, None), f"{name}: startup exited 0 without listening")
        check(server.stderr, f"{name}: startup refused without a message")
    with Server(binary, stem=db["stem"], options=("--workers", "1")) as again:
        counts = verify_state(again.port, SCRIPT_WRITERS, {0: acked}, {0: sent}, SCRIPT_WIDTH, name)
        # The database stays writable after the restart.
        run_sql(again.port, transaction(0, counts[0] + 1, SCRIPT_WIDTH))
    pending = sorted(p.name for p in db["stem"].parent.iterdir() if p.name.endswith(".pending"))
    return {"steps": [f"{kind}:{outcome}" for kind, outcome, _ in steps], "acked": acked,
            "started": started, "uncertain": server.uncertain(),
            "errors": sorted({detail for _, outcome, detail in steps if outcome != "ok"})[:4],
            "server_errors": server.stderr[-3:], "pending_left": pending}


def syscall_faults(binary, scratch):
    if shutil.which("strace") is None:
        return False
    plans = []
    # Count each syscall on the busiest thread of an uninjected run.
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        root = Path(temporary)
        log = root / "count.strace"
        db, server, steps, acked, sent, started = scripted_run(
            binary, root / "db", strace_prefix("fsync,fdatasync,renameat,renameat2", None, log))
        check(started and all(step[1] == "ok" for step in steps), f"uninjected run failed: {steps!r} {server.stderr[-3:]!r}")
        counts = {name: per_thread_calls(log, name) for name in ("fsync", "fdatasync", "renameat2", "renameat")}
    # renameat2(NOREPLACE) publishes new files; renameat replaces the manifest.
    check(counts["fsync"] > 0 and counts["fdatasync"] > 0 and counts["renameat2"] > 0 and counts["renameat"] > 0,
          f"unexpected syscall counts {counts!r}")
    for k in range(1, counts["fsync"] + 1):
        plans.append((f"dir-fsync-eio#{k}", "fsync", f"fsync:error=EIO:when={k}", None))
    for call in ("renameat2", "renameat"):
        for k in range(1, counts[call] + 1):
            plans.append((f"{call}-eio#{k}", call, f"{call}:error=EIO:when={k}", None))
    for k in range(1, counts["fdatasync"] + 1):
        plans.append((f"fdatasync-eio#{k}", "fdatasync", f"fdatasync:error=EIO:when={k}", None))
    # Writes to one file only (-P): the WAL of the first two generations (the
    # second one's anchor, copied tail and commits) and the second
    # generation's pending image.
    for errno_name in ("EIO", "ENOSPC"):
        for wal in ("g1", "g2"):
            for k in (1, 2):  # the script appends two commits per generation
                plans.append((f"{wal}-wal-write-{errno_name.lower()}#{k}", "write", f"write:error={errno_name}:when={k}", f"stem.{wal}.wal"))
        for k in (1, 2):
            plans.append((f"image-write-{errno_name.lower()}#{k}", "write", f"write:error={errno_name}:when={k}", "stem.g2.image.pending"))
    print(f"syscall faults: {len(plans)} injections (per-thread counts {counts})")
    for name, trace, inject, path in plans:
        case(name, lambda: injected_run(binary, scratch, name, trace, inject, path))
    backup_faults(binary, scratch)
    return True


def injected_lines(log):
    """The faulted calls, with the file or directory each one touched."""
    found = []
    for line in Path(log).read_text(errors="replace").splitlines():
        if "(INJECTED)" in line:
            match = re.search(r"(\w+)\((?:AT_FDCWD, )?\d*<?([^>,]*)", line.split(None, 1)[1])
            found.append(f"{match.group(1)} {Path(match.group(2)).name}" if match else line)
    return found


def injected_run(binary, scratch, name, trace, inject, path):
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        root = Path(temporary) / "db"
        root.mkdir()
        log = Path(temporary) / "inject.strace"
        prefix = strace_prefix(trace, inject, log, None if path is None else root / path)
        db, server, steps, acked, sent, started = scripted_run(binary, root, prefix)
        detail = {"injected": injected_lines(log)}
        try:
            detail.update(judge_scripted(binary, name, db, server, steps, acked, sent, started))
        finally:
            record(name, section="syscall", **detail)
            print(f"  {name}: {', '.join(detail['injected']) or 'not reached'}: "
                  f"{' '.join(detail.get('steps', []))}{' UNCERTAIN' if server.uncertain() else ''}"
                  f"{'' if started else ' refused-start'} {server.stderr[-1:] if server.stderr else ''}")


def backup_faults(binary, scratch):
    """An online backup that meets a fault fails and publishes no manifest;
    the running server is unaffected; a backup that reports success opens."""
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        root = Path(temporary)
        (root / "src").mkdir()
        db = prepare_database(binary, root / "src", "checkpoint", SCRIPT_WRITERS)
        with Server(binary, stem=db["stem"], options=("--workers", "1")) as server:
            for seq in range(1, 5):
                run_sql(server.port, transaction(0, seq, SCRIPT_WIDTH))
            run_sql(server.port, "CHECKPOINT")
            run_sql(server.port, transaction(0, 5, SCRIPT_WIDTH))
            log = root / "count.strace"
            calls = ("fsync", "fdatasync", "renameat2", "renameat")
            done = backup(binary, db["stem"], root / "clean", strace_prefix(",".join(calls), None, log))
            check(done.returncode == 0, f"uninjected backup failed: {done.stderr}")
            counts = {name: per_thread_calls(log, name) for name in calls}
            plans = [(name, k) for name in calls for k in range(1, counts[name] + 1)]
            print(f"backup faults: {len(plans)} injections ({counts})")
            for index, (call, k) in enumerate(plans, 1):
                case(f"backup-{call}-eio#{k}", lambda: backup_case(binary, server, db, root, index, call, k))


def backup_case(binary, server, db, root, index, call, k):
    name = f"backup-{call}-eio#{k}"
    target = root / f"backup{index}"
    log = root / f"b{index}.strace"
    done = backup(binary, db["stem"], target, strace_prefix(call, f"{call}:error=EIO:when={k}", log))
    published = manifest_of(target).exists()
    print(f"  {name}: {', '.join(injected_lines(log))}: exit={done.returncode} "
          f"{done.stderr.strip().splitlines()[-1:] if done.stderr.strip() else ''} manifest={'yes' if published else 'no'}")
    if done.returncode == 0:
        # A fault the backup could not see (none here) would still have to open.
        with Server(binary, stem=target, options=("--workers", "1")) as copy:
            verify_state(copy.port, 1, {0: 5}, {0: 5}, SCRIPT_WIDTH, name)
    else:
        check(done.stderr.strip(), f"{name}: failed without a message")
        if published:
            # The manifest was renamed into place before the failed
            # directory sync: the copy is complete and must open.
            with Server(binary, stem=target, options=("--workers", "1")) as copy:
                verify_state(copy.port, 1, {0: 5}, {0: 5}, SCRIPT_WIDTH, name)
    check(server.running(), f"{name}: the server died")
    run_sql(server.port, "SELECT count(*) FROM ledger")
    record(name, section="syscall", status=done.returncode, published=published,
           injected=injected_lines(log), error=done.stderr.strip().splitlines()[-1:] if done.stderr.strip() else [])


# ----------------------------------------------------------- block devices ---

class Device:
    """A sparse file on a loop device under one device-mapper name."""

    def __init__(self, scratch, name, size_mb):
        self.name = name
        self.backing = Path(scratch) / f"{name}.img"
        with open(self.backing, "wb") as handle:
            handle.truncate(size_mb << 20)
        self.loop = privileged("losetup", "-f", "--show", self.backing).stdout.strip()
        self.sectors = int(privileged("blockdev", "--getsz", self.loop).stdout.strip())
        self.mapper = f"/dev/mapper/{name}"
        self.table(f"linear {self.loop} 0", create=True)

    def table(self, target, create=False):
        line = f"0 {self.sectors} {target}"
        if create:
            privileged("dmsetup", "create", self.name, "--table", line)
        else:
            privileged("dmsetup", "suspend", self.name)
            privileged("dmsetup", "load", self.name, "--table", line)
            privileged("dmsetup", "resume", self.name)

    def flakey(self, feature):
        # up 0 s, down 1 s: always down, so every write takes `feature`.
        self.table(f"flakey {self.loop} 0 0 1 1 {feature}")

    def healthy(self):
        self.table(f"linear {self.loop} 0")

    def remove(self):
        for _ in range(3):
            if privileged("dmsetup", "remove", "--retry", self.name, check_status=False, quiet=True).returncode == 0:
                break
            time.sleep(1.0)
        else:
            print(f"  (dmsetup remove {self.name}: still busy)")
        privileged("losetup", "-d", self.loop, check_status=False)
        self.backing.unlink(missing_ok=True)


def release(point, *devices):
    """Case teardown that also runs after a failed check: stop every server
    still running (an open WAL keeps the filesystem busy), unmount, then
    remove the devices."""
    for server in list(Server.live):
        server.kill()
    if point is not None and os.path.ismount(point):
        unmount(point)
    for device in devices:
        device.remove()


def mkfs(fs, device, size_args=()):
    if fs == "ext4":
        privileged("mkfs.ext4", "-q", "-F", "-m", "0", "-E", "nodiscard,lazy_itable_init=0,lazy_journal_init=0",
                   *size_args, device)
    else:
        privileged("mkfs.xfs", "-q", "-f", "-K", *size_args, device)


def mount(device, point):
    point.mkdir(parents=True, exist_ok=True)
    privileged("mount", device, point)
    privileged("chmod", "0777", point)


def unmount(point):
    for _ in range(50):
        if privileged("umount", point, check_status=False, quiet=True).returncode == 0:
            return
        time.sleep(0.1)
    privileged("umount", "-l", point)


def available_filesystems(requested):
    found = []
    supported = Path("/proc/filesystems").read_text()
    for fs in requested:
        if re.search(rf"\b{fs}\b", supported) and shutil.which(f"mkfs.{fs}"):
            found.append(fs)
    return found


def dm_target(name):
    privileged("modprobe", f"dm-{name}", check_status=False, quiet=True)
    targets = privileged("dmsetup", "targets", check_status=False, quiet=True).stdout
    return re.search(rf"^{name.replace('-', '[-_]')}\b", targets, re.M) is not None


class Background:
    """CHECKPOINT every `every` seconds and an online backup loop."""

    def __init__(self, binary, port, stem, backups_dir, mark=None, checkpoint_every=0.3, backup_every=0.6):
        self.binary, self.port, self.stem, self.backups_dir, self.mark = binary, port, stem, backups_dir, mark
        self.stop = threading.Event()
        self.backups = []  # (target, acked snapshot at start, completed ok, done mark)
        self.checkpoints = 0
        self.workload = None
        self.threads = [threading.Thread(target=self.checkpoints_loop, args=(checkpoint_every,), daemon=True),
                        threading.Thread(target=self.backup_loop, args=(backup_every,), daemon=True)]

    def checkpoints_loop(self, every):
        try:
            pg = connect(self.port)
        except (OSError, EOFError, AssertionError):
            return
        try:
            while not self.stop.wait(every):
                outcome, _ = attempt(pg, "CHECKPOINT")
                if outcome == "lost":
                    return
                if outcome == "ok":
                    self.checkpoints += 1
        finally:
            pg.close()

    def backup_loop(self, every):
        index = 0
        while not self.stop.wait(every):
            index += 1
            target = self.backups_dir / f"bk{index}"
            start = self.workload.snapshot()
            try:
                done = backup(self.binary, self.stem, target, timeout=30)
                ok = done.returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            mark = self.mark(f"b{index}") if (ok and self.mark) else None
            self.backups.append((target.name, start, ok, mark))

    def start(self, workload):
        self.workload = workload
        for thread in self.threads:
            thread.start()
        return self

    def finish(self):
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=60)


def device_faults(binary, scratch, filesystems):
    if not dm_target("flakey"):
        print("device faults: dm-flakey unavailable")
        return False
    for fs in filesystems:
        case(f"device-eio-{fs}", lambda: eio_mid_workload(binary, scratch, fs))
        case(f"device-enospc-wal-{fs}", lambda: enospc_wal(binary, scratch, fs))
        case(f"device-enospc-image-{fs}", lambda: enospc_image(binary, scratch, fs))
    return True


def fs_size(fs):
    return 320 if fs == "xfs" else 64


def eio_mid_workload(binary, scratch, fs, writers=4):
    """Writes start failing with EIO at a random moment while writers
    commit, checkpoints rotate and backups run."""
    rng = random.Random(f"eio-{fs}")
    for trial in range(2):
        name = f"device-eio-{fs}#{trial + 1}"
        device = Device(scratch, f"rqpf-eio-{os.getpid()}", fs_size(fs))
        point = Path(scratch) / "mnt-eio"
        try:
            mkfs(fs, device.mapper)
            mount(device.mapper, point)
            db = prepare_database(binary, point, "checkpoint", writers)
            server = Server(binary, stem=db["stem"], options=("--workers", "4", "--checkpoint-every", "40",
                                                              "--checkpoint-inline-rows", "0"))
            check(server.start(), f"{name}: startup refused {server.stderr[-3:]!r}")
            work = Workload(server.port, writers, ROW_BUDGET, WIDTH, pause=0.002).start_all()
            (point / "bk").mkdir()
            extra = Background(binary, server.port, db["stem"], point / "bk").start(work)
            time.sleep(rng.uniform(0.5, 2.0))
            before = work.snapshot()
            device.flakey("error_writes")
            switched = time.monotonic()
            time.sleep(2.0)
            work.stop.set()
            work.join()
            extra.finish()
            after = work.snapshot()
            late = sum(1 for t in work.ack_times if t > switched + 0.5)
            # The writer fails closed: a fresh commit is refused.
            outcome = "lost"
            if server.running():
                try:
                    pg = connect(server.port)
                    outcome, detail = attempt(pg, transaction(0, after[0] + 1, WIDTH))
                    pg.close()
                except (OSError, EOFError, AssertionError):
                    outcome = "lost"
            failures = dict(work.failures)
            server.kill()
            check(outcome != "ok", f"{name}: a commit was acknowledged with writes failing")
            check(late == 0, f"{name}: {late} commits acknowledged 0.5 s after writes began to fail")
            check(failures, f"{name}: no writer saw a failure")
            unmount(point)
            device.healthy()
            mount(device.mapper, point)
            # No write was dropped silently: every acknowledgement (also those
            # that completed just after the switch) must survive.
            with Server(binary, stem=db["stem"], options=("--workers", "1")) as again:
                counts = verify_state(again.port, writers, after, work.sent, WIDTH, name)
            record(name, section="device", acked_before=before, acked=after, recovered=counts,
                   writer_errors=sorted({v[0] + ':' + v[1][:60] for v in failures.values()}),
                   probe=outcome, server_errors=server.stderr[-3:], backups=len(extra.backups),
                   checkpoints=extra.checkpoints)
            print(f"  {name}: acked {sum(after.values())} (before switch {sum(before.values())}), "
                  f"probe {outcome}, recovered {sum(counts.values())}; {server.stderr[-1:]}")
        finally:
            release(point, device)


def fill(point, leave_bytes):
    """Fill the filesystem, then give back `leave_bytes`.

    Unbuffered writes: a buffered file keeps the bytes of a short write
    that hit ENOSPC and raises ENOSPC again when it is closed."""
    filler = point / "filler"
    fd = os.open(filler, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        for size in (1 << 16, 4096):
            block = b"\xa5" * size
            try:
                while os.write(fd, block) > 0:
                    pass
            except OSError as exc:
                check(exc.errno == errno.ENOSPC, f"fill: {exc}")
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)
    size = filler.stat().st_size
    os.truncate(filler, max(0, size - leave_bytes))
    os.sync()
    stat = os.statvfs(point)
    free = stat.f_bavail * stat.f_frsize
    check(free <= leave_bytes + (1 << 20), f"fill: {free} bytes still free, wanted about {leave_bytes}")
    return filler


def enospc_wal(binary, scratch, fs):
    """A single WAL on a full filesystem: the commit that cannot be appended
    fails, later commits are refused, a restart recovers every ack."""
    name = f"device-enospc-wal-{fs}"
    device = Device(scratch, f"rqpf-nospc-{os.getpid()}", fs_size(fs))
    point = Path(scratch) / "mnt-nospc"
    try:
        mkfs(fs, device.mapper)
        mount(device.mapper, point)
        db = prepare_database(binary, point, "wal", 1)
        server = Server(binary, wal=db["wal"], options=("--workers", "1"))
        check(server.start(), f"{name}: startup refused")
        fill(point, 192 << 10)
        work = Workload(server.port, 1, 100000, WIDTH).start_all()
        work.join(timeout=120)
        acked = work.snapshot()
        check(work.failures, f"{name}: the filesystem never filled")
        outcome, detail = work.failures[0]
        print(f"  {name}: commit {acked[0] + 1} failed: {outcome} {detail}")
        check(outcome == "error", f"{name}: failed commit was not reported as an error: {outcome} {detail}")
        probe = "lost"
        if server.running():
            pg = connect(server.port)
            probe, _ = attempt(pg, transaction(0, acked[0] + 1, 10))
            pg.close()
        server.kill()
        check(probe != "ok", f"{name}: a commit was acknowledged after the WAL append failed")
        # Restart on the still-full filesystem.
        started = Server(binary, wal=db["wal"], options=("--workers", "1"))
        opened_full = started.start()
        if opened_full:
            counts = verify_state(started.port, 1, acked, work.sent, WIDTH, name)
            started.kill()
        (point / "filler").unlink()
        with Server(binary, wal=db["wal"], options=("--workers", "1")) as again:
            counts = verify_state(again.port, 1, acked, work.sent, WIDTH, name)
            run_sql(again.port, transaction(0, counts[0] + 1, WIDTH))
        record(name, section="device", acked=acked[0], error=detail, probe=probe, opened_while_full=opened_full,
               refusal_while_full=started.stderr[-2:] if not opened_full else [], server_errors=server.stderr[-2:])
        print(f"  {name}: {acked[0]} acked, then {detail!r}; probe {probe}; reopened while full: {opened_full}")
    finally:
        release(point, device)


def enospc_image(binary, scratch, fs):
    """No room for a checkpoint image: the rotation is deferred, its
    temporaries removed, commits continue on the selected WAL."""
    name = f"device-enospc-image-{fs}"
    device = Device(scratch, f"rqpf-img-{os.getpid()}", fs_size(fs))
    point = Path(scratch) / "mnt-img"
    try:
        mkfs(fs, device.mapper)
        mount(device.mapper, point)
        db = prepare_database(binary, point, "checkpoint", 1)
        width = WIDTH
        with Server(binary, stem=db["stem"], options=("--workers", "1")) as server:
            for seq in range(1, 401):
                run_sql(server.port, transaction(0, seq, width))
            # One generation with room to spare gives the size of an image.
            run_sql(server.port, "CHECKPOINT")
        image_bytes = Path(f"{db['stem']}.g{generation(db['stem'])}.image").stat().st_size
        for inline in ("0", "100000"):
            label = f"{name}-{'worker' if inline == '0' else 'inline'}"
            before = generation(db["stem"])
            server = Server(binary, stem=db["stem"], options=("--workers", "1", "--checkpoint-inline-rows", inline))
            check(server.start(), f"{label}: startup refused {server.stderr[-3:]!r}")
            seq = run_sql(server.port, "SELECT seq FROM heads")[0][0]
            seq = int(seq)
            # Room for the new WAL and half the image.
            filler = fill(point, image_bytes // 2)
            seq += 1
            run_sql(server.port, transaction(0, seq, width))
            outcome, detail = attempt(conn := connect(server.port), "CHECKPOINT")
            conn.close()
            time.sleep(1.0)
            seq += 1
            after = attempt(conn := connect(server.port), transaction(0, seq, width))
            conn.close()
            if after[0] != "ok":
                seq -= 1
            server.kill()
            check(generation(db["stem"]) == before, f"{label}: a generation was selected without room for its image")
            check(not server.uncertain(), f"{label}: image failure disabled writes: {server.stderr[-2:]!r}")
            leftovers = sorted(p.name for p in point.iterdir() if p.name.endswith(".pending")
                               or re.search(rf"\.g{before + 1}\.(image|wal)$", p.name))
            check(not leftovers, f"{label}: failed rotation left {leftovers!r}")
            filler.unlink()
            with Server(binary, stem=db["stem"], options=("--workers", "1")) as again:
                counts = verify_state(again.port, 1, {0: seq}, {0: seq + 1}, width, label)
                run_sql(again.port, "CHECKPOINT")
                deadline = time.monotonic() + 30
                while generation(db["stem"]) == before and time.monotonic() < deadline:
                    run_sql(again.port, transaction(0, counts[0] + 1, width))
                    counts[0] += 1
                    run_sql(again.port, "CHECKPOINT")
                    time.sleep(0.2)
                check(generation(db["stem"]) > before, f"{label}: CHECKPOINT did not publish once space returned")
            record(label, section="device", checkpoint=outcome, notice=server.stderr[-2:], commit_after=after[0])
            print(f"  {label}: CHECKPOINT {outcome} {detail if outcome != 'ok' else ''}; notice {server.stderr[-1:]}; "
                  f"commit after: {after[0]}")
    finally:
        release(point, device)


# ------------------------------------------------------------ power cuts ---

def run_workload(binary, point, mode, writers, txns, width, mark):
    """The recorded workload. Returns acknowledgement bookkeeping."""
    db = prepare_database(binary, point, mode, writers)
    mark("setup")
    options = ("--workers", "4")
    if mode == "checkpoint":
        options += ("--checkpoint-every", "30", "--checkpoint-inline-rows", "0")
    server = Server(binary, **({"stem": db["stem"]} if mode == "checkpoint" else {"wal": db["wal"]}), options=options)
    check(server.start(), f"workload startup refused {server.stderr[-3:]!r}")
    # Checkpoint mode is paced (about 2.5 s) so rotations and backups overlap the commits.
    work = Workload(server.port, writers, txns, width, pause=0.1 if mode == "checkpoint" else 0.0)
    marks = {}
    stop_marks = threading.Event()

    def marker():
        index = 0
        while not stop_marks.wait(0.03):
            index += 1
            snapshot = work.snapshot()
            mark(f"a{index}")
            marks[f"a{index}"] = snapshot

    extra = None
    if mode == "checkpoint":
        (point / "bk").mkdir()
        extra = Background(binary, server.port, db["stem"], point / "bk", mark=mark)
    thread = threading.Thread(target=marker, daemon=True)
    work.start_all()
    if extra:
        extra.start(work)
    thread.start()
    work.join(timeout=300)
    if extra:
        extra.finish()
    stop_marks.set()
    thread.join()
    final = work.snapshot()
    mark("final")
    marks["final"] = final
    check(not work.failures, f"workload failed: {work.failures!r} {server.stderr[-3:]!r}")
    server.kill()
    return {"db": db, "marks": marks, "sent": dict(work.sent), "final": final,
            "backups": extra.backups if extra else [], "checkpoints": extra.checkpoints if extra else 0}


def parse_log(path):
    """dm-log-writes: superblock at sector 0, then entries, each one
    logical block of header followed by its data blocks."""
    entries = []
    with open(path, "rb") as log:
        super_block = log.read(32)
        magic, version, count, sector_size = struct.unpack_from("<QQQI", super_block)
        check(magic == LOG_MAGIC and version == 1, f"not a dm-log-writes log: {magic:#x}")
        offset = sector_size
        for _ in range(count):
            log.seek(offset)
            header = log.read(sector_size)
            sector, sectors, flags, data_len = struct.unpack_from("<QQQQ", header)
            mark_name = header[32:32 + data_len].decode() if flags & LOG_MARK else None
            data_at = offset + sector_size
            entries.append((sector, sectors, flags, data_at, mark_name))
            offset = data_at + (0 if flags & LOG_DISCARD else sectors * sector_size)
    return entries, sector_size


class Replay:
    def __init__(self, log_path, image, size, entries, sector_size):
        self.log = open(log_path, "rb")
        self.entries, self.sector_size = entries, sector_size
        self.image = open(image, "wb+")
        self.image.truncate(size)
        self.next = 0

    def advance(self, through):
        while self.next <= through:
            sector, sectors, flags, data_at, mark_name = self.entries[self.next]
            if mark_name is None and sectors:
                length = sectors * self.sector_size
                if flags & LOG_DISCARD:
                    data = bytes(length)
                else:
                    self.log.seek(data_at)
                    data = self.log.read(length)
                self.image.seek(sector * self.sector_size)
                self.image.write(data)
            self.next += 1
        self.image.flush()

    def close(self):
        self.log.close()
        self.image.close()


def power_cuts(binary, scratch, filesystems, random_points, max_points):
    if not dm_target("log-writes"):
        return False
    for fs in filesystems:
        for mode in ("wal", "checkpoint"):
            replay_case(binary, scratch, fs, mode, random_points, max_points)
    return True


def replay_case(binary, scratch, fs, mode, random_points, max_points):
    name = f"power-{mode}-{fs}"
    writers, txns, width = (4, 15, WIDTH) if mode == "wal" else (4, 25, WIDTH)
    size_mb = fs_size(fs)
    work_dir = Path(tempfile.mkdtemp(dir=scratch, prefix="pc-"))
    data = Device(work_dir, f"rqpf-data-{os.getpid()}", size_mb)
    log_device = Device(work_dir, f"rqpf-log-{os.getpid()}", 2048)
    lw = f"rqpf-lw-{os.getpid()}"
    point = work_dir / "mnt"
    created = False
    started = time.monotonic()
    try:
        privileged("dmsetup", "create", lw, "--table", f"0 {data.sectors} log-writes {data.mapper} {log_device.mapper}")
        created = True

        def mark(label):
            privileged("dmsetup", "message", lw, "0", "mark", label)
            return label

        mkfs(fs, f"/dev/mapper/{lw}")
        mount(f"/dev/mapper/{lw}", point)
        recorded = run_workload(binary, point, mode, writers, txns, width, mark)
        unmount(point)
        # A mark rewrites the log superblock with the final entry count.
        mark("end")
        privileged("dmsetup", "remove", "--retry", lw)
        created = False
        log_copy = work_dir / "log.bin"
        privileged("dd", f"if={log_device.mapper}", f"of={log_copy}", "bs=4M", "conv=sparse", "status=none")
        privileged("chmod", "0644", log_copy)
    finally:
        release(point)
        if created:
            privileged("dmsetup", "remove", "--retry", lw, check_status=False)
        data.remove()
        log_device.remove()
    record_seconds = time.monotonic() - started
    replay_log(binary, name, mode, work_dir, log_copy, recorded, size_mb, writers, width,
               random_points, max_points, started, record_seconds)


def replay_log(binary, name, mode, work_dir, log_copy, recorded, size_mb, writers, width,
               random_points, max_points, started, record_seconds):
    entries, sector_size = parse_log(log_copy)
    names = {entry[4]: i for i, entry in enumerate(entries) if entry[4] is not None}
    setup = names["setup"]
    flushes = [i for i in range(setup + 1, len(entries)) if entries[i][2] & (LOG_FLUSH | LOG_FUA)]
    others = [i for i in range(setup + 1, len(entries)) if not entries[i][2] & (LOG_FLUSH | LOG_FUA | LOG_MARK)]
    rng = random.Random(name)
    chosen = flushes
    if len(flushes) > max_points:
        step = len(flushes) / max_points
        chosen = sorted({flushes[int(i * step)] for i in range(max_points)} | {flushes[-1]})
    extra = sorted(rng.sample(others, min(random_points, len(others))))
    points = sorted(set(chosen) | set(extra) | {len(entries) - 1})
    print(f"{name}: {len(entries)} log entries, {len(flushes)} flush/FUA after setup; replaying {len(points)} cut points "
          f"({len(chosen)} flush, {len(extra)} random); workload acked {sum(recorded['final'].values())}, "
          f"{recorded['checkpoints']} CHECKPOINTs, {sum(1 for b in recorded['backups'] if b[2])} backups; "
          f"recorded in {record_seconds:.1f} s")
    image = work_dir / "replay.img"
    scratch_image = work_dir / "cut.img"
    replay = Replay(log_copy, image, size_mb << 20, entries, sector_size)
    replay.advance(setup)
    last_mark = None
    backup_done = {b[3]: b for b in recorded["backups"] if b[3]}
    completed_backups = []
    generations = set()
    failures = 0
    checked = 0
    try:
        for cut in points:
            for i in range(replay.next, cut + 1):
                label = entries[i][4]
                if label in recorded["marks"]:
                    last_mark = label
                if label in backup_done:
                    completed_backups.append(backup_done[label])
            replay.advance(cut)
            required = recorded["marks"].get(last_mark, {}) if last_mark else {}
            shutil.copyfile(image, scratch_image)
            loop = privileged("losetup", "-f", "--show", scratch_image).stdout.strip()
            mounted = Path(work_dir) / "cut"
            try:
                mount(loop, mounted)
                label = f"{name}@{cut}"
                try:
                    db = {k: mounted / v.name for k, v in recorded["db"].items()}
                    server = Server(binary, options=("--workers", "1"), **db)
                    if not server.start():
                        raise AssertionError(f"{label}: recovery refused: {server.stderr[-3:]!r}")
                    try:
                        verify_state(server.port, writers, required, recorded["sent"], width, label)
                    finally:
                        server.kill()
                    if mode == "checkpoint":
                        generations.add(generation(db["stem"]))
                        verify_backups(binary, mounted, completed_backups, recorded, writers, width, label)
                    checked += 1
                except AssertionError as exc:
                    failures += 1
                    results["failures"].append(str(exc))
                    print(f"  FAIL {exc}")
                    if failures >= 5:
                        raise
            finally:
                if os.path.ismount(mounted):
                    unmount(mounted)
                privileged("losetup", "-d", loop, check_status=False)
    finally:
        replay.close()
        shutil.rmtree(work_dir, ignore_errors=True)
    seconds = time.monotonic() - started
    record(name, section="power", entries=len(entries), flush_points=len(flushes), checked_flush=len(chosen),
           random_points=len(extra), cut_points=len(points), passed=checked, failed=failures,
           acked=sum(recorded["final"].values()), checkpoints=recorded["checkpoints"],
           backups=sum(1 for b in recorded["backups"] if b[2]), generations=sorted(generations), seconds=round(seconds, 1))
    print(f"  {name}: {checked}/{len(points)} cut points recovered, generations seen {sorted(generations)[:12]}, "
          f"{seconds:.0f} s")
    check(failures == 0, f"{name}: {failures} cut points failed")


def verify_backups(binary, mounted, completed, recorded, writers, width, label):
    """The newest backup completed before the cut must open; so must the
    newest one whose manifest exists (published but not yet reported)."""
    candidates = []
    if completed:
        candidates.append((completed[-1][0], completed[-1][1], True))
    published = sorted((p for p in (mounted / "bk").glob("bk*.manifest")),
                       key=lambda p: int(re.search(r"bk(\d+)", p.name).group(1))) if (mounted / "bk").exists() else []
    if published and (not candidates or published[-1].name != candidates[0][0] + ".manifest"):
        name = published[-1].name[:-len(".manifest")]
        start = next((b[1] for b in recorded["backups"] if b[0] == name), {})
        candidates.append((name, start, False))
    for name, start, finished in candidates:
        stem = mounted / "bk" / name
        check(manifest_of(stem).exists(), f"{label}: completed backup {name} lost its manifest")
        server = Server(binary, stem=stem, options=("--workers", "1"))
        check(server.start(), f"{label}: backup {name} refused: {server.stderr[-3:]!r}")
        try:
            verify_state(server.port, writers, start, recorded["sent"], width, f"{label} backup {name}")
        finally:
            server.kill()


# --------------------------------------------------------- flakey cuts ---

def flakey_power_cuts(binary, scratch, filesystems, trials):
    """Without dm-log-writes: drop every write from a random moment on."""
    for fs in filesystems:
        for mode in ("wal", "checkpoint"):
            rng = random.Random(f"drop-{fs}-{mode}")
            for trial in range(trials):
                name = f"power-drop-{mode}-{fs}#{trial + 1}"
                device = Device(scratch, f"rqpf-drop-{os.getpid()}", fs_size(fs))
                point = Path(scratch) / "mnt-drop"
                try:
                    mkfs(fs, device.mapper)
                    mount(device.mapper, point)
                    writers = 4
                    db = prepare_database(binary, point, mode, writers)
                    options = ("--workers", "4")
                    if mode == "checkpoint":
                        options += ("--checkpoint-every", "40", "--checkpoint-inline-rows", "0")
                    server = Server(binary, options=options, **db)
                    check(server.start(), f"{name}: startup refused")
                    work = Workload(server.port, writers, ROW_BUDGET, WIDTH).start_all()
                    extra = None
                    if mode == "checkpoint":
                        (point / "bk").mkdir()
                        extra = Background(binary, server.port, db["stem"], point / "bk").start(work)
                    time.sleep(rng.uniform(0.3, 2.5))
                    required = work.snapshot()
                    done_backups = [b for b in (extra.backups if extra else []) if b[2]]
                    device.flakey("drop_writes")
                    time.sleep(0.3)
                    work.stop.set()
                    server.kill()
                    work.join()
                    if extra:
                        extra.finish()
                    unmount(point)
                    device.healthy()
                    mount(device.mapper, point)
                    server = Server(binary, options=("--workers", "1"), **db)
                    check(server.start(), f"{name}: recovery refused: {server.stderr[-3:]!r}")
                    try:
                        counts = verify_state(server.port, writers, required, work.sent, WIDTH, name)
                    finally:
                        server.kill()
                    if done_backups:
                        verify_backups(binary, point, done_backups, {"backups": extra.backups, "sent": work.sent},
                                       writers, WIDTH, name)
                    record(name, section="power", required=sum(required.values()), recovered=sum(counts.values()),
                           acked_total=sum(work.snapshot().values()), backups=len(done_backups))
                    print(f"  {name}: cut after {sum(required.values())} acks; recovered {sum(counts.values())}")
                finally:
                    release(point, device)


# ------------------------------------------------------------------ main ---

def main():
    parser = argparse.ArgumentParser()
    suffix = ".exe" if os.name == "nt" else ""
    parser.add_argument("--binary", type=Path, default=Path(__file__).resolve().parents[1] / "sig-out" / "bin" / f"ramsql{suffix}")
    parser.add_argument("--sections", default="syscall,device,power")
    parser.add_argument("--filesystems", default="ext4,xfs")
    parser.add_argument("--random-points", type=int, default=25, help="random cut points between flushes, per case")
    parser.add_argument("--max-points", type=int, default=150, help="flush/FUA cut points per case before sampling")
    parser.add_argument("--drop-trials", type=int, default=3, help="dm-flakey drop_writes power cuts per case")
    parser.add_argument("--require-log-writes", action="store_true")
    parser.add_argument("--require-strace", action="store_true")
    parser.add_argument("--scratch", type=Path, default=None)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        print("power-failure qualification runs on Linux only")
        return
    binary = args.binary.resolve()
    check(binary.exists(), f"missing {binary}")
    sections = set(args.sections.split(","))
    scratch = Path(tempfile.mkdtemp(prefix="ramsql-power-", dir=args.scratch))
    os.chmod(scratch, 0o777)
    started = time.monotonic()
    ran = []
    try:
        if "syscall" in sections:
            if syscall_faults(binary, scratch):
                ran.append("syscall")
            else:
                check(not args.require_strace, "strace is required")
                print("syscall faults skipped: strace not installed")
        privileged_ok = os.geteuid() == 0 or subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
        filesystems = available_filesystems(args.filesystems.split(","))
        if ("device" in sections or "power" in sections) and not privileged_ok:
            check(not args.require_log_writes, "root is required for block-device cases")
            print("device and power cases skipped: not root and no passwordless sudo")
        elif "device" in sections or "power" in sections:
            check(filesystems, f"none of {args.filesystems} available")
            if "device" in sections:
                if device_faults(binary, scratch, filesystems):
                    ran.append("device")
            if "power" in sections:
                if power_cuts(binary, scratch, filesystems, args.random_points, args.max_points):
                    ran.append("power")
                else:
                    check(not args.require_log_writes, "dm-log-writes is required")
                    print("dm-log-writes unavailable: power cuts by dm-flakey drop_writes only")
                # Cuts at random moments of a free-running workload, beside the replayed log.
                if dm_target("flakey"):
                    flakey_power_cuts(binary, scratch, filesystems, args.drop_trials)
                    ran.append("power-drop")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    seconds = time.monotonic() - started
    summary = {"sections": ran, "filesystems": filesystems if "device" in ran or "power" in ran else [],
               "assertions": assertions, "seconds": round(seconds, 1), **results}
    if args.report:
        args.report.write_text(json.dumps(summary, indent=2) + "\n")
    check(not results["failures"], f"{len(results['failures'])} failures")
    print(f"power-failure qualification: {', '.join(ran) or 'nothing'} passed; {len(results['cases'])} cases, "
          f"{assertions} assertions, {seconds:.0f} s")


if __name__ == "__main__":
    main()
