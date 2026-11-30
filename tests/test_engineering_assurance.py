"""Offline regression coverage for exact-commit assurance evidence."""

import importlib.util
from pathlib import Path
import unittest

_PATH = Path(__file__).resolve().parents[1] / "scripts/engineering_assurance.py"
_SPEC = importlib.util.spec_from_file_location("engineering_assurance", _PATH)
assurance = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(assurance)


class EngineeringAssuranceTests(unittest.TestCase):
    repo = "Arete0920/Jirehfinancialaid"
    sha = "a" * 40

    def check(self, index=0, **changes):
        name, app_id, _ = assurance.CONTEXTS[index]
        return {"name": name, "app": {"id": app_id}, "id": index + 1,
                "head_sha": self.sha, "status": "completed", "conclusion": "success",
                **changes}

    def report(self, *runs, count=None):
        return assurance.build_report(
            self.repo, self.sha,
            {"total_count": len(runs) if count is None else count, "check_runs": list(runs)},
            "2026-11-30T00:00:00+00:00",
        )

    def test_all_exact_checks_pass_but_release_not_authorized(self):
        result = self.report(*(self.check(index) for index in range(len(assurance.CONTEXTS))))
        self.assertTrue(result["all_listed_checks_pass"])
        self.assertFalse(result["authorizes_release"])
        self.assertEqual(result["source_sha"], self.sha)
        self.assertIn("Release authorization: not granted", assurance.render_markdown(result))

    def test_missing_running_and_nonpassing_are_never_green(self):
        result = self.report(self.check(0), self.check(1, status="in_progress", conclusion=None),
                             self.check(2, conclusion="skipped"), self.check(3, conclusion="failure"))
        self.assertEqual([row["state"] for row in result["checks"][:5]],
                         ["PASS", "PENDING", "NOT PASSED", "NOT PASSED", "NOT OBSERVED"])
        self.assertFalse(result["all_listed_checks_pass"])

    def test_wrong_app_does_not_satisfy_expected_context(self):
        result = self.report(self.check(app={"id": 999}))
        self.assertEqual(result["checks"][0]["state"], "NOT OBSERVED")

    def test_duplicate_context_is_ambiguous(self):
        result = self.report(self.check(), self.check(id=100))
        self.assertEqual(result["checks"][0]["state"], "AMBIGUOUS")
        self.assertFalse(result["all_listed_checks_pass"])

    def test_incomplete_and_mismatched_records_fail_closed(self):
        for runs, count in (
            ([self.check(head_sha="b" * 40)], 1),
            ([self.check()], 2),
            ([self.check(), self.check()], 2),
            ([self.check(app=None)], 1),
        ):
            with self.subTest(runs=runs, count=count), self.assertRaises(ValueError):
                self.report(*runs, count=count)

    def test_output_directory_is_fixed(self):
        self.assertEqual(assurance.OUTPUT_DIR, _PATH.parents[1] / "artifacts" / "assurance")

    def test_identity_validation(self):
        for repo, sha in (("example/../x", self.sha), (self.repo, "main"), ("a/..", self.sha)):
            with self.subTest(repo=repo, sha=sha), self.assertRaises(ValueError):
                assurance.validate_identity(repo, sha)
