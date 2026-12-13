"""Durable fictional tax wage review receipts, integrity and replay."""
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from hashlib import sha256
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jireh.runtime.restricted_config import RestrictedRuntimeConfig
from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX
from jireh.schools.models import SyntheticFinancialScopeAdmission
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin

from .models import SyntheticTaxWageReview, SyntheticSubmittedAssessment, SyntheticStudentAidDecision
from .synthetic_document_views import _backend
from .synthetic_tax_wage_documents import (
    _review_case, build_durable_tax_pack_admission, read_submitted_tax_document,
    store_fictional_tax_wage_document,
)
from .synthetic_tax_wage_receipts import (
    _receipt, read_current_tax_wage_review, read_submitted_tax_review_panel, record_submitted_tax_wage_review,
)
from .tax_wage_reconciliation import TaxWageReconciliationError
from .synthetic_tax_income import FictionalTaxFilingException, FictionalTaxIncomePack
from .test_submitted_aid import SubmittedAidFixtureMixin
from .test_synthetic_tax_income import TAX_INCOME_SETTINGS, TaxIncomeFixture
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

    def test_document_read_uses_admitted_evidence_without_startup_pack(self):
        scope = self.director_scope | {"source_version": 1}
        for row in self.tax_rows:
            self.assertEqual(sha256(read_submitted_tax_document(**scope,
                document_id=row.pk)).hexdigest(), row.sha256)
        module = "jireh.financial_aid.synthetic_tax_wage_documents."
        with patch(module + "durable_scope_mode", return_value=True), patch(
                module + "financial_school_allowed", return_value=True), patch(
                module + "_durable_case_pack", return_value=self.pack), patch(
                module + "_configured_pack", side_effect=Http404):
            for row in self.tax_rows:
                self.assertEqual(sha256(read_submitted_tax_document(**scope,
                    document_id=row.pk)).hexdigest(), row.sha256)
            with self.assertRaises(Http404):
                read_submitted_tax_document(**scope, document_id=uuid4())
            with patch.object(_backend(), "get", return_value=b"wrong"), self.assertRaisesRegex(
                    TaxWageReconciliationError, "^tax_wage_document_integrity_failed$"):
                read_submitted_tax_document(**scope, document_id=self.tax_rows[0].pk)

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

    def test_corrected_receipt_preserves_history_and_requires_fresh_confirmation(self):
        first = self.record_review()
        original_row = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
        self.amend()
        current = self.read_case(source_version=2)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_source_changed$"):
            self.read_receipt(first)
        with self.assertRaises(Http404):
            self.read_receipt(first, source_version=2)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_changed$"):
            record_submitted_tax_wage_review(**self.director_scope, source_version=2,
                action_id=uuid4(), expected_review_digest=original_row.confirmation_digest, confirmed=True)
        second = record_submitted_tax_wage_review(**self.director_scope, source_version=2,
            action_id=uuid4(), expected_review_digest=current.review_digest, confirmed=True)
        self.assertNotEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(self.read_receipt(second, source_version=2), second)
        original_row.refresh_from_db()
        self.assertEqual(original_row.source_version, 1)
        self.assertEqual(SyntheticTaxWageReview.objects.get(pk=second.receipt_id).source_version, 2)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 2)
        self.assertFalse(second.comparison.authorizes_assessment)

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
            scope = self.director_scope | {"source_version": 1}
            self.assertEqual(read_submitted_tax_review_panel(**scope), (self.read_case(), None))
            first = self.record_review()
            self.assertEqual(read_submitted_tax_review_panel(**scope), (self.read_case(), first))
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


