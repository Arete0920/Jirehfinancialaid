"""Private evidence contract tests; all values and identities are fictional."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import unittest
from uuid import uuid4

from .contributor_financial_evidence import (
    ContributorEvidenceBinding, ContributorEvidenceError,
    open_contributor_evidence, seal_contributor_evidence,
)
from .detailed_financial_profile import PROFILE_VERSION
from .submission_contract import ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION


class PrivateContributorEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.binding = ContributorEvidenceBinding(*(uuid4() for _ in range(6)), 17, 2, 1,
                                                  "a" * 64, "b" * 64, 2026, "2026-06-30")
        self.key = bytes(range(32))
        self.profile = {"version": PROFILE_VERSION, "reporting_year": 2026,
                        "income": {"wages": 7654321, "interest_dividends": 0},
                        "assets": {"balance_date": "2026-06-30", "checking": 120000},
                        "debts": {"complete": "YES"}}
        self.args = {"binding": self.binding, "key": self.key, "profile": self.profile,
                     "observed_at": datetime(2026, 11, 30, tzinfo=timezone.utc), "use_affirmed": True,
                     "use_version": USE_CONSENT_VERSION, "accuracy_affirmed": True,
                     "accuracy_version": ACCURACY_VERSION, "exclusively_attributable": True}

    def test_round_trip_preserves_reported_amounts_missing_and_zero_with_consent(self):
        encrypted = seal_contributor_evidence(**self.args)
        self.assertNotIn(b"7654321", encrypted)
        self.assertNotEqual(encrypted, seal_contributor_evidence(**self.args))
        saved = open_contributor_evidence(binding=self.binding, key=self.key, ciphertext=encrypted)
        self.assertEqual(saved["profile"], self.profile)
        self.assertNotIn("business", saved["profile"]["income"])
        self.assertEqual(saved["profile"]["income"]["interest_dividends"], 0)
        self.assertEqual(saved["use_sha256"], USE_CONSENT_SHA256)
        self.assertEqual(saved["accuracy_sha256"], ACCURACY_SHA256)
        self.assertEqual(saved["observed_at"], "2026-11-30T00:00:00+00:00")

    def test_ciphertext_cannot_be_rebound_to_another_identity_scope_or_revision(self):
        encrypted = seal_contributor_evidence(**self.args)
        changes = {name: uuid4() for name in ("grant_id", "application_id", "school_id", "household_id",
                                              "academic_year_id", "member_id")}
        changes.update(actor_user_id=18, questionnaire_revision=3, evidence_revision=2,
                       grant_sha256="c" * 64, policy_sha256="d" * 64, reporting_year=2025,
                       balance_date="2026-07-01")
        for name, value in changes.items():
            with self.subTest(name=name), self.assertRaisesRegex(ContributorEvidenceError, "^contributor_evidence_invalid$"):
                open_contributor_evidence(binding=replace(self.binding, **{name: value}), key=self.key,
                                          ciphertext=encrypted)
        for value, key in ((encrypted[:-1] + bytes([encrypted[-1] ^ 1]), self.key),
                           (encrypted, b"x" * 32), (encrypted[:12], self.key)):
            with self.assertRaises(ContributorEvidenceError):
                open_contributor_evidence(binding=self.binding, key=key, ciphertext=value)

    def test_requires_explicit_fresh_affirmations_and_exclusive_attribution(self):
        for change in ({"use_affirmed": False}, {"use_affirmed": 1}, {"accuracy_affirmed": False},
                       {"use_version": "obsolete"}, {"accuracy_version": "obsolete"},
                       {"exclusively_attributable": False}):
            with self.subTest(change=change), self.assertRaisesRegex(ContributorEvidenceError, "^contributor_affirmation_required$"):
                seal_contributor_evidence(**(self.args | change))

    def test_rejects_cross_household_fields_unapproved_data_shapes_and_wrong_dates(self):
        profiles = [self.profile | {"housing": {"tenure": "RENT"}},
                    self.profile | {"household": {"members": []}}, self.profile | {"reporting_year": 2025}]
        for field, value in (("wages", True), ("wages", -1), ("wages", 1.2), ("student_name", "Fictional child")):
            profile = deepcopy(self.profile)
            profile["income"][field] = value
            profiles.append(profile)
        for assets in ({"checking": 1}, {"balance_date": "2026-06-29", "checking": 1}):
            profiles.append(self.profile | {"assets": assets})
        for profile in profiles:
            with self.subTest(profile=profile), self.assertRaisesRegex(ContributorEvidenceError, "^contributor_evidence_invalid$"):
                seal_contributor_evidence(**(self.args | {"profile": profile}))

    def test_rejects_noncanonical_or_invalid_trusted_bindings(self):
        for change in ({"actor_user_id": True}, {"evidence_revision": 0}, {"policy_sha256": "A" * 64},
                       {"balance_date": "2026-02-30"}):
            with self.subTest(change=change), self.assertRaises(ContributorEvidenceError):
                seal_contributor_evidence(**(self.args | {"binding": replace(self.binding, **change)}))
        with self.assertRaises(ContributorEvidenceError):
            seal_contributor_evidence(**(self.args | {"observed_at": datetime(2026, 11, 30)}))
