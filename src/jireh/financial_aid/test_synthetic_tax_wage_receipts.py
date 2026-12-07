"""Durable fictional tax wage review receipts, integrity and replay."""
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin

from .models import SyntheticTaxWageReview, SyntheticSubmittedAssessment, SyntheticStudentAidDecision
from .synthetic_tax_wage_documents import _review_case
from .synthetic_tax_wage_receipts import (
    _receipt, read_current_tax_wage_review, record_submitted_tax_wage_review,
)
from .tax_wage_reconciliation import TaxWageReconciliationError
from .test_synthetic_tax_wage_documents import TaxWageDocumentFixture, _SETTINGS


@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}))
class SyntheticTaxWageReceiptTests(TaxWageDocumentFixture, TestCase):
    def record_review(self, **changes):
        arguments = self.director_scope | {"source_version": 1, "action_id": uuid4(),
            "expected_review_digest": self.read_case().review_digest, "confirmed": True}
        return record_submitted_tax_wage_review(**(arguments | changes))

    def read_receipt(self, receipt, **changes):
        return read_current_tax_wage_review(**(self.director_scope | {
            "source_version": 1, "receipt_id": receipt.receipt_id} | changes))

    def test_receipt_is_encrypted_idempotent_and_does_not_authorize_awards(self):
        first = self.record_review()
        row = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
        self.assertNotIn(b"4567890", bytes(row.review_ciphertext))
        self.assertNotIn(b"MATCH", bytes(row.review_ciphertext))
        self.assertEqual(self.record_review(action_id=first.action_id), first)
        self.assertEqual(self.read_receipt(first), first)
        self.assertFalse(first.comparison.authorizes_assessment)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_conflict$"):
            self.record_review()
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_ciphertext_tamper_is_rejected_on_reconstruction(self):
        first = self.record_review()
        row = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
        with transaction.atomic():
            case, reviewer, grant, policy = _review_case(**self.director_scope, source_version=1)
            encrypted = bytes(row.review_ciphertext)
            row.review_ciphertext = encrypted[:-1] + bytes((encrypted[-1] ^ 1,))
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_receipt_integrity_failed$"):
                _receipt(row, case, reviewer, grant, policy)
        self.assertEqual(self.read_receipt(first), first)

    def test_new_policy_does_not_destroy_or_reauthorize_historical_review(self):
        first = self.record_review()
        self.next_policy(self.payload)
        with self.assertRaises(Http404):
            self.read_receipt(first)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_conflict$"):
            self.record_review(action_id=first.action_id)
        second = self.record_review()
        self.assertNotEqual(first.policy_id, second.policy_id)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 2)

    def test_other_school_family_and_disabled_workflow_cannot_read_receipt(self):
        first = self.record_review()
        for user in (self.fixture["parent"], self.fixture["director_b"]):
            with self.subTest(user=user.pk), self.assertRaises((PermissionDenied, Http404)):
                self.read_receipt(first, user=user)
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False), self.assertRaises(Http404):
            self.read_receipt(first)

    def test_restricted_service_uses_validated_scoped_journal_and_exact_retry(self):
        from .test_restricted_service_adapters import RestrictedGateway

        with RestrictedGateway(self) as gateway, patch.object(SyntheticTaxWageReview.objects, "filter",
                side_effect=AssertionError("Private ORM query attempted")):
            first = self.record_review()
            self.assertEqual(self.record_review(action_id=first.action_id), first)
            self.assertEqual(self.read_receipt(first), first)
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_conflict$"):
                self.record_review()
            with self.assertRaises(Http404):
                self.read_receipt(first, receipt_id=uuid4())
            with self.assertRaises(PermissionDenied):
                self.read_receipt(first, user=self.fixture["parent"])
            self.assertFalse(first.comparison.authorizes_assessment)
            self.assertEqual(sum(name == "tax_review_append" for name, _ in gateway.calls), 1)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)

    def test_restricted_append_wrong_identity_and_bad_wire_roll_back(self):
        from .test_restricted_service_adapters import RestrictedGateway
        from jireh.runtime import restricted_transition_client as transitions
        from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

        with RestrictedGateway(self, wrong_id=True), self.assertRaisesRegex(
                TaxWageReconciliationError, "^tax_wage_receipt_integrity_failed$"):
            self.record_review()
        self.assertFalse(SyntheticTaxWageReview.objects.exists())
        with RestrictedGateway(self) as gateway:
            def malformed(**values):
                row = gateway.tax_read(**values)
                if row is not None:
                    row["review_ciphertext_hex"] = "not hexadecimal"
                return row

            with patch.object(transitions, "tax_review_read", side_effect=malformed), self.assertRaises(
                    RestrictedTransitionUnavailable):
                self.record_review()
        self.assertFalse(SyntheticTaxWageReview.objects.exists())

    def test_postgresql_guards_block_mutation_and_unscoped_insert(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL receipt guard")
        first = self.record_review()
        row = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticTaxWageReview.objects.filter(pk=row.pk).update(review_ciphertext=b"x" * 29)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticTaxWageReview.objects.bulk_create([SyntheticTaxWageReview(
                action_id=uuid4(), submission_id=row.submission_id, policy_id=row.policy_id,
                reviewer_id=self.fixture["parent"].pk, reviewer_grant_id=row.reviewer_grant_id,
                source_version=1, tax_year=2025, confirmation_digest="0" * 64,
                reviewed_at=row.reviewed_at, review_ciphertext=row.review_ciphertext)])
        self.assertEqual(self.read_receipt(first), first)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}))