class TaxReviewLoginMixin(RestrictedPostgresLoginMixin):
    @contextmanager
    def actual_customer(self, config, backend):
        # Use Django's default connection with an actual customer login.
        # Stub only hosted-profile readiness and storage in this disposable
        # test; authority, ORM reads, SQL operations and transactions are real.
        self.assertFalse(connection.in_atomic_block)
        connection.close()
        with ExitStack() as stack:
            stack.enter_context(patch.dict(connection.settings_dict, {
                "USER": self.customer_role, "PASSWORD": self.customer_password}))
            values = {"JIREH_RESTRICTED_CONFIG": config}
            if config.durable_scope:
                values.update(JIREH_FINANCIAL_FIXTURE_SCOPES=(), JIREH_SYNTHETIC_TAX_WAGE_PACK=None,
                              JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False)
            stack.enter_context(self.settings(**values))
            for target in (
                "jireh.runtime.restricted_admission.restricted_profile_requested",
                "jireh.runtime.customer_contributor_sessions.restricted_profile_requested",
                "jireh.financial_aid.synthetic_tax_wage_documents.restricted_profile_requested",
                "jireh.runtime.restricted_admission.restricted_profile_configured",
                "jireh.runtime.restricted_admission.restricted_profile_available",
                "jireh.runtime.restricted_transition_client.restricted_profile_configured",
            ):
                stack.enter_context(patch(target, return_value=True))
            stack.enter_context(patch("jireh.runtime.restricted_storage.restricted_document_backend",
                return_value=backend))
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                yield
            finally:
                connection.close()


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**(_SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}))
class RestrictedTaxReviewPostgresTests(TaxReviewLoginMixin, TaxWageDocumentFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_customer_django_login_executes_tax_review_service(self):
        """Exercise the real ORM connection and SQL journal, not the adapter double."""
        from django.db import DatabaseError
        from psycopg.errors import InsufficientPrivilege
        from jireh.schools.models import SchoolStaffAccess

        backend = _backend()
        config = RestrictedRuntimeConfig(surface="customer", runtime=None,
            origin="", rp_id="", other_origin="", migration_role=self.migration_role,
            journal_role=self.journal_role, fixture_scopes=settings.JIREH_FINANCIAL_FIXTURE_SCOPES,
            questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)

        def record(action_id, digest, **changes):
            return record_submitted_tax_wage_review(**(self.director_scope | {
                "source_version": 1, "action_id": action_id, "expected_review_digest": digest,
                "confirmed": True} | changes))

        def read(receipt_id, **changes):
            return read_current_tax_wage_review(**(self.director_scope | {
                "source_version": 1, "receipt_id": receipt_id} | changes))

        with self.actual_customer(config, backend):
            case = self.read_case()
            panel_scope = self.director_scope | {"source_version": 1}
            self.assertEqual(read_submitted_tax_review_panel(**panel_scope), (case, None))
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_changed$"):
                record(uuid4(), "0" * 64)
            with transaction.atomic():
                rolled_back = record(uuid4(), case.review_digest)
                self.assertEqual(read(rolled_back.receipt_id), rolled_back)
                transaction.set_rollback(True)
            with self.assertRaises(Http404):
                read(rolled_back.receipt_id)
            action = uuid4()
            first = record(action, case.review_digest)
            self.assertEqual(read_submitted_tax_review_panel(**panel_scope), (case, first))
            self.assertEqual(record(action, case.review_digest), first)
            self.assertEqual(read(first.receipt_id), first)
            self.assertFalse(first.comparison.authorizes_assessment)
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_review_conflict$"):
                record(uuid4(), case.review_digest)
            for user in (self.fixture["parent"], self.fixture["director_b"]):
                with self.assertRaises((PermissionDenied, Http404)):
                    read(first.receipt_id, user=user)
            with self.assertRaises(DatabaseError) as caught, transaction.atomic():
                SyntheticTaxWageReview.objects.count()
            self.assertIsInstance(caught.exception.__cause__, InsufficientPrivilege)
        saved = SyntheticTaxWageReview.objects.get(pk=first.receipt_id)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 1)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        SchoolStaffAccess.objects.filter(pk=saved.reviewer_grant_id).update(is_active=False)
        with self.actual_customer(config, backend), self.assertRaises(PermissionDenied):
            read(first.receipt_id)
        SchoolStaffAccess.objects.filter(pk=saved.reviewer_grant_id).update(is_active=True)
        with self.actual_customer(config, backend):
            with self.assertRaises(Http404):
                read(first.receipt_id)
            fresh = self.read_case()
            self.assertNotEqual(fresh.review_digest, case.review_digest)
            self.assertEqual(read_submitted_tax_review_panel(**panel_scope), (fresh, None))
            second = record(uuid4(), fresh.review_digest)
            self.assertEqual(read(second.receipt_id), second)
            self.assertNotEqual(first.receipt_id, second.receipt_id)
        self.assertEqual(SyntheticTaxWageReview.objects.count(), 2)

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


