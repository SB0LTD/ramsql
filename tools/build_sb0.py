#!/usr/bin/env python3
"""Build real native SB0X/SB0K images from the explicit verified ZPM pin.

SB0X (`--app server`, the default) compiles src/main.sig, the server hosted
builds run, with the module graph build.sig gives it and a capacity profile
sized for the native target. SB0K, and SB0X `--app channel`, compile
src/platform/sb0_app.sig: the trusted, memory-only PostgreSQL session over a
delegated channel (SB0X) or the PL011 UART (the SB0K UART boot profile).
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def dependency():
    text = (ROOT / "build.sig.zon").read_text(encoding="utf-8")
    match = re.search(r'\.zpm\s*=\s*\.\{\s*\.url\s*=\s*"([^"]+)"\s*,\s*\.hash\s*=\s*"([0-9a-f]{64})"', text)
    if not match:
        raise RuntimeError("native releases require an explicit ZPM archive URL and SHA-256")
    url, digest = match.groups()
    revision = re.search(r"/archive/([0-9a-f]{40})\.tar\.gz$", url)
    if not revision:
        raise RuntimeError("ZPM archive URL must pin a full Git commit")
    return url, digest, revision.group(1)


def resolve_zpm(override=None, unverified=None):
    url, digest, revision = dependency()
    if override:
        source = Path(override).resolve()
        actual = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        if actual != revision:
            raise RuntimeError(f"--zpm-root HEAD {actual} differs from manifest pin {revision}")
        tracked = subprocess.check_output(["git", "-C", str(source), "diff", "--name-only", "HEAD", "--", "src"], text=True).strip()
        if tracked:
            raise RuntimeError("--zpm-root has modified tracked source; build the verified archive instead")
        return source
    if unverified:
        # Development only: a ZPM source tree as it is (no git, no pin check).
        return Path(unverified).resolve()
    cache = ROOT / ".sig-cache" / "native-dependencies" / digest
    archive = cache / "zpm.tar.gz"
    source = cache / f"zpm-{revision}"
    cache.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        temporary = cache / "zpm.tar.gz.download"
        urllib.request.urlretrieve(url, temporary)
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != digest:
            raise RuntimeError("ZPM archive SHA-256 mismatch")
        temporary.replace(archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise RuntimeError("cached ZPM archive SHA-256 mismatch")
    if not source.exists():
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                target = (cache / member.name).resolve()
                if not target.is_relative_to(cache.resolve()) or member.issym() or member.islnk():
                    raise RuntimeError("unsafe path in dependency archive")
            tar.extractall(cache, filter="data")
    if not source.is_dir():
        raise RuntimeError("unexpected ZPM archive layout")
    return source


# Named modules of the hosted `ramsql` compile step (build.sig), with the
# named imports each one makes. ZPM paths are relative to the pinned archive.
SERVER_MODULES = {
    "sql": ("src/core/sql.sig", ("unicode", "sig_mem")),
    # sql's normalize() tables.
    "unicode": ("src/core/unicode/unicode.sig", ()),
    "postgres": ("src/db/postgres.sig", ("scram", "sql")),
    "mysql": ("src/db/mysql.sig", ("scram",)),
    "tds": ("src/db/tds.sig", ("scram",)),
    "tcp_server": ("src/platform/tcp_server.sig", ()),
    "tcp_client": ("src/platform/tcp_client.sig", ("tcp_server",)),
    "process_lifecycle": ("src/platform/process_lifecycle.sig", ()),
    "db_store": ("src/db/store.sig", ()),
    "database_registry": ("src/db/database_registry.sig", ()),
    "scram": ("src/db/scram.sig", ()),
    "durable_log": ("src/db/durable_log.sig", ()),
    "snapshot_envelope": ("src/db/snapshot_envelope.sig", ()),
    "checkpoint_manifest": ("src/db/checkpoint_manifest.sig", ()),
    "db_file": ("src/platform/db_file.sig", ()),
    "entropy": ("src/platform/entropy.sig", ()),
    "wall_clock": ("src/platform/wall_clock.sig", ()),
    "page_region": ("src/platform/page_region.sig", ()),
    "worker_thread": ("src/platform/worker_thread.sig", ()),
    "lane_pool": ("src/platform/lane_pool.sig", ("worker_thread",)),
    "resource_observation": ("src/core/resource_observation.sig", ()),
    "resource_budget": ("src/core/resource_budget.sig", ()),
    "machine_resources": ("src/platform/machine_resources.sig", ("resource_budget", "resource_observation")),
    "budgeted_region": ("src/platform/budgeted_region.sig", ("page_region", "resource_budget")),
    "postgres_tls_stream": ("src/core/crypto/tls/stream.sig", ("sha256", "sig_mem", "sig_testing", "hmac", "hkdf", "aes", "gcm",
                                                              "chacha20poly1305", "x25519", "tls13_keys", "entropy")),
    "sha256": ("src/core/sha256.sig", ("sig_mem", "sig_testing")),
    "sig_mem": ("src/core/sig_mem.sig", ()),
    "sig_testing": ("src/core/sig_testing.sig", ()),
    "hmac": ("src/core/crypto/hmac.sig", ("sha256",)),
    "hkdf": ("src/core/crypto/hkdf.sig", ("hmac",)),
    "aes": ("src/core/crypto/aes.sig", ()),
    "gcm": ("src/core/crypto/gcm.sig", ("aes",)),
    "chacha20poly1305": ("src/core/crypto/chacha20poly1305.sig", ()),
    "x25519": ("src/core/crypto/x25519.sig", ()),
    "tls13_keys": ("src/core/crypto/tls13_keys.sig", ("hkdf", "hmac", "sha256")),
    # The SB0 system-call adapter and the ABI it speaks (ZPM
    # tools/check_sb0_platform.sh): every platform module with an SB0
    # backend imports `sb0_sys`, wired below (SB0_PLATFORM_MODULES).
    "sb0_sys": ("src/platform/sb0/sys.sig", ("sb0_abi",)),
    "sb0_abi": ("src/platform/sb0/abi_v0.sig", ()),
}
SB0_PLATFORM_MODULES = ("db_file", "tcp_server", "entropy", "wall_clock", "page_region", "worker_thread", "machine_resources")
SERVER_ROOT_IMPORTS = ("ramsql", "sig", "sql", "postgres", "postgres_tls_stream", "mysql", "tds", "tcp_server", "db_store",
                       "database_registry", "scram", "durable_log", "db_file", "snapshot_envelope", "checkpoint_manifest",
                       "entropy", "wall_clock", "profile", "page_region", "worker_thread", "lane_pool", "machine_resources",
                       "resource_budget", "budgeted_region", "tcp_client", "process_lifecycle", "sb0_sys", "sb0_args")

# Native SB0 capacity profile: build.sig's -D options, applied over its
# defaults: the hosted profile (table banks, 1600 columns per table) with 256
# table slots and 4096 row locks. Galaxy gives a process one 240 MiB heap
# (compat window at 0x8100_0000) for its memory objects, reactor stack and
# TLS; the hosted 4096 slots and 16384 locks need a 152 MiB Store and >64 MiB
# of schema memory before any table exists. Here the Store is 96 MiB.
SB0_PROFILE = {"tables": 256, "row-locks": 4096}

# Runtime budgets that fit the rest of that heap.
# SB0 backs every reservation at once (no lazily committed address space),
# so the 44 MiB fact-summary cache is off, and each client's result and
# response buffers with their admission share (about 25 MiB at 512 result
# rows and 1 MiB values) are cut to about 10 MiB: 64 result rows, 256 KiB
# values. Startup regions come to about 56 MiB, which leaves the 116 MiB
# budget room for five clients at once.
SB0_CAPACITY_ARGS = ("--max-clients", "6", "--rows", "1024", "--work-rows", "256", "--result-rows", "64",
                     "--cursor-rows", "256", "--table-memory", "8MiB", "--value-heap-bytes", "4MiB",
                     "--value-scratch-bytes", "2MiB", "--max-value-bytes", "256KiB", "--fact-summaries", "0")

# Arguments baked into the image, used when the Boot Handoff Block carries no
# argument block (src/platform/sb0_entry.sig): a durable PostgreSQL server
# with SCRAM on the device interface. File names address ZPM db_file extents.
SB0_DEFAULT_ARGS = ("--serve", "--workers", "1", "--data", "ramsql.wal", "--create-data",
                    "--auth-user", "ramsql", "--auth-verifier-file", "ramsql.scram", *SB0_CAPACITY_ARGS)

CAPACITY_OPTION = re.compile(r'\.\{ \.name = "([^"]+)", \.field = "([^"]+)", \.help = "[^"]*", '
                             r'\.default = (\d+), \.min = (\d+), \.max = (\d+) \}')


def server_profile(overrides):
    """build.sig's generated `profile` module for `-D` overrides, and the
    reactor stack (server.worker_stack_bytes) an optimized build needs."""
    text = (ROOT / "build.sig").read_text(encoding="utf-8")
    o = dict(overrides)
    g = o.get
    client_ceiling = g("hosted-client-ceiling", 60)
    clients = g("clients", 16)
    rows = g("rows", 4096)
    table_banks = g("table-banks", True)
    tables = g("tables", 4096 if table_banks else 8)
    columns = g("columns", 1600 if table_banks else 8)
    projection_columns = g("projection-columns", 1664)
    text_bytes = g("text-bytes", 128)
    transaction_bytes = g("transaction-bytes", 1048576)
    versions = g("versions", rows * 2)
    integral_version_banks = g("integral-version-banks", table_banks)
    key_columns = g("key-columns", min(columns, 32) if table_banks else columns)
    view_dependencies = g("view-dependencies", min(tables, 256) if table_banks else tables)
    if (client_ceiling not in (60, 128) or not 0 < clients <= client_ceiling
            or not 0 < columns <= (1600 if table_banks else 255) or not columns <= projection_columns <= 1664
            or versions <= rows or transaction_bytes < 65540 or (table_banks and not integral_version_banks)
            or not 0 < key_columns <= columns or not 0 < view_dependencies <= tables):
        raise RuntimeError("invalid SB0 capacity profile")
    flag = lambda value: "true" if value else "false"
    capacity, fields = "", {}
    for match in CAPACITY_OPTION.finditer(text):
        name, field = match.group(1), match.group(2)
        default, low, high = (int(match.group(i)) for i in (3, 4, 5))
        if field == "sequences":
            default = min(255, max(64, 2 * tables))
        elif field == "copy_line_bytes":
            default = max(8192, min(65536, columns * (2 * text_bytes + 8) + 64))
        elif field == "notify_payload_bytes":
            default = min(8000, max(256, text_bytes))
        value = o.get(name, default)
        if not low <= value <= high:
            raise RuntimeError(f"-D{name}={value} is outside {low}..{high}")
        capacity += f"pub const {field}={value};"
        fields[field] = value
    if len(fields) != len(re.findall(r'^    \.\{ \.name = "', text, re.M)) or "routine_depth" not in fields:
        raise RuntimeError("build.sig capacity options changed shape; update tools/build_sb0.py server_profile")
    profile = (f"pub const clients={clients}; pub const client_ceiling={client_ceiling}; pub const rows={rows}; "
               f"pub const tables={tables}; pub const text_bytes={text_bytes}; pub const transaction_bytes={transaction_bytes}; "
               f"pub const tx_writes={g('tx-writes', 4096)}; pub const versions={versions}; "
               f"pub const transactions={client_ceiling + 2}; pub const timezones={g('timezones', 8)}; "
               f"pub const work_rows={g('work-rows', rows)}; pub const summary_groups={g('summary-groups', 256)}; "
               f"pub const compact_integral_scans={flag(g('compact-integral-scans', True))};\n"
               f"pub const columns={columns}; pub const projection_columns={projection_columns}; "
               f"pub const result_rows={g('result-rows', 8192)}; pub const row_locks={g('row-locks', 16384)}; "
               f"pub const predicates={g('predicates', 8)}; pub const expr_nodes={g('expr-nodes', 65534)}; "
               f"pub const relations={g('relations', 16)}; pub const integral_version_banks={flag(integral_version_banks)}; "
               f"pub const compact_version_stamps={flag(g('compact-version-stamps', False))}; "
               f"pub const fact_summaries={g('fact-summaries', 32)}; pub const table_banks={flag(table_banks)}; "
               f"pub const key_columns={key_columns}; pub const view_dependencies={view_dependencies}; "
               f"pub const regress_helpers=false;\n")
    # server.worker_stack_bytes: twice ZPM worker_thread's optimized default
    # stack (4 MiB) plus 5 stored rows per routine nesting level.
    stack = 2 * 4 * 1024 * 1024 + fields["routine_depth"] * 5 * columns * (text_bytes + 16)
    return profile + capacity + "\n", stack


def sig_library(args):
    if args.sig_lib_dir:
        return args.sig_lib_dir.resolve()
    # `sig env` prints ZON; the string escapes only backslashes and quotes.
    match = re.search(r'\.lib_dir = "((?:[^"\\]|\\.)*)"', subprocess.check_output([args.sig, "env"], text=True))
    if not match:
        raise RuntimeError("cannot find the Sig library directory; pass --sig-lib-dir")
    return Path(re.sub(r"\\(.)", r"\1", match.group(1)))


def server_command(args, zpm, cache, output):
    profile, stack = server_profile(SB0_PROFILE)
    profile_path = cache / "profile.sig"
    profile_path.write_text(profile, encoding="utf-8")
    arguments = args.sb0_arg if args.sb0_arg else list(SB0_DEFAULT_ARGS)
    for argument in arguments:
        if not argument or "\0" in argument or "\n" in argument:
            raise RuntimeError("baked SB0 arguments must be non-empty single lines")
    args_path = cache / "sb0_args.sig"
    args_path.write_text("pub const arguments = [_][:0]const u8{ " +
                         "".join(json.dumps(argument) + ", " for argument in arguments) + "};\n", encoding="utf-8")
    library = sig_library(args)
    # SB0 runs SQL on one reactor (no worker threads), on a stack of
    # server.worker_stack_bytes (`stack`, larger than Galaxy's 16 MiB process
    # stack cap) that platform/sb0_entry.sig reserves from page_region. The
    # process stack only carries the entry.
    stack_bytes = 1024 * 1024
    command = [args.sig, "build-exe", "-target", "aarch64-sb0", "-mcpu=baseline", "-O" + args.optimize,
               "--stack", str(stack_bytes), "-fno-stack-check", "-fno-stack-protector", "-fno-unwind-tables", "-fstrip",
               "-ffunction-sections"]
    if args.sig_lib_dir:
        command += ["--Sig-lib-dir", str(library)]
    for name in SERVER_ROOT_IMPORTS:
        command += ["--dep", name]
    command.append(f"-Mroot={ROOT / 'src/main.sig'}")
    modules = {name: (str(zpm / path), deps + (("sb0_sys",) if name in SB0_PLATFORM_MODULES else ()))
               for name, (path, deps) in SERVER_MODULES.items()}
    modules["ramsql"] = (str(ROOT / "src/root.sig"), ("sql",))
    modules["sig"] = (str(library / "sig/sig.sig"), ())
    modules["profile"] = (str(profile_path), ())
    modules["sb0_args"] = (str(args_path), ())
    for name, (path, deps) in modules.items():
        for dep in deps:
            command += ["--dep", dep]
        command.append(f"-M{name}={path}")
    command.append(f"-femit-bin={output}")
    return command, (stack_bytes, stack), arguments


def channel_command(args, zpm, cache, output):
    options = cache / "options.sig"
    options.write_text(f"pub const kernel = {'true' if args.format == 'sb0k' else 'false'};\n", encoding="utf-8")
    # SB0K runs at EL1 with the MMU off, where all memory is Device memory and
    # any unaligned access faults. Keep its code to aligned accesses only.
    cpu = "-mcpu=baseline+strict_align" if args.format == "sb0k" else "-mcpu=baseline"
    command = [args.sig, "build-exe", "-target", "aarch64-sb0", cpu, "-O" + args.optimize,
               "--stack", "16777216", "-fno-stack-check", "-fno-stack-protector", "-fno-unwind-tables", "-fstrip", "-ffunction-sections"]
    if args.sig_lib_dir:
        command += ["--Sig-lib-dir", str(args.sig_lib_dir.resolve())]
    if args.format == "sb0k":
        command += ["--script", str(ROOT / "src/platform/sb0k.ld")]
    for name in ("sql", "db_store", "postgres", "stream_server", "sb0_stream", "sb0_options"):
        command += ["--dep", name]
    command += [f"-Mroot={ROOT / 'src/platform/sb0_app.sig'}",
                "--dep", "unicode", f"-Msql={zpm / 'src/core/sql.sig'}", f"-Municode={zpm / 'src/core/unicode/unicode.sig'}", f"-Mdb_store={zpm / 'src/db/store.sig'}",
                f"-Mscram={zpm / 'src/db/scram.sig'}", "--dep", "scram", "--dep", "sql",
                f"-Mpostgres={zpm / 'src/db/postgres.sig'}",
                f"-Mstream_server={zpm / 'src/db/stream_server.sig'}",
                f"-Msb0_stream={zpm / 'src/platform/sb0_stream.sig'}", f"-Msb0_options={options}",
                f"-femit-bin={output}"]
    return command


def raise_stack_limit():
    """Give the compiler a 64 MiB main stack where the system allows it.

    Sig asks for 16 MiB. On a machine with few processors it generates code on
    its main thread, and RamSQL's largest functions overflow that (SIGSEGV
    without a message). Its worker threads already have larger stacks.
    """
    try:
        import resource
    except ImportError:  # Windows: the stack size is in the executable
        return
    wanted = 64 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_STACK, (wanted, hard))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--format", choices=("sb0x", "sb0k"), required=True)
    parser.add_argument("--app", choices=("server", "channel"),
                        help="SB0X program: the full server (default) or the transitional memory-only channel session; "
                             "SB0K always carries the UART session")
    parser.add_argument("--sb0-arg", action="append", default=[],
                        help="server: one argument baked into the image (repeat; replaces the defaults)")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--zpm-root", type=Path, help="exact manifest-pinned clean ZPM checkout")
    parser.add_argument("--zpm-unverified", type=Path,
                        help="development only: build against this ZPM source tree as it is (the metadata says so)")
    parser.add_argument("--sig", default=os.environ.get("SIG", "sig"))
    parser.add_argument("--sig-lib-dir", type=Path, default=os.environ.get("SIG_LIB_DIR"))
    parser.add_argument("--optimize", choices=("Debug", "ReleaseSafe", "ReleaseFast", "ReleaseSmall"), default="ReleaseSmall")
    args = parser.parse_args()
    app = args.app or ("server" if args.format == "sb0x" else "channel")
    if args.format == "sb0k" and app != "channel":
        parser.error("SB0K is the privileged UART boot profile; it carries only the channel session")
    if app != "server" and args.sb0_arg:
        parser.error("--sb0-arg applies to the server image")
    zpm = resolve_zpm(args.zpm_root, args.zpm_unverified)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    cache = ROOT / ".sig-cache" / "native-options" / f"{args.format}-{app}"
    cache.mkdir(parents=True, exist_ok=True)
    stack_bytes, arguments = None, None
    if app == "server":
        command, stack_bytes, arguments = server_command(args, zpm, cache, output)
    else:
        command = channel_command(args, zpm, cache, output)
    version = subprocess.check_output([args.sig, "version"], text=True).strip()
    print(f"Building aarch64-sb0 native {args.format} ({app}) using {version}", flush=True)
    raise_stack_limit()
    subprocess.run(command, cwd=ROOT, check=True)
    image = output.read_bytes()
    expected = args.format.upper().encode("ascii")
    if len(image) < 64 or image[:4] != expected:
        raise RuntimeError(f"compiler did not emit a native {args.format.upper()} image")
    _, digest, revision = dependency()
    if app == "server":
        capabilities = {"program": "src/main.sig", "postgres_wire": True, "mysql_wire": True, "tds_wire": True,
                        "transport": "tcp", "tcp": True, "durable_storage": True, "scram": True, "tls": True,
                        "in_memory": False, "reactors": 1, "threads": False, "process_stack_bytes": stack_bytes[0],
                        "reactor_stack_bytes": stack_bytes[1],
                        "capacity_profile": SB0_PROFILE,
                        "options": {"runtime": "Boot Handoff Block argument block (APP.MFT arg= lines)",
                                    "baked": arguments}}
    else:
        capabilities = {"program": "src/platform/sb0_app.sig", "postgres_wire": True,
                        "transport": "uart" if args.format == "sb0k" else "channel",
                        "in_memory": True, "tcp": False, "durable_storage": False, "scram": False,
                        "role": "SB0K UART boot profile" if args.format == "sb0k" else "transitional SB0X channel session"}
    metadata = {"target": "aarch64-sb0", "format": args.format, "app": app, "sig": version, "optimize": args.optimize,
                "zpm_revision": revision if not args.zpm_unverified else "unverified:" + str(zpm),
                "zpm_archive_sha256": digest if not args.zpm_unverified else None,
                "image_sha256": hashlib.sha256(image).hexdigest(), "image_bytes": len(image),
                "capabilities": capabilities}
    output.with_suffix(output.suffix + ".json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    kind = "full server" if app == "server" else "memory-only trusted transport"
    print(f"Produced {output} ({len(image)} bytes), {kind}", flush=True)


if __name__ == "__main__":
    main()