class RestrictedTaxReviewPostgresTests(RestrictedPostgresLoginMixin, TaxWageDocumentFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_customer_login_tax_receipt_scope_immutability_and_readback(self):
        from psycopg.errors import CheckViolation, InsufficientPrivilege

        case = self.read_case()
        action = uuid4()
        with transaction.atomic():
            first = record_submitted_tax_wage_review(**self.director_scope, source_version=1,
                action_id=action, expected_review_digest=case.review_digest, confirmed=True)
            row = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
            args = (row.pk, row.action_id, row.reviewer_id, row.submission_id, row.policy_id,
                    row.confirmation_digest, row.reviewed_at, bytes(row.review_ciphertext))
            transaction.set_rollback(True)
        self.assertFalse(SyntheticTaxWageReview.objects.exists())
        append = "SELECT public.jireh_restricted_tax_review_append_v1(%s,%s,%s,%s,%s,%s,%s,%s)"
        read = "SELECT public.jireh_restricted_tax_review_read_v1(%s,%s,%s,%s)"
        scope = args[2:6]
        table = "public.financial_aid_synthetictaxwagereview"
        for position, invalid in ((2, self.fixture["parent"].pk), (2, self.fixture["director_b"].pk),
                                  (3, uuid4()), (4, uuid4()), (5, "invalid"),
                                  (6, timezone.now() + timedelta(days=1)), (7, b"short")):
            changed = list(args)
            changed[position] = invalid
            with self.subTest(position=position), self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(append, changed)
            self.assertFalse(SyntheticTaxWageReview.objects.exists())
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute("SELECT current_user, session_user").fetchone(),
                             (self.customer_role, self.customer_role))
            self.assertEqual(customer.execute(read, scope).fetchone(), ({"receipt": None},))
            self.assertEqual(customer.execute(append, args).fetchone(), (row.pk,))
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(append, args).fetchone(), (row.pk,))
            wire = customer.execute(read, scope).fetchone()[0]["receipt"]
            self.assertEqual(wire["id"], str(row.pk))
            self.assertEqual(wire["review_ciphertext_hex"], args[-1].hex())
            self.assertEqual(customer.execute(read, (*scope[:-1], "0" * 64)).fetchone(), ({"receipt": None},))
        for invalid in ((self.fixture["parent"].pk, *scope[1:]),
                        (self.fixture["director_b"].pk, *scope[1:]),
                        (scope[0], scope[1], uuid4(), scope[3])):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(read, invalid)
        for invalid in ((uuid4(), *args[1:]), (args[0], uuid4(), *args[2:]), (*args[:-1], b"x" * 29)):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(append, invalid)
        for sql in ("SELECT id FROM " + table, "INSERT INTO " + table + " DEFAULT VALUES",
                    "UPDATE " + table + " SET confirmation_digest='changed'", "DELETE FROM " + table):
            with self.assertRaises(InsufficientPrivilege), self.customer_connection() as customer:
                customer.execute(sql)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)
        self.assertEqual(read_current_tax_wage_review(**self.director_scope, source_version=1,
                                                      receipt_id=row.pk), first)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        from jireh.schools.models import GrantTransitionEvent, SchoolStaffAccess

        grant_id = row.reviewer_grant_id
        grant_epoch = SchoolStaffAccess.objects.get(pk=grant_id).updated_at
        SchoolStaffAccess.objects.filter(pk=grant_id).update(is_active=False)
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(read, scope)
        SchoolStaffAccess.objects.filter(pk=grant_id).update(is_active=True)
        # QuerySet.update intentionally leaves updated_at unchanged: immutable
        # transition events, not a caller-maintained timestamp, must invalidate reliance.
        self.assertEqual(SchoolStaffAccess.objects.get(pk=grant_id).updated_at, grant_epoch)
        events = GrantTransitionEvent.objects.filter(grant_kind=GrantTransitionEvent.KIND_STAFF,
            grant_id=grant_id, created_at__gt=row.reviewed_at).order_by("created_at")
        self.assertEqual(list(events.values_list("action", flat=True)), [
            GrantTransitionEvent.ACTION_REVOKED, GrantTransitionEvent.ACTION_REACTIVATED])
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(read, scope).fetchone(), ({"receipt": None},))
        with self.assertRaises(CheckViolation), self.customer_connection() as customer:
            customer.execute(append, args)
        self.next_policy(self.payload)
        for sql, values in ((read, scope), (append, args)):
            with self.assertRaises(CheckViolation), self.customer_connection() as customer:
                customer.execute(sql, values)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)
