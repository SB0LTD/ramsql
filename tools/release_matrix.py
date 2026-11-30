"""Canonical release targets, aligned with SLS's hosted and native SB0 matrix.

This is build metadata, not a declaration of production PostgreSQL compatibility.
The SB0S and SB0K entries are distinct native image formats for the consolidated
aarch64-sb0 ABI. They must never be substituted with Linux executables.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SIG_TAG = "sig-0.6.6-zig0.17.0.a31d24c"
SIG_ASSET = SIG_TAG + "-x86_64-linux.tar.xz"
SIG_SHA256 = "f5ca1e2517ecb07d6c6eb55a072730510a28e60224b2c9b20a50bbb5541868bc"
COMPILER_HOSTS = {
    "Linux/X64": ("x86_64-linux.tar.xz", SIG_SHA256),
    "Linux/ARM64": ("aarch64-linux.tar.xz", "07d302adaf5fb684994d8275cca34332419ecf71117132151a2c299c0ca7a60f"),
    "macOS/ARM64": ("aarch64-macos.tar.xz", "7a170b4d6823ba9560a2438f5da6b51a751ede228f1bab1478d8db374f626b66"),
    "Windows/X64": ("x86_64-windows.zip", "e86f7dd53fba4ecf51dae3aeb3dd69fc7408b869112792dba9587c7d89bba7ae"),
}
# Full source pin for the native compiler candidate. Database and loader QEMU
# probes must pass before it can produce a release bundle; never use a branch.
NATIVE_SIG_REVISION = "b1d883417d200abeaf667339003cfdd72d49f07d"
NATIVE_SIG_BOOTSTRAP = {
    "tag": "sig-0.6.6-zig0.17.0.a31d24c",
    "asset": "sig-0.6.6-zig0.17.0.a31d24c-x86_64-linux.tar.xz",
    "sha256": "f5ca1e2517ecb07d6c6eb55a072730510a28e60224b2c9b20a50bbb5541868bc",
}

# SLS .github/workflows/release.yaml publishes these six hosted architectures
# plus an aarch64-sb0 SB0X app. RAMSQL also packages the requested SB0K image.
TARGETS = [
    {"slug": "x86_64-linux", "triple": "x86_64-linux-gnu", "format": "elf", "arch": "x86_64", "kind": "hosted", "binary": "ramsql", "runtime": "linux"},
    {"slug": "aarch64-linux", "triple": "aarch64-linux-gnu", "format": "elf", "arch": "aarch64", "kind": "hosted", "binary": "ramsql", "runtime": "linux"},
    {"slug": "x86_64-macos", "triple": "x86_64-macos", "format": "macho", "arch": "x86_64", "kind": "hosted", "binary": "ramsql", "runtime": "macos"},
    {"slug": "aarch64-macos", "triple": "aarch64-macos", "format": "macho", "arch": "aarch64", "kind": "hosted", "binary": "ramsql", "runtime": "macos"},
    {"slug": "x86_64-windows", "triple": "x86_64-windows", "format": "pe", "arch": "x86_64", "kind": "hosted", "binary": "ramsql.exe", "runtime": "windows"},
    {"slug": "aarch64-windows", "triple": "aarch64-windows", "format": "pe", "arch": "aarch64", "kind": "hosted", "binary": "ramsql.exe", "runtime": "windows"},
    {"slug": "aarch64-sb0-sb0x", "triple": "aarch64-sb0", "format": "sb0x", "arch": "aarch64", "kind": "native-sb0", "binary": "ramsql.sb0x", "runtime": "sb0", "execution_context": "EL0"},
    {"slug": "aarch64-sb0-sb0k", "triple": "aarch64-sb0", "format": "sb0k", "arch": "aarch64", "kind": "native-sb0", "binary": "ramsql.sb0k", "runtime": "sb0", "execution_context": "EL1"},
]

HOSTED_RUNNERS = {
    "x86_64-linux": "ubuntu-latest", "aarch64-linux": "ubuntu-24.04-arm",
    "x86_64-macos": "macos-15-intel", "aarch64-macos": "macos-latest",
    "x86_64-windows": "windows-latest", "aarch64-windows": "windows-11-arm",
}


def target(slug: str) -> dict:
    for entry in TARGETS:
        if entry["slug"] == slug:
            return dict(entry)
    raise ValueError(f"unknown release target: {slug}")


def compiler_host(host: str) -> dict:
    suffix, digest = COMPILER_HOSTS[host]
    return {"tag": SIG_TAG, "asset": SIG_TAG + "-" + suffix, "sha256": digest}


def source_version(root: Path = ROOT) -> str:
    manifest = re.search(r'\.version\s*=\s*"([^"]+)"', (root / "build.sig.zon").read_text(encoding="utf-8"))
    facade = re.search(r'pub const version\s*=\s*"([^"]+)"', (root / "src/root.sig").read_text(encoding="utf-8"))
    if not manifest or not facade or manifest[1] != facade[1]:
        raise ValueError("build.sig.zon and src/root.sig versions must agree")
    version = manifest[1]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?", version):
        raise ValueError("release version must be a path-safe semantic version")
    return version


def metadata(tag: str | None = None) -> dict:
    version = source_version()
    expected = f"v{version}"
    if tag and tag != expected:
        raise ValueError(f"release tag {tag!r} differs from source version {expected!r}")
    return {"version": version, "tag": expected, "prerelease": "-" in version,
            "matrix": {"include": TARGETS},
            "hosted_matrix": {"include": [dict(entry, runner=HOSTED_RUNNERS[entry["slug"]],
                                          build_runner=HOSTED_RUNNERS[entry["slug"]] if entry["runtime"] == "linux" else "ubuntu-latest",
                                          build_compiler=compiler_host("Linux/ARM64" if entry["slug"] == "aarch64-linux" else "Linux/X64"),
                                          python_arch="x64" if entry["runtime"] == "windows" or entry["arch"] == "x86_64" else "arm64")
                                          for entry in TARGETS if entry["kind"] == "hosted"]},
            "native_matrix": {"include": [entry for entry in TARGETS if entry["kind"] == "native-sb0"]},
            "native_sig_revision": NATIVE_SIG_REVISION,
            "native_sig_bootstrap": NATIVE_SIG_BOOTSTRAP,
            "sig_tag": SIG_TAG,
            "sig_asset": SIG_ASSET, "sig_sha256": SIG_SHA256}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag")
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--compiler-host", choices=COMPILER_HOSTS)
    args = parser.parse_args()
    if args.compiler_host:
        print(json.dumps(compiler_host(args.compiler_host)))
        return
    data = metadata(args.tag)
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8", newline="\n") as output:
            for key, value in data.items():
                encoded = json.dumps(value, separators=(",", ":")) if isinstance(value, (dict, bool)) else value
                output.write(f"{key}={encoded}\n")
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
