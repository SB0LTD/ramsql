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
SIG_TAG = "sig-0.7.1-zig0.18.0.496e03f"
SIG_ASSET = SIG_TAG + "-x86_64-linux.tar.xz"
SIG_SHA256 = "426767d21a73549db4f64fa49720ed26633e0b9af01f445397f2ed032bea0ddf"
COMPILER_HOSTS = {
    "Linux/X64": ("x86_64-linux.tar.xz", SIG_SHA256),
    "Linux/ARM64": ("aarch64-linux.tar.xz", "1740c4fe3f17cc7ae8ef28e26c2938e43b27f2c97a1396759faf2f1ab8f2ac16"),
    "macOS/ARM64": ("aarch64-macos.tar.xz", "959403ec96d62d26874876a2bb875eda5e35c85d8b9d39e078212199a1cfa927"),
    "Windows/X64": ("x86_64-windows.zip", "3af2bc4a17795368e249d7aad9654441934d51bb46e88b5926f022d44a4a4ceb"),
}
# Full source pin for the native compiler candidate. Database and loader QEMU
# probes must pass before it can produce a release bundle; never use a branch.
NATIVE_SIG_REVISION = "a3fb6a1e1a0d477be5086a6bc0644555be4d6281"
NATIVE_SIG_BOOTSTRAP = {
    "tag": SIG_TAG,
    "asset": SIG_ASSET,
    "sha256": SIG_SHA256,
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

# One build job per family (.github/workflows/packages.yml), used unchanged by
# pull requests and by the release. Linux builds natively and also installs
# its package there; macOS and Windows are cross-compiled on Linux.
PACKAGE_FAMILIES = [
    {"family": "linux-x64", "build_runner": "ubuntu-latest", "targets": ["x86_64-linux"], "install_here": True},
    {"family": "linux-arm64", "build_runner": "ubuntu-24.04-arm", "targets": ["aarch64-linux"], "install_here": True},
    {"family": "macos", "build_runner": "ubuntu-latest", "targets": ["aarch64-macos", "x86_64-macos"], "install_here": False},
    {"family": "windows", "build_runner": "ubuntu-latest", "targets": ["x86_64-windows", "aarch64-windows"], "install_here": False},
]


def target(slug: str) -> dict:
    for entry in TARGETS:
        if entry["slug"] == slug:
            return dict(entry)
    raise ValueError(f"unknown release target: {slug}")


def compiler_host(host: str) -> dict:
    suffix, digest = COMPILER_HOSTS[host]
    return {"tag": SIG_TAG, "asset": SIG_TAG + "-" + suffix, "sha256": digest}


def package_artifact(slug: str) -> str:
    """The workflow artifact that carries this hosted target's package."""
    for family in PACKAGE_FAMILIES:
        if slug in family["targets"]:
            return "release-" + family["family"]
    raise ValueError(f"no package family builds {slug}")


def python_arch(entry: dict) -> str:
    # Windows ARM runs the native server with x64 Python clients under emulation.
    return "x64" if entry["runtime"] == "windows" or entry["arch"] == "x86_64" else "arm64"


def install_matrix(slugs: list[str]) -> dict:
    """Machines that install a package and log in for the first time."""
    return {"include": [{"slug": slug, "runner": HOSTED_RUNNERS[slug], "python_arch": python_arch(target(slug)),
                         "artifact": package_artifact(slug)} for slug in slugs]}


def source_version(root: Path = ROOT) -> str:
    manifest = re.search(r'\.version\s*=\s*"([^"]+)"', (root / "build.sig.zon").read_text(encoding="utf-8"))
    facade = re.search(r'pub const version\s*=\s*"([^"]+)"', (root / "src/root.sig").read_text(encoding="utf-8"))
    package = re.search(r'\.version\s*=\s*"([^"]+)"', (root / "zpm.pkg.zon").read_text(encoding="utf-8"))
    if not manifest or not facade or not package or manifest[1] != facade[1] or manifest[1] != package[1]:
        raise ValueError("build.sig.zon, src/root.sig and zpm.pkg.zon versions must agree")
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
                                          python_arch=python_arch(entry), artifact=package_artifact(entry["slug"]))
                                          for entry in TARGETS if entry["kind"] == "hosted"]},
            "package_matrix": {"include": [dict(family, targets=" ".join(family["targets"])) for family in PACKAGE_FAMILIES]},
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
