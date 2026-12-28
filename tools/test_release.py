"""Executable contracts for target identity and deterministic release packaging."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import package_release as package
import release_matrix as matrix
import test_sb0_server as sb0_server
from test_qualify_postgres import synthetic_bundle


def synthetic_binary(entry: dict) -> bytes:
    # Test fixtures exercise header validation, never masquerade as real builds.
    data = bytearray(256)
    if entry["format"] == "elf":
        data[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", data, 16, 2)
        struct.pack_into("<H", data, 18, {"x86_64": 62, "aarch64": 183}[entry["arch"]])
        struct.pack_into("<I", data, 20, 1)
    elif entry["format"] == "macho":
        data[:4] = b"\xcf\xfa\xed\xfe"
        struct.pack_into("<I", data, 4, {"x86_64": 0x01000007, "aarch64": 0x0100000C}[entry["arch"]])
        struct.pack_into("<I", data, 12, 2)
    elif entry["format"] == "pe":
        data[:2] = b"MZ"
        struct.pack_into("<I", data, 0x3C, 64)
        data[64:68] = b"PE\0\0"
        struct.pack_into("<H", data, 68, {"x86_64": 0x8664, "aarch64": 0xAA64}[entry["arch"]])
        struct.pack_into("<HHH", data, 84, 112, 2, 0x20B)
    else:
        data[:4] = entry["format"].upper().encode()
    return bytes(data)


def synthetic_sb0x(memory_size: int = 0x2000, file_pad: int = 0) -> bytes:
    # One RX segment after the header and its table: shape only, not a program.
    data = bytearray(64 + 40 + 64 + file_pad)
    data[:4] = b"SB0X"
    data[4] = 1
    struct.pack_into("<Q", data, 8, 0x80)
    struct.pack_into("<H", data, 16, 1)
    struct.pack_into("<Q", data, 32, memory_size)
    struct.pack_into("<QQQQII", data, 64, 104, 0, 64, 0x1000, 5, 0)
    return bytes(data)


def synthetic_benchmark(revision, image_sha256):
    # Identity/gate fixture only: no fabricated performance measurements.
    return {"measurement_checks_passed": True,
            "environment": {"git_head": revision, "ramsql_sha256": image_sha256},
            "reference": {"deployment": "owned native process"},
            "durability": {"postgres": {"fsync": "on", "synchronous_commit": "on", "full_page_writes": "on"},
                           "ramsql_reopen_row_check": "passed after abrupt process termination"},
            "workload": {"trials": 3, "concurrent_clients": [1, 4], "operations_per_trial": 256},
            "measurements": [{"engine": engine, "workload": case, "clients": clients, "trial": trial}
                             for engine in ("postgres", "ramsql")
                             for case in ("schema_create_drop", "insert", "point_update", "point_select", "scan_limit_16")
                             for clients in (1, 4) for trial in (1, 2, 3)]}


class ReleaseContracts(unittest.TestCase):
    def test_matrix_has_six_hosted_and_two_distinct_sb0_formats(self):
        self.assertEqual(len(matrix.TARGETS), 8)
        self.assertEqual(len({item["slug"] for item in matrix.TARGETS}), 8)
        native = [item for item in matrix.TARGETS if item["kind"] == "native-sb0"]
        self.assertEqual({item["triple"] for item in native}, {"aarch64-sb0"})
        self.assertEqual({item["format"] for item in native}, {"sb0x", "sb0k"})

    def test_tag_matches_source_version(self):
        self.assertEqual(matrix.metadata()["tag"], "v" + matrix.source_version())
        with self.assertRaises(ValueError):
            matrix.metadata("v999.0.0")

    def test_package_metadata_must_match_the_binary_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "src").mkdir()
            (root / "build.sig.zon").write_text('.{ .version = "1.2.3" }', encoding="utf-8")
            (root / "src/root.sig").write_text('pub const version = "1.2.3";', encoding="utf-8")
            package_metadata = root / "zpm.pkg.zon"
            package_metadata.write_text('.{ .version = "1.2.3" }', encoding="utf-8")
            self.assertEqual(matrix.source_version(root), "1.2.3")
            package_metadata.write_text('.{ .version = "1.2.4" }', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "versions must agree"):
                matrix.source_version(root)

    def test_linux_builds_use_matched_native_no_libc_toolchains(self):
        entries=matrix.metadata()['hosted_matrix']['include']
        for entry in entries:
            if entry['runtime']=='linux':
                self.assertEqual(entry['build_runner'],entry['runner'])
                host='Linux/ARM64' if entry['arch']=='aarch64' else 'Linux/X64'
                self.assertEqual(entry['build_compiler'],matrix.compiler_host(host))
                provenance=package.published_toolchain(entry)
                self.assertEqual(provenance['asset'],entry['build_compiler']['asset'])
                package.validate_toolchain(provenance,entry)
            else:
                self.assertEqual(entry['build_runner'],'ubuntu-latest')

    def test_hosted_sdk_pins_match_the_published_manifest_bytes(self):
        manifest_path = matrix.ROOT / "toolchains/sig-0.7.1-release-manifest.json"
        data = manifest_path.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), "f13c3cf0719f3c2ecc10246bc80bf81393d5ed59c63c835972cf33e42685c801")
        manifest = json.loads(data)
        self.assertEqual(manifest["schema"], "sb0.sig.release.v1")
        self.assertEqual("sig-" + manifest["version"], matrix.SIG_TAG)
        assets = {asset["name"]: asset["sha256"] for asset in manifest["assets"]}
        for host in matrix.COMPILER_HOSTS:
            compiler = matrix.compiler_host(host)
            self.assertEqual(compiler["sha256"], assets[compiler["asset"]], host)
        runtime = package.runtime_provenance()
        self.assertEqual(runtime["compiler_release"], matrix.SIG_TAG)
        self.assertEqual(runtime["stdlib_base_revision"], manifest["source_commit"])
        self.assertTrue(runtime["archive"].endswith(f'/{manifest["source_commit"]}.tar.gz'))

    def test_native_source_and_bootstrap_are_separate_from_hosted_sdk(self):
        metadata = matrix.metadata()
        revision = "e4568a3f1886571084adf21d7cc73664727dc6f5"
        self.assertEqual(metadata["native_sig_revision"], revision)
        bootstrap = metadata["native_sig_bootstrap"]
        self.assertEqual(bootstrap["tag"], "sig-0.7.1-zig0.18.0.496e03f")
        self.assertEqual(bootstrap["asset"], bootstrap["tag"] + "-x86_64-linux.tar.xz")
        self.assertEqual(bootstrap["sha256"], "426767d21a73549db4f64fa49720ed26633e0b9af01f445397f2ed032bea0ddf")
        self.assertEqual(package.native_bootstrap_toolchain()["sha256"], bootstrap["sha256"])

    def test_public_sig_runtime_is_an_independent_immutable_source_pin(self):
        runtime=package.runtime_provenance()
        self.assertRegex(runtime['archive'],r'^https://github\.com/SB0LTD/sig/archive/[0-9a-f]{40}\.tar\.gz$')
        self.assertRegex(runtime['sha256'],r'^[0-9a-f]{64}$')
        self.assertNotEqual(runtime,package.dependency_provenance())

    def test_every_target_rejects_other_formats_and_architectures(self):
        for expected in matrix.TARGETS:
            for other in matrix.TARGETS:
                with self.subTest(expected=expected["slug"], actual=other["slug"]):
                    if expected["format"] == other["format"] and expected["arch"] == other["arch"]:
                        package.validate_binary(synthetic_binary(other), expected)
                    else:
                        with self.assertRaises(ValueError):
                            package.validate_binary(synthetic_binary(other), expected)

    def test_truncated_headers_rejected(self):
        for entry in matrix.TARGETS:
            for length in (0, 1, 4, 16):
                with self.subTest(target=entry["slug"], length=length):
                    with self.assertRaises(ValueError):
                        package.validate_binary(synthetic_binary(entry)[:length], entry)

    def test_object_files_do_not_pass_as_executables(self):
        for entry in matrix.TARGETS:
            data = bytearray(synthetic_binary(entry))
            if entry["format"] == "elf":
                struct.pack_into("<H", data, 16, 1)
            elif entry["format"] == "macho":
                struct.pack_into("<I", data, 12, 1)
            elif entry["format"] == "pe":
                struct.pack_into("<H", data, 86, 0)
            else:
                continue
            with self.subTest(target=entry["slug"]):
                with self.assertRaises(ValueError):
                    package.validate_binary(data, entry)

    def test_archives_reproducible_and_all_targets_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first, second = base / "first", base / "second"
            revision = "a" * 40
            args = argparse.Namespace(output=first, revision=revision)
            with self.assertRaises(ValueError):
                package.assemble(args)
            for entry in matrix.TARGETS:
                fixture = base / (entry["slug"] + ".fixture")
                fixture.write_bytes(synthetic_binary(entry))
                verification = None
                if entry["kind"] == "native-sb0":
                    verification = base / (entry["slug"] + ".test-fixture.json")
                    verification.write_text(json.dumps({"passed": True,
                        "image_sha256": package.sha256(fixture.read_bytes()),
                        "note": "unit-test fixture only"}))
                records = []
                for output in (first, second):
                    records.append(package.package(argparse.Namespace(
                        target=entry["slug"], binary=fixture, output=output,
                        revision=revision, source_date_epoch=1234567890,
                        optimize="ReleaseSafe", verification=verification)))
                self.assertEqual(records[0], records[1])
                for artifact in records[0]["artifacts"]:
                    self.assertEqual((first / artifact["file"]).read_bytes(),
                                     (second / artifact["file"]).read_bytes())
                for output in (first, second):
                    verified = output / (entry["slug"] + ".verified.json")
                    package.verify(argparse.Namespace(input=output, target=entry["slug"],
                        revision=revision, install_bin=None, report=verified))
                    checked = package.verify_package(output, entry['slug'], revision)
                    for name in ('README.md', 'CHANGELOG.md', 'ROADMAP.md', 'CAPACITY.md',
                                 'OPERATIONS.md', 'SQL_REFERENCE.md', 'BETA_USABILITY.md', 'create_verifier.py'):
                        self.assertIn(name, checked['files'])
                    readme = checked['files']['README.md'][0].decode('utf-8')
                    self.assertIn('](BETA_USABILITY.md)', readme)
                    self.assertIn('](RELEASE.md)', readme)
                    self.assertIn('/blob/' + revision + '/benchmarks/', readme)
                    if entry["kind"] == "hosted":
                        fixture_env = {"RUNNER_OS": {"linux": "Linux", "windows": "Windows", "macos": "macOS"}[entry["runtime"]],
                                       "RUNNER_ARCH": {"x86_64": "X64", "aarch64": "ARM64"}[entry["arch"]]}
                        with patch.dict(package.os.environ, fixture_env):
                            package.runtime_report(argparse.Namespace(verification=verified,
                                report=output / f"runtime-{entry['slug']}.json",
                                tests=package.HOSTED_RUNTIME_TESTS))
            evidence = synthetic_benchmark(revision, package.sha256(synthetic_binary(matrix.target("x86_64-linux"))))
            (first / "benchmark-postgres.json").write_text(json.dumps(evidence))
            qualification = synthetic_bundle(revision, package.sha256(synthetic_binary(matrix.target("x86_64-linux"))))
            (first / "postgres-qualification.json").write_text(json.dumps(qualification))
            result = package.assemble(args)
            self.assertEqual(len(result["targets"]), 8)
            self.assertFalse(result["production_ready"])
            self.assertEqual(result["postgres_qualification_evidence"], "postgres-qualification.json")
            checksums = (first / "SHA256SUMS.txt").read_text()
            self.assertIn("release-manifest.json", checksums)
            self.assertNotIn("SHA256SUMS.txt", checksums)
            archive = next(first.glob("*.zip"))
            archive.write_bytes(archive.read_bytes() + b"corruption")
            with self.assertRaisesRegex(ValueError, "checksum"):
                package.assemble(args)

    def test_benchmark_requires_exact_image_durability_and_complete_trials(self):
        revision, digest = "a" * 40, "b" * 64
        evidence = synthetic_benchmark(revision, digest)
        package.validate_benchmark(evidence, revision, digest)
        for section, key, invalid in (("environment", "git_head", "c" * 40),
                                      ("environment", "ramsql_sha256", "d" * 64),
                                      ("reference", "deployment", "Docker"),
                                      ("durability", "postgres", {"fsync": "off"}),
                                      ("durability", "ramsql_reopen_row_check", "failed"),
                                      ("workload", "trials", 1)):
            bad = copy.deepcopy(evidence)
            bad[section][key] = invalid
            with self.assertRaises(ValueError):
                package.validate_benchmark(bad, revision, digest)
        bad = copy.deepcopy(evidence)
        bad["measurements"].pop()
        with self.assertRaises(ValueError):
            package.validate_benchmark(bad, revision, digest)
        bad["measurements"].append(bad["measurements"][0])
        with self.assertRaises(ValueError):
            package.validate_benchmark(bad, revision, digest)

    def test_archive_paths_and_links_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "traversal.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                entry = tarfile.TarInfo("package/../escape")
                archive.addfile(entry)
            with self.assertRaisesRegex(ValueError, "file path"):
                package.archive_contents(path, "package")
            symlink = Path(temporary) / "link.tar.gz"
            with tarfile.open(symlink, "w:gz") as archive:
                entry = tarfile.TarInfo("package/link")
                entry.type = tarfile.SYMTYPE
                entry.linkname = "outside"
                archive.addfile(entry)
            with self.assertRaisesRegex(ValueError, "regular files"):
                package.archive_contents(symlink, "package")

    def test_runtime_evidence_must_match_exact_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            entry = matrix.target("aarch64-sb0-sb0k")
            binary = base / "image.sb0k"
            binary.write_bytes(synthetic_binary(entry))
            report = base / "report.json"
            report.write_text(json.dumps({"passed": True, "image_sha256": "0" * 64}))
            args = argparse.Namespace(target=entry["slug"], binary=binary,
                output=base / "dist", revision="a" * 40, source_date_epoch=1234567890,
                optimize="ReleaseSafe", verification=report)
            with self.assertRaisesRegex(ValueError, "exact image"):
                package.package(args)
            self.assertFalse(args.output.exists())

    def test_pinned_zpm_provenance(self):
        provenance = package.dependency_provenance()
        self.assertIn("https://github.com/SB0LTD/zpm/archive/", provenance["archive"])
        self.assertEqual(len(provenance["sha256"]), 64)

    def test_native_source_compiler_requires_exact_provenance(self):
        native = matrix.target("aarch64-sb0-sb0x")
        provenance = {"schema": 1, "kind": "source-build",
                      "source_repository": "https://github.com/SB0LTD/sig",
                      "source_revision": matrix.NATIVE_SIG_REVISION, "library_revision": matrix.NATIVE_SIG_REVISION,
                      "compiler_sha256": "b" * 64, "compiler_version": "unit-test fixture",
                      "bootstrap": package.native_bootstrap_toolchain()}
        package.validate_toolchain(provenance, native)
        with self.assertRaisesRegex(ValueError, "only native"):
            package.validate_toolchain(provenance, matrix.target("x86_64-linux"))
        provenance["library_revision"] = "c" * 40
        with self.assertRaisesRegex(ValueError, "exact source"):
            package.validate_toolchain(provenance, native)
        provenance["library_revision"] = "f" * 40
        provenance["source_revision"] = "f" * 40
        with self.assertRaisesRegex(ValueError, "pinned native"):
            package.validate_toolchain(provenance, native)


    def test_sb0x_server_evidence_must_name_the_exact_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = synthetic_sb0x()
            binary = base / "ramsql.sb0x"
            binary.write_bytes(image)
            evidence = base / "evidence.json"
            report = base / "runtime-test.json"
            passed = {"suite": "sb0x-server", "status": "passed", "passed": True, "image_bytes": len(image),
                      "boots": 6, "assertions": 10, "image_sha256": "0" * 64}
            evidence.write_text(json.dumps(passed))
            with self.assertRaisesRegex(SystemExit, "is not an image"):
                sb0_server.check_evidence(image, binary, evidence, report)
            self.assertFalse(report.exists())
            evidence.write_text(json.dumps(dict(passed, passed=False, image_sha256=hashlib.sha256(image).hexdigest())))
            with self.assertRaisesRegex(SystemExit, "not a passed"):
                sb0_server.check_evidence(image, binary, evidence, report)
            evidence.write_text(json.dumps(dict(passed, image_sha256=hashlib.sha256(image).hexdigest())))
            self.assertEqual(sb0_server.check_evidence(image, binary, evidence, report), 0)
            checked = json.loads(report.read_text())
            self.assertTrue(checked["passed"])
            self.assertEqual(checked["ci_check"]["image_sha256_matches_evidence"], "passed")
            other = dict(passed, image_sha256="1" * 64)
            evidence.write_text(json.dumps({"reports": [other, dict(passed, image_sha256=hashlib.sha256(image).hexdigest())]}))
            self.assertEqual(sb0_server.check_evidence(image, binary, evidence, report), 0)
            evidence.write_text(json.dumps({"reports": [other]}))
            with self.assertRaisesRegex(SystemExit, "is not an image"):
                sb0_server.check_evidence(image, binary, evidence, report)

    def test_untested_sb0_image_packages_only_when_allowed_and_never_assembles(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            image = synthetic_sb0x()
            binary = base / "ramsql.sb0x"
            binary.write_bytes(image)
            evidence = base / "evidence.json"
            evidence.write_text(json.dumps({"reports": []}))
            report = base / "runtime-test.json"
            self.assertEqual(sb0_server.check_evidence(image, binary, evidence, report, allow_untested=True), 0)
            untested = json.loads(report.read_text())
            self.assertEqual((untested["status"], untested["passed"]), ("not_tested", False))
            slug, revision, output = "aarch64-sb0-sb0x", "a" * 40, base / "dist"
            args = argparse.Namespace(target=slug, binary=binary, output=output, revision=revision,
                source_date_epoch=1234567890, optimize="ReleaseSmall", verification=report)
            with self.assertRaisesRegex(ValueError, "must pass"):
                package.package(args)
            args.allow_untested_runtime = True
            record = package.package(args)
            self.assertEqual(record["provenance"]["verification"]["runtime"], "not_tested")
            package.verify_package(output, slug, revision, allow_untested_runtime=True)
            with self.assertRaisesRegex(ValueError, "lacks runtime evidence"):
                package.verify_package(output, slug, revision)
            with self.assertRaisesRegex(ValueError, "evidence missing"):
                package.assemble(argparse.Namespace(output=output, revision=revision))
            # A failed run is not an untested one.
            report.write_text(json.dumps(dict(untested, status="failed")))
            args.output = base / "other"
            with self.assertRaisesRegex(ValueError, "must pass"):
                package.package(args)

    def test_every_hosted_target_belongs_to_one_package_family(self):
        hosted = [entry["slug"] for entry in matrix.TARGETS if entry["kind"] == "hosted"]
        built = [slug for family in matrix.PACKAGE_FAMILIES for slug in family["targets"]]
        self.assertCountEqual(built, hosted)
        for entry in matrix.metadata()["hosted_matrix"]["include"]:
            family = next(item for item in matrix.PACKAGE_FAMILIES if entry["slug"] in item["targets"])
            self.assertEqual(entry["artifact"], "release-" + family["family"])
            self.assertEqual(entry["build_runner"], family["build_runner"])
            if family["install_here"]:
                self.assertEqual((family["targets"], family["build_runner"]), ([entry["slug"]], entry["runner"]))

    def test_sb0x_server_image_fits_galaxy(self):
        self.assertEqual(sb0_server.image_layout(synthetic_sb0x())["image_memory_bytes"], 0x2000)
        with self.assertRaisesRegex(ValueError, "user image window"):
            sb0_server.image_layout(synthetic_sb0x(memory_size=sb0_server.GALAXY_USER_IMAGE_LIMIT))
        with self.assertRaisesRegex(ValueError, "app loader buffer"):
            sb0_server.image_layout(synthetic_sb0x(file_pad=sb0_server.GALAXY_IMAGE_CEILING))
        with self.assertRaisesRegex(ValueError, "not an SB0X"):
            sb0_server.image_layout(b"SB0K" + bytes(60))

    def test_release_packages_the_full_server_as_sb0x(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/sb0.yml").read_text(encoding="utf-8")
        self.assertIn("python tools/build_sb0.py --format sb0x --optimize ReleaseSmall --output \"$binary\"", workflow)
        self.assertIn("--evidence compatibility/evidence/sb0x-server-runtime.json", workflow)
        self.assertIn("python tools/build_sb0.py --format sb0k --app channel", workflow)
        evidence = json.loads((Path(__file__).resolve().parents[1]
                               / "compatibility/evidence/sb0x-server-runtime.json").read_text(encoding="utf-8"))
        reports = evidence.get("reports", [evidence])
        self.assertTrue(reports)
        for report in reports:
            self.assertTrue(report["passed"])
            self.assertEqual(report["suite"], "sb0x-server")
            self.assertRegex(report["image_sha256"], r"^[0-9a-f]{64}$")
            self.assertLessEqual(report["image_bytes"], sb0_server.GALAXY_IMAGE_CEILING)

if __name__ == "__main__":
    unittest.main(verbosity=2)
