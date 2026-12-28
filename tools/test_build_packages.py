"""Release compile commands (tools/build_packages.py) and the compiler record."""
import json
from pathlib import Path
import tempfile
import unittest

import build_packages
import native_toolchain
from package_release import native_bootstrap_toolchain
from release_matrix import NATIVE_SIG_REVISION, TARGETS


class BuildPackagesTests(unittest.TestCase):
    def test_each_target_names_its_portable_triple(self):
        for entry in TARGETS:
            if entry["kind"] != "hosted":
                with self.assertRaises(ValueError):
                    build_packages.hosted(entry["slug"])
                continue
            command = build_packages.compile_command(build_packages.hosted(entry["slug"]), "ReleaseFast", "sig")
            self.assertEqual(command[:3], ["sig", "build", "-Doptimize=ReleaseFast"])
            self.assertIn(f"-Dtarget={entry['triple']}", command)
            self.assertIn("-Dintegral-version-banks=true", command)
            self.assertIn("-Dtext-bytes=200", command)
            self.assertIn("-Dlink-libc=" + ("true" if entry["runtime"] == "macos" else "false"), command)
            self.assertEqual("-Dstrip=true" in command, entry["runtime"] == "linux")

    def test_cached_compiler_must_be_complete_and_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertIsNotNone(native_toolchain.usable(root))
            (root / "bin").mkdir()
            (root / "lib/std").mkdir(parents=True)
            (root / "lib/std/std.sig").write_text("", encoding="utf-8")
            (root / "bin/sig").write_bytes(b"compiler")
            record = {"schema": 1, "kind": "source-build", "source_repository": "https://github.com/SB0LTD/sig",
                      "source_revision": NATIVE_SIG_REVISION, "library_revision": NATIVE_SIG_REVISION,
                      "compiler_sha256": native_toolchain.digest(root / "bin/sig"), "compiler_version": "unit-test fixture",
                      "bootstrap": native_bootstrap_toolchain(), "database_codegen_qemu": "passed"}
            path = root / "toolchain.json"
            path.write_text(json.dumps(record), encoding="utf-8")
            self.assertIsNone(native_toolchain.usable(root))
            for change in ({"source_revision": "f" * 40}, {"database_codegen_qemu": "failed"}, {"compiler_sha256": "0" * 64}):
                path.write_text(json.dumps(dict(record, **change)), encoding="utf-8")
                self.assertIsNotNone(native_toolchain.usable(root), change)
            path.write_text(json.dumps(record), encoding="utf-8")
            (root / "bin/sig").write_bytes(b"other")
            self.assertIn("bytes differ", native_toolchain.usable(root))


if __name__ == "__main__":
    unittest.main()
