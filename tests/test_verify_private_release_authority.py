import base64
import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "verify_private_release_authority",
    Path(__file__).resolve().parents[1] / "scripts/verify_private_release_authority.py")
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)
APPROVAL, REQUIRED, SOURCE = v.APPROVAL, v.REQUIRED, v.SOURCE
approval_digest, authorize = v.approval_digest, v.authorize

REPO = "Arete0920/private-fixture"
CALLER = "a" * 40
REVISION = "b" * 40
REPO_ID = 42
SOURCE_MAIN = f"repos/{SOURCE}/branches/main"
CALLER_MAIN = f"repos/{REPO}/branches/main"
CALLER_META = f"repos/{REPO}"
APPROVAL_PATH = f"repos/{SOURCE}/contents/{APPROVAL}?ref={REVISION}"
CHECKS = f"repos/{SOURCE}/commits/{REVISION}/check-runs?per_page=100"


class AuthorityTests(unittest.TestCase):
    def setUp(self):
        self.records = {
            SOURCE_MAIN: {"name": "main", "protected": True, "commit": {"sha": REVISION}},
            CALLER_MAIN: {"name": "main", "protected": False, "commit": {"sha": CALLER}},
            CALLER_META: {"full_name": REPO, "owner": {"login": "Arete0920"}, "id": REPO_ID,
                          "private": True, "default_branch": "main"},
            APPROVAL_PATH: {"type": "file", "encoding": "base64", "content": base64.b64encode(
                (approval_digest(REPO, REPO_ID, CALLER) + "\n").encode()).decode()},
            CHECKS: {"total_count": len(REQUIRED), "check_runs": [
                {"name": name, "head_sha": REVISION, "status": "completed", "conclusion": "success"}
                for name in sorted(REQUIRED)]},
        }

    def check(self, api=None, caller=CALLER, source=REVISION, repo=REPO):
        return authorize(api or (lambda key: copy.deepcopy(self.records[key])), repo, caller, source)

    def test_private_unprotected_exact_commit_is_admitted(self):
        receipt = self.check()
        self.assertEqual(receipt["result"], "AUTHORIZED_CALLER_ONLY")
        self.assertEqual(receipt["workflow_sha"], CALLER)
        self.assertFalse(receipt["commercial_release_authorized"])

    def test_changed_caller_rejected_even_if_main_matches(self):
        self.records[CALLER_MAIN]["commit"]["sha"] = "c" * 40
        with self.assertRaises(ValueError):
            self.check(caller="c" * 40)

    def test_unapproved_private_caller_even_when_protected(self):
        self.records[CALLER_MAIN]["protected"] = True
        self.records[APPROVAL_PATH]["content"] = base64.b64encode(b"0" * 64 + b"\n").decode()
        with self.assertRaises(ValueError):
            self.check()

    def test_approval_missing(self):
        del self.records[APPROVAL_PATH]
        with self.assertRaises(KeyError):
            self.check()

    def test_public_destination_rejected(self):
        self.records[CALLER_META]["private"] = False
        with self.assertRaises(ValueError):
            self.check()

    def test_repo_recreation_rejected(self):
        self.records[CALLER_META]["id"] += 1
        with self.assertRaises(ValueError):
            self.check()

    def test_source_unprotected_rejected(self):
        self.records[SOURCE_MAIN]["protected"] = False
        with self.assertRaises(ValueError):
            self.check()

    def test_source_moved_rejected(self):
        self.records[SOURCE_MAIN]["commit"]["sha"] = "c" * 40
        with self.assertRaises(ValueError):
            self.check()

    def test_approval_malformed_rejected(self):
        self.records[APPROVAL_PATH]["content"] = base64.b64encode(b"0" * 64).decode()
        with self.assertRaises(ValueError):
            self.check()

    def test_source_check_failed_rejected(self):
        self.records[CHECKS]["check_runs"][0]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            self.check()

    def test_duplicate_check_rejected(self):
        self.records[CHECKS]["check_runs"].append(self.records[CHECKS]["check_runs"][0])
        self.records[CHECKS]["total_count"] += 1
        with self.assertRaises(ValueError):
            self.check()

    def test_incomplete_check_inventory_rejected(self):
        self.records[CHECKS]["total_count"] += 1
        with self.assertRaises(ValueError):
            self.check()

    def test_change_during_authorization_rejected(self):
        calls = 0
        def api(key):
            nonlocal calls
            value = copy.deepcopy(self.records[key])
            if key == CALLER_MAIN:
                calls += 1
                if calls == 2:
                    value["commit"]["sha"] = "c" * 40
            return value
        with self.assertRaises(ValueError):
            self.check(api=api)


if __name__ == "__main__":
    unittest.main()
