"""A job that did not run is named, explained and never counted as passed."""
import unittest

from ci_outcome import CANCELLED, FAILED, NO_MACHINE, PASSED, SKIPPED, classify, report

# As the jobs and annotations APIs answered for run 52269266668, attempt 1.
NO_MAC = {"name": "Native qualification (macos-latest) / Native profile (macos-latest, wide)", "conclusion": "cancelled",
          "labels": ["macos-latest"], "runner_id": 0, "steps": []}
NO_MAC_NOTES = ["The job was not acquired by Runner of type hosted even after multiple attempts",
                "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."]
GOOD = {"name": "Packages / Build windows packages", "conclusion": "success", "labels": ["ubuntu-latest"], "runner_id": 7,
        "steps": [{"name": "Compile", "conclusion": "success"}]}
BAD = {"name": "SB0 / Build and check SB0X and SB0K", "conclusion": "failure", "labels": ["ubuntu-latest"], "runner_id": 8,
       "steps": [{"name": "Checkout", "conclusion": "success"}, {"name": "Build, verify and package", "conclusion": "failure"}]}


def outcome(jobs, needs=None, cancelled=False):
    lines, notes, good = report(jobs, needs or {}, run_id="123", repository="SB0LTD/ramsql", cancelled=cancelled)
    return "\n".join(lines), "\n".join(notes), good


class OutcomeTests(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(classify(GOOD, [])[0], PASSED)
        self.assertEqual(classify({"conclusion": "skipped"}, [])[0], SKIPPED)
        self.assertEqual(classify(NO_MAC, NO_MAC_NOTES)[0], NO_MACHINE)
        self.assertEqual(classify(NO_MAC, [])[0], CANCELLED)
        self.assertEqual(classify(dict(NO_MAC, runner_id=5), NO_MAC_NOTES)[0], CANCELLED)
        self.assertEqual(classify(BAD, []), (FAILED, "failed in: Build, verify and package"))
        for conclusion in ("timed_out", "startup_failure", "action_required", None):
            self.assertEqual(classify({"conclusion": conclusion, "status": "completed"}, [])[0], FAILED)

    def test_missing_machine_is_plain_and_does_not_pass(self):
        text, notes, good = outcome([(GOOD, []), (NO_MAC, NO_MAC_NOTES)], {"native": {"result": "cancelled"}})
        self.assertFalse(good)
        self.assertIn("No test failed", text)
        self.assertIn("no macos-latest machine to give; none of its tests ran", text)
        self.assertIn("gh run rerun 123 --failed --repo SB0LTD/ramsql", text)
        self.assertIn("::error title=Did not run: no machine::" + NO_MAC["name"], notes)

    def test_failure_beside_a_missing_machine_stays_a_failure(self):
        text, _, good = outcome([(BAD, []), (NO_MAC, NO_MAC_NOTES)])
        self.assertFalse(good)
        self.assertNotIn("No test failed", text)
        self.assertIn("failed in: Build, verify and package", text)

    def test_pass_needs_every_source_to_agree(self):
        self.assertTrue(outcome([(GOOD, []), ({"name": "x", "conclusion": "skipped"}, [])],
                                {"a": {"result": "success"}, "b": {"result": "skipped"}})[2])
        text, notes, good = outcome([(GOOD, [])], {"sb0": {"result": "failure"}})
        self.assertFalse(good)
        self.assertIn("sb0", text)
        self.assertIn("sb0", notes)
        self.assertFalse(outcome([])[2])
        self.assertFalse(outcome([(GOOD, [])], cancelled=True)[2])


if __name__ == "__main__":
    unittest.main()
