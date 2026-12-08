"""Exercise encrypted tax fixture intake, frozen evidence and authorized comparison."""
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TestCase, override_settings

from .models import FinancialDocument, SyntheticSubmittedAssessment, SyntheticStudentAidDecision
from .synthetic_document_views import _backend
from .synthetic_tax_wage_documents import (
    CATEGORY, FictionalTaxWagePack, compare_submitted_tax_wages,
    read_submitted_tax_wage_case, store_fictional_tax_wage_document,
)
from .tax_wage_reconciliation import TaxWageReconciliationError
from .test_submitted_aid import SubmittedAidFixtureMixin, _SETTINGS


class TaxWageDocumentFixture(SubmittedAidFixtureMixin):
    return_cents = 4567900

    def save_answers(self, revision):
        if revision == 0:
            self.answers["household"] = {"members": [{
                "member_id": self.policy.member_ids[0], "role": "ADULT",
                "relationship": "PARENT_GUARDIAN", "resides_in_household": True,
                "financial_contributor": True, "student_link_id": None,
            }]}
        return super().save_answers(revision)

    def confirm(self):
        self.pack = FictionalTaxWagePack(
            self.scope["school_id"], self.scope["household_id"], self.scope["academic_year_id"],
            self.draft.pk, (UUID(self.policy.member_ids[0]),), (4567890,), self.return_cents)
        self.enterContext(self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=self.pack))
        self.tax_rows = [store_fictional_tax_wage_document(**self.scope, variant=variant)
                         for variant in ("return", "w2-1")]
        retry = store_fictional_tax_wage_document(**self.scope, variant="w2-1")
        self.assertEqual(retry.pk, self.tax_rows[1].pk)
        return super().confirm()

    def read_case(self, **changes):
        return read_submitted_tax_wage_case(**(self.director_scope | {"source_version": 1} | changes))

    def compare_case(self, **changes):
        values = self.director_scope | {"source_version": 1,
            "expected_review_digest": self.read_case().review_digest, "confirmed": True}
        return compare_submitted_tax_wages(**(values | changes))


@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}))
class SyntheticTaxWageDocumentTests(TaxWageDocumentFixture, TestCase):
    def test_encrypted_fixture_documents_bind_frozen_submission_and_match(self):
        self.assertEqual(FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).count(), 2)
        case = self.read_case()
        self.assertEqual(case.scope.submission_id, self.original.pk)
        self.assertEqual(case.scope.policy_sha256, self.policy_record.policy_sha256)
        self.assertEqual(case.scope.tax_year, 2025)
        self.assertEqual({str(form.source.document_id) for form in case.forms},
                         {str(row.pk) for row in self.tax_rows})
        self.assertTrue(all(str(row.pk) in self.original.document_ids for row in self.tax_rows))
        self.assertFalse(any(hasattr(form.source, "object_key") for form in case.forms))
        result = self.compare_case()
        self.assertEqual((result.status, result.w2_box1_total_cents, result.comparable_w2_cents,
                          result.return_line1a_cents), ("MATCH", 4567890, 4567900, 4567900))
        self.assertFalse(result.authorizes_assessment)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        with self.assertRaises(Http404):
            store_fictional_tax_wage_document(**self.scope, variant="w2-1")

    def test_school_grant_and_explicit_reviewer_permission_required(self):
        for user in (self.fixture["parent"], self.fixture["director_b"]):
            with self.subTest(user=user.pk), self.assertRaises((PermissionDenied, Http404)):
                self.read_case(user=user)
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticsubmittedassessment", codename="assess_synthetic_submitted_aid")
        self.fixture["director_a"].user_permissions.remove(permission)
        with self.assertRaises(PermissionDenied):
            self.read_case()

    def test_disabled_restricted_and_changed_source_held(self):
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False), self.assertRaises(Http404):
            self.read_case()
        with patch("jireh.financial_aid.synthetic_tax_wage_documents.restricted_profile_requested",
                   return_value=True), self.assertRaises(Http404):
            self.read_case()
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_source_changed$"):
            self.read_case(source_version=2)

    def test_approved_correction_requires_fresh_exact_source_confirmation(self):
        original = self.read_case()
        decision = self.amend()
        self.assertEqual(decision.applied_version, 2)
        current = self.read_case(source_version=2)
        self.assertEqual(current, self.read_case(source_version=None))
        self.assertEqual(current.scope.source_version, 2)
        self.assertEqual(current.scope.submission_id, original.scope.submission_id)
        self.assertNotEqual(current.scope.submission_sha256, original.scope.submission_sha256)
        self.assertNotEqual(current.review_digest, original.review_digest)
        self.assertEqual([form.source.document_id for form in current.forms],
                         [form.source.document_id for form in original.forms])
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_source_changed$"):
            self.read_case()
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_changed$"):
            compare_submitted_tax_wages(**self.director_scope, source_version=2,
                expected_review_digest=original.review_digest, confirmed=True)
        result = compare_submitted_tax_wages(**self.director_scope, source_version=2,
            expected_review_digest=current.review_digest, confirmed=True)
        self.assertEqual(result.status, "MATCH")
        self.assertFalse(result.authorizes_assessment)

    def test_confirmation_and_case_digest_checked(self):
        for change in ({"confirmed": False}, {"expected_review_digest": "0" * 64},
                       {"expected_review_digest": "\u00e9" * 64}, {"expected_review_digest": None}):
            with self.subTest(change=change), self.assertRaisesRegex(
                    TaxWageReconciliationError, "^tax_wage_review_changed$"):
                self.compare_case(**change)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_equal_policy_payload_republication_requires_new_confirmation(self):
        prior = self.read_case()
        policy = self.next_policy(self.payload)
        current = self.read_case()
        self.assertEqual(policy.policy_sha256, prior.scope.policy_sha256)
        self.assertNotEqual(prior.review_digest, current.review_digest)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_changed$"):
            self.compare_case(expected_review_digest=prior.review_digest)
        self.assertEqual(self.compare_case().status, "MATCH")

    def test_withdrawn_submission_invalidates_prior_confirmation(self):
        prior = self.read_case()
        self.amend(withdrawal=True)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_source_changed$"):
            compare_submitted_tax_wages(**self.director_scope, source_version=1,
                                       expected_review_digest=prior.review_digest, confirmed=True)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_missing_or_corrupt_document_fails_closed(self):
        with patch.object(_backend(), "get", return_value=b"incorrect fictional bytes"):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_document_integrity_failed$"):
                self.read_case()
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=replace(self.pack, wages_cents=(1,))):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_inventory_unresolved$"):
                self.read_case()

    def test_document_revision_must_match_the_frozen_identity(self):
        from .submitted_aid import _effective

        def wrong_revision(*args, **kwargs):
            state = _effective(*args, **kwargs)
            state["documents"] = [row | {"version": row["version"] + 1} if row["category"] == CATEGORY
                                  else row for row in state["documents"]]
            return state

        with patch("jireh.financial_aid.submitted_aid._effective", side_effect=wrong_revision):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_document_integrity_failed$"):
                self.read_case()


@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}))
class SyntheticTaxWageDiscrepancyTests(TaxWageDocumentFixture, TestCase):
    return_cents = 4500000

    def test_reviewed_fixture_discrepancy_does_not_authorize_assessment(self):
        result = self.compare_case()
        self.assertEqual(result.status, "DISCREPANCY")
        self.assertFalse(result.authorizes_assessment)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
