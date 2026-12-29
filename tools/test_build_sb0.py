"""tools/build_sb0.py lists the server's modules by hand; build.sig is the other
list. Catch a difference in seconds, before the SB0 build does in minutes."""
from pathlib import Path
import re
import unittest

import build_sb0

ROOT = build_sb0.ROOT
IMPORT = re.compile(r'@import\("([^"]+)"\)')
LANGUAGE = {"std", "builtin", "root"}


def named_imports(entry):
    """Named modules reachable from `entry` through relative imports."""
    pending, seen, names = [entry], set(), set()
    while pending:
        path = pending.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        text = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                         if not line.lstrip().startswith("//"))
        for name in IMPORT.findall(text):
            if name.endswith(".sig"):
                pending.append(path.parent / name)
            elif name not in LANGUAGE:
                names.add(name)
    return names


class BuildSb0Tests(unittest.TestCase):
    def test_server_root_gets_every_module_it_imports(self):
        missing = named_imports(ROOT / "src/main.sig") - set(build_sb0.SERVER_ROOT_IMPORTS)
        self.assertEqual(missing, set(), "add these to SERVER_ROOT_IMPORTS and SERVER_MODULES in tools/build_sb0.py")

    def test_every_listed_module_is_defined(self):
        generated = {"ramsql", "sig", "profile", "sb0_args"}
        defined = set(build_sb0.SERVER_MODULES) | generated
        self.assertLessEqual(set(build_sb0.SERVER_ROOT_IMPORTS), defined)
        for name, (path, dependencies) in build_sb0.SERVER_MODULES.items():
            self.assertTrue(path.endswith(".sig"), name)
            self.assertLessEqual(set(dependencies), defined, name)
        self.assertLessEqual(set(build_sb0.SB0_PLATFORM_MODULES), set(build_sb0.SERVER_MODULES))

    def test_profile_follows_build_options(self):
        # Raises when build.sig's capacity options changed shape.
        profile, stack = build_sb0.server_profile(build_sb0.SB0_PROFILE)
        self.assertIn("pub const tables=256;", profile)
        self.assertGreater(stack, 8 * 1024 * 1024)

    def test_no_compiler_stack_workaround(self):
        # Sig 0.7.1's main thread has a 60 MiB stack; 0.6.15 needed a raised limit.
        paths = [ROOT / "tools/build_sb0.py", *sorted((ROOT / ".github").rglob("*.yml"))]
        for path in paths:
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"RLIMIT_STACK|ulimit\s+-\w*s", str(path))


if __name__ == "__main__":
    unittest.main()
