"""Rules the workflows keep, checked as text (no YAML package needed)."""
from pathlib import Path
import re
import unittest

import package_release

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {path.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / ".github/workflows").glob("*.yml"))}
ACTIONS = {path.parent.name: path.read_text(encoding="utf-8") for path in sorted((ROOT / ".github/actions").glob("*/action.yml"))}
FILES = {**WORKFLOWS, **ACTIONS}


def jobs(text):
    """{job: its text} of one workflow."""
    body = text[text.index("\njobs:\n") + len("\njobs:\n"):]
    parts = re.split(r"^  ([\w-]+):\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


class WorkflowTests(unittest.TestCase):
    def test_no_workflow_runs_pull_request_code_with_privileges(self):
        for name, text in FILES.items():
            self.assertNotRegex(text, r"pull_request_target|workflow_run:", name)
            self.assertNotRegex(text, r"secrets\.|secrets:\s", name)
        for name, text in WORKFLOWS.items():
            self.assertRegex(text, r"(?m)^permissions:\n  contents: read\n", name)

    def test_only_release_jobs_outside_pull_requests_can_write(self):
        for name, text in WORKFLOWS.items():
            for job, body in jobs(text).items():
                if re.search(r"^      [\w-]+: write$", body, re.M):
                    self.assertEqual(name, "release.yml", job)
                    self.assertIn(job, ("attest", "publish"))
                    self.assertIn("github.event_name != 'pull_request'", body, job)

    def test_actions_are_pinned(self):
        for name, text in FILES.items():
            for action in re.findall(r"uses:\s*(\S+)", text):
                if not action.startswith("./"):
                    self.assertRegex(action, r"^actions/[\w./-]+@(v\d+|[0-9a-f]{40})$", name)
                else:
                    target = ROOT / action
                    self.assertTrue(target.is_file() or (target / "action.yml").is_file(), action)

    def test_release_and_pull_requests_share_their_builds(self):
        ci, release = jobs(WORKFLOWS["ci.yml"]), jobs(WORKFLOWS["release.yml"])
        for shared, ci_job, release_job in (("packages", "packages", "build"), ("sb0", "sb0", "native-toolchain"),
                                            ("dialects", "dialects", "dialect-clients")):
            for body in (ci[ci_job], release[release_job]):
                self.assertIn(f"uses: ./.github/workflows/{shared}.yml", body)
        for job, body in release.items():
            self.assertNotRegex(body, r"\bbuild_sb0\.py|build_packages\.py|package_release\.py package\b", job)
        self.assertIn("compiler_cache: false", release["native-toolchain"])
        self.assertIn("require_server_evidence: true", release["native-toolchain"])

    def test_no_run_reads_another_runs_artifacts(self):
        for name, text in FILES.items():
            self.assertNotRegex(text, r"run-id:|gh run download|actions/artifacts", name)

    def test_release_runs_every_test_its_report_names(self):
        body = jobs(WORKFLOWS["release.yml"])["hosted-runtime"]
        steps, listed = body.split("--tests ", 1)
        self.assertEqual(listed.splitlines()[0].split(), package_release.HOSTED_RUNTIME_TESTS)
        for test in package_release.HOSTED_RUNTIME_TESTS:
            self.assertIn(Path(test).name, steps)

    def test_last_job_reports_on_every_other(self):
        for name, job in (("ci.yml", "result"), ("release.yml", "result"), ("rotation.yml", "result")):
            found = jobs(WORKFLOWS[name])
            needs = re.search(r"needs: \[([^\]]+)\]", found[job])[1].split(", ")
            self.assertCountEqual(needs, set(found) - {job}, name)
            self.assertRegex(found[job], r"if: always\(\)")
            title = re.search(r"^    name: (.+)$", found[job], re.M)[1]
            self.assertIn(f"self: {title}\n", found[job])

    def test_callers_of_ci_grant_what_its_report_asks(self):
        # GitHub refuses to start a workflow whose called job asks for more.
        for name, text in WORKFLOWS.items():
            for job, body in jobs(text).items():
                if "uses: ./.github/workflows/ci.yml" in body:
                    self.assertIn("      actions: read\n      checks: read\n", body, f"{name} {job}")

    def test_release_assembles_only_after_every_check(self):
        release = jobs(WORKFLOWS["release.yml"])
        needs = set(re.search(r"needs: \[([^\]]+)\]", release["assemble"])[1].split(", "))
        self.assertEqual(needs, set(release) - {"assemble", "attest", "publish", "result"})
        self.assertNotRegex(release["assemble"] + release["publish"], r"if: .*always\(\)")

    def test_machines_are_the_latest(self):
        # The exceptions have no -latest label.
        allowed = {"ubuntu-latest", "macos-latest", "windows-latest", "ubuntu-24.04-arm", "macos-15-intel", "windows-11-arm"}
        for name, text in WORKFLOWS.items():
            for runner in re.findall(r"runs-on: (\S+)$", text, re.M):
                self.assertIn(runner, allowed, name)


if __name__ == "__main__":
    unittest.main()
