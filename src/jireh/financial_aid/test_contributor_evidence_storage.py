"""Private evidence persistence using an actual disposable contributor grant."""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, override_settings
from django.utils import timezone

from jireh.runtime.customer_contributor_sessions import ContributorFixtureGrant, independent_contributor_review_required
from jireh.schools.models import Household, HouseholdAccess
from . import test_submitted_aid as fixtures
from .contributor_evidence_storage import read_private_contributor_evidence, save_private_contributor_evidence
from .contributor_financial_evidence import ContributorEvidenceError
from .detailed_financial_profile import PROFILE_VERSION
from .models import SyntheticContributorEvidence
from .services import get_or_create_annual_draft
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION
from .synthetic_application_review import read_fictional_application_review
from .synthetic_consent import record_collection_consent
from .synthetic_questionnaire_storage import _policy_for_draft, save_fictional_questionnaire


@override_settings(**(fixtures._SETTINGS | {
    "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE": True,
    "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE": True,
}))
class PrivateContributorStorageTests(fixtures.SubmittedAidFixtureMixin, TestCase):
    staged_detailed_payload = fixtures.SubmittedAidTests.staged_detailed_payload

    def setUp(self):
        super().setUp()
        record = self.next_policy(self.staged_detailed_payload())
        parent = get_user_model().objects.create_user(username="private-evidence-parent")
        self.contributor = get_user_model().objects.create_user(username="private-evidence-contributor")
        household = Household.objects.create(school_id=record.school_id, name="Private fictional household")
        HouseholdAccess.objects.create(user=parent, household=household)
        self.private_scope = self.scope | {"user": parent, "household_id": household.pk}
        ids = (record.school_id, household.pk, record.academic_year_id)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, ids)))
        self.private_draft = get_or_create_annual_draft(**self.private_scope)
        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        members = (str(uuid4()), str(uuid4()))
        record_collection_consent(**self.private_scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        policy = _policy_for_draft(self.private_draft, key, replace(self.policy, member_ids=members))
        answers = {"financial_profile": {"version": PROFILE_VERSION, "reporting_year": 2026,
                                         "income": {"wages": 1234567}},
                   "household": {"members": [
                       {"member_id": member, "role": "ADULT", "relationship": relationship,
                        "resides_in_household": True, "financial_contributor": True, "student_link_id": None}
                       for member, relationship in zip(members, ("PARENT_GUARDIAN", "SPOUSE_PARTNER"), strict=True)]}}
        self.save_household = dict(**self.private_scope, key=key, catalog=self.catalog, policy=policy, answers=answers)
        save_fictional_questionnaire(**self.save_household, expected_revision=0)
        from uuid import UUID
        self.grant = ContributorFixtureGrant(uuid4(), self.contributor.pk, *ids, self.private_draft.pk,
                                              UUID(members[1]), 1, timezone.now() + timedelta(minutes=10))
        self.enterContext(self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(self.grant,)))
        self.access = dict(user=self.contributor, grant_id=self.grant.grant_id)
        self.profile = {"version": PROFILE_VERSION, "reporting_year": 2026, "income": {"wages": 7654321}}
        self.args = dict(**self.access, action_id=uuid4(), expected_revision=0, profile=self.profile,
                         use_affirmed=True, use_version=USE_CONSENT_VERSION,
                         accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION, exclusively_attributable=True)

    def test_encrypted_revision_retry_and_revocation_hold(self):
        self.assertEqual(read_private_contributor_evidence(**self.access), {"revision": 0, "profile": None})
        first = save_private_contributor_evidence(**self.args)
        self.assertEqual(first, {"revision": 1, "profile": self.profile})
        self.assertEqual(save_private_contributor_evidence(**self.args), first)
        self.assertEqual(read_private_contributor_evidence(**self.access), first)
        row = SyntheticContributorEvidence.objects.get(application=self.private_draft)
        self.assertNotIn(b"7654321", bytes(row.ciphertext))
        with self.assertRaisesRegex(ContributorEvidenceError, "contributor_action_conflict"):
            save_private_contributor_evidence(**(self.args | {"profile": self.profile | {"income": {"wages": 1}}}))
        with self.assertRaisesRegex(ContributorEvidenceError, "contributor_revision_changed"):
            save_private_contributor_evidence(**(self.args | {"action_id": uuid4()}))
        revised = self.profile | {"income": {"wages": 0}}
        second = save_private_contributor_evidence(**(self.args | {"action_id": uuid4(), "expected_revision": 1,
                                                                 "profile": revised}))
        self.assertEqual(second, {"revision": 2, "profile": revised})
        self.assertEqual(SyntheticContributorEvidence.objects.filter(application=self.private_draft).count(), 2)
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidence.objects.filter(pk=row.pk).update(ciphertext=b"tampered")
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticContributorEvidence.objects.filter(pk=row.pk).delete()
        with self.assertRaises(Http404):
            read_private_contributor_evidence(**(self.access | {"user": self.private_scope["user"]}))
        hold = "Independent contributor financial review is required before submission."
        self.assertTrue(independent_contributor_review_required(self.private_draft))
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(), JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE=False):
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**self.access)
            review = read_fictional_application_review(**self.private_scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
            self.assertIn(hold, review["reasons"])
            self.assertIsNone(review["confirmation"])
            self.assertNotIn("7654321", str(review["detailed_profile"]))

    def test_invalid_consent_and_changed_grant_or_questionnaire_fail_closed(self):
        with self.assertRaises(ContributorEvidenceError):
            save_private_contributor_evidence(**(self.args | {"accuracy_affirmed": False}))
        self.assertFalse(SyntheticContributorEvidence.objects.filter(application=self.private_draft).exists())
        save_private_contributor_evidence(**self.args)
        with self.settings(JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS=(replace(self.grant, expires_at=self.grant.expires_at + timedelta(minutes=1)),)):
            with self.assertRaises(Http404):
                read_private_contributor_evidence(**self.access)
        save_fictional_questionnaire(**self.save_household, expected_revision=1)
        with self.assertRaises(Http404):
            read_private_contributor_evidence(**self.access)
        self.assertTrue(independent_contributor_review_required(self.private_draft))
