"""What each kind of run does (tools/ci_plan.py)."""
import unittest

import ci_plan
from ci_plan import EVERYTHING, NATIVE, needed, plan


class PlanTests(unittest.TestCase):
    def test_documents_need_no_build(self):
        self.assertEqual(needed(["README.md", "docs/GUIDE.md", "ramsql.com/public/index.html", "benchmarks/x/results.json",
                                 "compatibility/release-gates.json"]), set())

    def test_source_and_unknown_files_need_everything(self):
        for name in ("src/server.sig", "build.sig", "build.sig.zon", "toolchains/sig-runtime.json", "zpm.pkg.zon",
                     ".github/workflows/ci.yml", ".github/workflows/native.yml", ".github/workflows/release.yml",
                     ".github/actions/setup-native-sig/action.yml", "something/new.txt"):
            self.assertEqual(needed(["README.md", name]), EVERYTHING, name)
        self.assertEqual(needed(None), EVERYTHING)

    def test_tools_need_what_they_drive(self):
        self.assertEqual(needed(["tools/test_server.py"]), {"native"})
        self.assertEqual(needed(["tools/build_sb0.py"]), {"sb0"})
        self.assertEqual(needed(["compatibility/evidence/sb0x-server-runtime.json"]), {"sb0"})
        self.assertEqual(needed(["tools/test_mysql_clients.py"]), {"native", "dialects"})
        self.assertEqual(needed(["tools/clients/go/go.mod"]), {"native", "dialects"})
        self.assertEqual(needed(["tools/test_package_install.py"]), {"packages"})
        self.assertEqual(needed(["tools/package_release.py", "tools/test_server.py"]), {"native", "packages", "sb0"})

    def test_pull_request_runs_a_sample_and_every_package(self):
        result = plan(event="pull_request", called=False, files=["src/server.sig"])
        self.assertFalse(result["full"])
        self.assertTrue(all(result[job] for job in EVERYTHING))
        machine, = result["native_matrix"]["include"]
        self.assertEqual((machine["os"], machine["runtime"]), ("ubuntu-latest", ["clients"]))
        self.assertEqual([entry["slug"] for entry in result["install_matrix"]["include"]], ["x86_64-windows"])
        self.assertFalse(any("macos" in entry["runner"] for entry in result["install_matrix"]["include"]))

    def test_full_run_covers_every_machine_whatever_changed(self):
        result = plan(event="workflow_dispatch", called=False, files=["README.md"])
        self.assertTrue(result["full"])
        self.assertTrue(all(result[job] for job in EVERYTHING))
        self.assertEqual([entry["os"] for entry in result["native_matrix"]["include"]], list(NATIVE))
        self.assertEqual(len(result["install_matrix"]["include"]), 4)

    def test_called_run_leaves_packages_to_its_caller(self):
        for event in ("workflow_dispatch", "push", "pull_request", "schedule"):
            result = plan(event=event, called=True)
            self.assertEqual({job for job in EVERYTHING if result[job]}, {"native"})
            self.assertTrue(result["full"])
            self.assertEqual(len(result["native_matrix"]["include"]), len(NATIVE))

    def test_one_machine(self):
        result = plan(event="workflow_dispatch", called=False, native_os="macos-latest")
        self.assertEqual([entry["os"] for entry in result["native_matrix"]["include"]], ["macos-latest"])
        self.assertFalse(result["packages"] or result["sb0"] or result["dialects"])
        with self.assertRaises(ValueError):
            plan(event="workflow_dispatch", called=False, native_os="macos-15")

    def test_shared_machines_lose_no_test(self):
        for system, layout in NATIVE.items():
            split = {key: [item for job in layout[key] for item in job.split(" ")]
                     for key in ("contracts", "profiles", "runtime")}
            self.assertCountEqual(split["contracts"], ci_plan.CONTRACT_GROUPS, system)
            self.assertCountEqual(split["profiles"], ci_plan.PROFILES, system)
            lanes = ci_plan.RUNTIME_LANES + (["power"] if system.startswith("ubuntu") else [])
            self.assertCountEqual(split["runtime"], lanes, system)
        mac = NATIVE["macos-latest"]
        self.assertTrue(mac["shared_build"])
        self.assertEqual(sum(len(mac[key]) for key in ("contracts", "profiles", "runtime")), 6)

    def test_unusable_base_selects_everything(self):
        self.assertIsNone(ci_plan.changed_files("0" * 40))
        self.assertIsNone(ci_plan.changed_files("--output=x"))


if __name__ == "__main__":
    unittest.main()