class DurableTaxReviewFixture(TaxReviewLoginMixin, TaxIncomeFixture):
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.config = RestrictedRuntimeConfig(surface="customer", runtime=None,
            origin="", rp_id="", other_origin="", migration_role=self.migration_role,
            journal_role=self.journal_role, fixture_scopes=(), durable_scope=True,
            questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.backend = _backend()

    def configure_tax_pack(self):
        super().configure_tax_pack()
        admission = SyntheticFinancialScopeAdmission.objects.create(
            school_id=self.pack.school_id, household_id=self.pack.household_id,
            academic_year_id=self.pack.academic_year_id, evidence_sha256="a" * 64,
        )
        self.tax_pack_receipt = build_durable_tax_pack_admission(
            admission=admission, application=self.draft, pack=self.pack,
        )
        self.tax_pack_receipt.save()

    def record_current(self, version, digest):
        return record_submitted_tax_wage_review(**self.director_scope, source_version=version,
            action_id=uuid4(), expected_review_digest=digest, confirmed=True)


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**TAX_INCOME_SETTINGS)
class DurableTaxReviewPostgresTests(DurableTaxReviewFixture, TransactionTestCase):
    def test_durable_login_binds_original_and_approved_corrected_frozen_sources(self):
        from psycopg.errors import CheckViolation

        with self.actual_customer(self.config, self.backend):
            original = self.read_case()
            for form in original.forms:
                self.assertEqual(sha256(read_submitted_tax_document(**self.director_scope,
                    source_version=1, document_id=form.source.document_id)).hexdigest(),
                    form.source.document_sha256)
            with self.assertRaises(Http404):
                read_submitted_tax_document(**self.director_scope, source_version=1, document_id=uuid4())
            first = self.record_current(1, original.review_digest)
            self.assertEqual(read_current_tax_wage_review(**self.director_scope,
                source_version=1, receipt_id=first.receipt_id), first)
            for field in ("school_id", "academic_year_id", "application_id"):
                with self.subTest(field=field), self.assertRaises((PermissionDenied, Http404)):
                    self.read_case(**{field: uuid4()})
        self.amend()
        with self.actual_customer(self.config, self.backend):
            with self.assertRaisesRegex(TaxWageReconciliationError, "tax_wage_source_changed"):
                self.read_case()
            current = self.read_case(source_version=2)
            for form in current.forms:
                self.assertEqual(sha256(read_submitted_tax_document(**self.director_scope,
                    source_version=2, document_id=form.source.document_id)).hexdigest(),
                    form.source.document_sha256)
            self.assertEqual(original.scope.submission_id, current.scope.submission_id)
            self.assertEqual(original.forms[0].source.document_id, current.forms[0].source.document_id)
            self.assertNotEqual(original.scope.submission_sha256, current.scope.submission_sha256)
            with self.assertRaisesRegex(TaxWageReconciliationError, "tax_wage_review_changed"):
                self.record_current(2, original.review_digest)
            second = self.record_current(2, current.review_digest)
            self.assertEqual(read_current_tax_wage_review(**self.director_scope,
                source_version=2, receipt_id=second.receipt_id), second)

        self.tax_pack_receipt.revoked_at = timezone.now()
        self.tax_pack_receipt.save()
        with self.actual_customer(self.config, self.backend):
            with self.assertRaises(Http404):
                self.read_case(source_version=2)
            with self.assertRaises(Http404):
                read_submitted_tax_document(**self.director_scope, source_version=2,
                    document_id=current.forms[0].source.document_id)
        with self.customer_connection() as customer, customer.cursor() as cursor, self.assertRaises(CheckViolation):
            cursor.execute("SELECT public.jireh_restricted_tax_review_read_v1(%s,%s,%s,%s)",
                [self.director_scope["user"].pk, self.original.pk, self.policy_record.pk, current.review_digest])
        self.assertEqual(set(SyntheticTaxWageReview.objects.values_list("source_version", flat=True)), {1, 2})
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**TAX_INCOME_SETTINGS)
class DurableNonfilingReviewPostgresTests(DurableTaxReviewFixture, TransactionTestCase):
    save_answers = TaxWageDocumentFixture.save_answers

    def confirm(self):
        member = FictionalTaxFilingException(UUID(self.policy.member_ids[0]), "NONFILING_NO_PROCESSED_RETURN")
        self.pack = FictionalTaxIncomePack(self.draft.school_id, self.draft.household_id,
            self.draft.academic_year_id, self.draft.pk, 2025, (), (member,))
        self.configure_tax_pack()
        store_fictional_tax_wage_document(**self.scope, variant="filing-exception-1")
        return SubmittedAidFixtureMixin.confirm(self)

    def test_one_exact_nonfiling_form_records_held_review(self):
        with self.actual_customer(self.config, self.backend):
            case = self.read_case()
            self.assertEqual(len(case.forms), 1)
            receipt = self.record_current(1, case.review_digest)
            self.assertEqual(receipt.comparison.status, "HELD")
            self.assertFalse(receipt.comparison.authorizes_assessment)
