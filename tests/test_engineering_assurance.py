"""Offline regression coverage for exact-commit assurance evidence."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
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

    def test_bundle_admission_requires_six_independent_contexts(self):
        indices = [index for index, (name, _, _) in enumerate(assurance.CONTEXTS)
                   if name in assurance.BUNDLE_PREREQUISITES]
        self.assertEqual(len(indices), 6)
        runs = [self.check(index) for index in indices]
        self.assertEqual(assurance.bundle_prerequisite_state(self.report(*runs)), "READY")
        self.assertFalse(self.report(*runs)["all_listed_checks_pass"])
        self.assertEqual(assurance.bundle_prerequisite_state(self.report(*runs[:-1])), "PENDING")
        for conclusion in ("failure", "skipped", "cancelled"):
            bad = self.check(indices[0], conclusion=conclusion)
            self.assertEqual(assurance.bundle_prerequisite_state(self.report(bad, *runs[1:])), "HELD")
        self.assertEqual(assurance.bundle_prerequisite_state(
            self.report(self.check(indices[0], app={"id": 999}), *runs[1:])), "PENDING")
        self.assertEqual(assurance.bundle_prerequisite_state(
            self.report(*runs, self.check(indices[0], id=999))), "HELD")

    def test_automatic_admission_waits_for_pending_and_fails_closed_on_timeout(self):
        indices = [index for index, (name, _, _) in enumerate(assurance.CONTEXTS)
                   if name in assurance.BUNDLE_PREREQUISITES]
        passing = [self.check(index) for index in indices]
        pending = [self.check(indices[0], status="in_progress", conclusion=None), *passing[1:]]
        calls = []
        clock = [0]

        def fetch(repo, sha, token):
            self.assertEqual((repo, sha, token), (self.repo, self.sha, "fixture"))
            runs = pending if not calls else passing
            calls.append(True)
            return {"total_count": len(runs), "check_runs": runs}

        def sleep(seconds):
            clock[0] += seconds

        state, _ = assurance.automatic_bundle_admission(
            self.repo, self.sha, "fixture", wait_seconds=30, fetch=fetch,
            sleep=sleep, monotonic=lambda: clock[0])
        self.assertEqual(state, "READY")
        self.assertEqual(len(calls), 2)
        state, _ = assurance.automatic_bundle_admission(
            self.repo, self.sha, "fixture", wait_seconds=0,
            fetch=lambda *_: {"total_count": len(pending), "check_runs": pending},
            sleep=sleep, monotonic=lambda: clock[0])
        self.assertEqual(state, "PENDING")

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


class AssuranceWorkflowIdentityTests(unittest.TestCase):
    def setUp(self):
        self.workflow = (
            _PATH.parents[1] / ".github/workflows/engineering-assurance.yml"
        ).read_text(encoding="utf-8")

    def test_workflow_uses_one_source_identity(self):
        expression = "SOURCE_SHA: ${{ github.event.workflow_run.head_sha || github.sha }}"
        self.assertEqual(self.workflow.count(expression), 1)
        self.assertIn("ref: ${{ env.SOURCE_SHA }}", self.workflow)
        self.assertIn("name: engineering-assurance-${{ env.SOURCE_SHA }}", self.workflow)
        self.assertIn('--repo "$GITHUB_REPOSITORY" --sha "$SOURCE_SHA"', self.workflow)
        self.assertLess(self.workflow.index(expression), self.workflow.index("ref: ${{ env.SOURCE_SHA }}"))

    def test_workflow_rejects_mismatched_checkout_before_tests_and_collection(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", directory, *args], text=True,
                ).strip()

            git("init", "-q")
            for message in ("historical source", "newer source"):
                git("-c", "user.name=Fictional Test", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", message)
                if message == "historical source":
                    historical = git("rev-parse", "HEAD")
            newer = git("rev-parse", "HEAD")
            self.assertNotEqual(historical, newer)
            for step, command in (
                ("Verify exact source and run assurance tests", "python -m unittest"),
                ("Collect read-only check evidence", "python scripts/engineering_assurance.py"),
            ):
                block = self.workflow.split(f"      - name: {step}\n", 1)[1].split("\n      - ", 1)[0]
                self.assertIn("shell: bash", block)
                run = textwrap.dedent(block.split("        run: |\n", 1)[1])
                guard, separator, tail = run.partition("\npython ")
                self.assertTrue(separator)
                self.assertTrue(("python " + tail).startswith(command))
                # Execute the workflow's actual pre-command guard in a disposable
                # repository; a sentinel stands in for the protected command.
                script = guard + "\nprintf 'admitted\\n'\n"
                for expected, admitted in ((newer, True), (historical, False), ("main", False), ("", False)):
                    with self.subTest(step=step, expected=expected):
                        result = subprocess.run(
                            ["bash", "-c", script], cwd=directory,
                            env={**os.environ, "SOURCE_SHA": expected}, capture_output=True, text=True,
                        )
                        self.assertEqual(result.returncode == 0, admitted, result.stderr)
                        self.assertEqual("admitted\n" in result.stdout, admitted)
                git("checkout", "--detach", "-q", historical)
                result = subprocess.run(
                    ["bash", "-c", script], cwd=directory,
                    env={**os.environ, "SOURCE_SHA": historical}, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("admitted\n", result.stdout)
                git("checkout", "--detach", "-q", newer)
