"""Persist and reconcile fictional settlement against the real saved financial journey."""
import json
import secrets
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, override_settings

from jireh.schools.demo_seed import seed_synthetic_browser_demo
from jireh.schools.grant_admin import revoke_household_access
from .document_lifecycle import create_synthetic_document
from .models import AidApplication, SyntheticPaymentEvent, SyntheticPendingPayment, SyntheticAidSubmission
from .services import get_or_create_annual_draft, select_student_for_draft
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION, SubmissionContractError
from .synthetic_application_review import confirm_fictional_application_review, read_fictional_application_review
from .synthetic_consent import record_collection_consent, record_review_consent, withdraw_consent
from .synthetic_document_views import _ALLOWED_FIXTURES, _POLICY, _backend
from .synthetic_pending_payment import prepare_pending_payment, withdraw_pending_payment
from .synthetic_prepayment_handoff import record_prepayment_handoff
from .synthetic_questionnaire_storage import FictionalQuestionnairePolicy, save_fictional_questionnaire
from .synthetic_settlement import read_current_fictional_reconciliation, record_fictional_payment_event


@override_settings(
    ROOT_URLCONF="jireh.runtime.customer_financial_portal_urls",
    JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE=True, JIREH_CUSTOMER_PORTAL_ACCEPTANCE=True,
    JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE=False, JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=False,
    JIREH_SYNTHETIC_SUBMISSION_ONLY=False, JIREH_SYNTHETIC_DOCUMENTS_ONLY=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True, JIREH_SYNTHETIC_APPLICATION_REVIEW=True,
    JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=True,
)
class SyntheticSettlementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.fixture = seed_synthetic_browser_demo()
        cls.scope = dict(user=cls.fixture["parent"], school_id=cls.fixture["school_a"].pk,
                         household_id=cls.fixture["household_a"].pk, academic_year_id=cls.fixture["year_a"].pk)
        cls.draft = get_or_create_annual_draft(**cls.scope)
        select_student_for_draft(**cls.scope, student_id=cls.fixture["student_a1"].pk)

    def setUp(self):
        identifiers = tuple(self.scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(identifiers,),
                                        JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=secrets.token_bytes(32)))
        self.collection = record_collection_consent(**self.scope, action_id=uuid4(), use_affirmed=True,
                                                    use_version=USE_CONSENT_VERSION)
        member = str(uuid4())
        self.answers = {
            "income": [{"category": "EMPLOYMENT", "amount": 4567890, "period_start": "2026-01-01",
                        "period_end": "2026-12-31", "contributor_id": member}],
            "assets": [{"category": "CASH", "balance": 0, "as_of_date": "2026-06-30", "owner_member_id": member}],
            "liabilities": [{"category": "MORTGAGE", "balance": 123456, "as_of_date": "2026-06-30",
                             "responsible_member_id": member}],
            "expenses": [{"category": "HOUSING", "amount": 98765, "period_start": "2026-01-01",
                          "period_end": "2026-01-31"}],
        }
        self.catalog = json.loads((Path(__file__).resolve().parents[3] / "docs" /
                                   "questionnaire_v1_field_catalog.json").read_text(encoding="utf-8"))
        self.policy = FictionalQuestionnairePolicy(
            reporting_year=2026, min_cents=0, max_cents=100000000,
            categories=(("EMPLOYMENT",), ("CASH",), ("MORTGAGE",), ("HOUSING",)), member_ids=(member,),
        )
        self.save_answers(0)
        create_synthetic_document(**self.scope, request_key=str(uuid4()), category="FICTIONAL_TAX",
                                  data=_ALLOWED_FIXTURES[0], policy=_POLICY, backend=_backend())
        self.confirm()
        self.attempt = self.prepare()

    def save_answers(self, revision):
        return save_fictional_questionnaire(**self.scope, answers=self.answers, expected_revision=revision,
            catalog=self.catalog, policy=self.policy, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)

    def confirm(self):
        review_scope = dict(self.scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.digest = read_fictional_application_review(**review_scope)["digest"]
        confirm_fictional_application_review(**review_scope, expected_digest=self.digest, reviewed=True)
        self.consent = record_review_consent(**self.scope, action_id=uuid4(), collection_id=self.collection.pk,
            expected_digest=self.digest, use_affirmed=True, use_version=USE_CONSENT_VERSION,
            accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION)
        self.handoff = record_prepayment_handoff(**self.scope, expected_digest=self.digest,
                                                notice_version="fictional-handoff-v1")

    def prepare(self):
        return prepare_pending_payment(**self.scope, handoff_id=self.handoff.pk,
                                       disclosure_version="fictional-review-v1")

    def event(self, **changes):
        values = dict(attempt_id=self.attempt.pk, event_key=uuid4(), kind="SETTLED", amount_cents=5500, currency="USD")
        return record_fictional_payment_event(**(values | changes))

    def reconciliation(self, **changes):
        return read_current_fictional_reconciliation(**(self.scope | changes), expected_digest=self.digest)

    def assert_unreconciled(self, code):
        with self.assertRaisesRegex(SubmissionContractError, "^" + code + "$"):
            self.reconciliation()
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_persisted_event_replay_and_current_reconciliation(self):
        self.assert_unreconciled("submission_payment_unreconciled")
        key = uuid4()
        first = self.event(event_key=key)
        self.assertEqual(self.event(event_key=key).pk, first.pk)
        with self.assertRaisesRegex(SubmissionContractError, "fixture_payment_event_conflict"):
            self.event(event_key=key, amount_cents=1)
        reconciled = self.reconciliation()
        self.assertEqual((reconciled.receipt_id, reconciled.amount_cents, reconciled.currency), (first.pk, 5500, "USD"))
        self.assertEqual(reconciled.originating_review_digest, self.digest)
        with self.assertRaisesRegex(SubmissionContractError, "submission_payment_exception_review_required"):
            self.prepare()
        with self.assertRaisesRegex(SubmissionContractError, "submission_payment_exception_review_required"):
            withdraw_pending_payment(**self.scope, attempt_id=self.attempt.pk)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        with self.assertRaises(ValidationError):
            first.save()
        with self.assertRaises(ValidationError):
            first.delete()

    def test_reversal_and_duplicate_settlements_fail_closed(self):
        first = self.event()
        key = uuid4()
        reverse = self.event(kind="REVERSED", original_event_id=first.pk, event_key=key)
        self.assertEqual(self.event(kind="REVERSED", original_event_id=first.pk, event_key=key).pk, reverse.pk)
        for changes in ({"amount_cents": 1}, {"original_event_id": uuid4()}, {}):
            with self.assertRaisesRegex(SubmissionContractError, "fixture_payment_event_invalid"):
                self.event(**({"kind": "REVERSED", "original_event_id": first.pk} | changes))
        self.assert_unreconciled("submission_payment_unreconciled")
        self.event()
        self.assert_unreconciled("submission_payment_exception_review_required")
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 3)

    def test_wrong_amount_is_retained_but_never_reconciled(self):
        self.event(amount_cents=1)
        self.assert_unreconciled("submission_payment_amount_mismatch")
        self.assertEqual(SyntheticPaymentEvent.objects.get().amount_cents, 1)

    def test_wrong_currency_is_retained_but_never_reconciled(self):
        self.event(currency="CAD")
        self.assert_unreconciled("submission_payment_currency_mismatch")
        self.assertEqual(SyntheticPaymentEvent.objects.get().currency, "CAD")

    def test_late_event_cannot_pay_new_review_or_open_another_attempt(self):
        self.save_answers(1)
        self.confirm()
        withdraw_pending_payment(**self.scope, attempt_id=self.attempt.pk)
        first = self.event()
        self.assert_unreconciled("submission_payment_exception_review_required")
        with self.assertRaisesRegex(SubmissionContractError, "submission_payment_exception_review_required"):
            self.prepare()
        self.assertEqual(SyntheticPaymentEvent.objects.get().pk, first.pk)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPendingPayment.objects.bulk_create([SyntheticPendingPayment(
                    application=self.draft, handoff=self.handoff, consent_receipt=self.consent,
                    disclosure_version="fictional-review-v1", fee_amount_cents=5500,
                    fee_currency="USD", fee_obligation_key=self.attempt.fee_obligation_key,
                )])

    def test_revoked_scope_disabled_profile_and_invalid_events(self):
        with self.settings(JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=False), self.assertRaises(Http404):
            self.event()
        foreign_scope = (self.fixture["school_b"].pk, self.fixture["household_b"].pk, self.fixture["year_b"].pk)
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(foreign_scope,)), self.assertRaises(Http404):
            self.event()
        for changes in ({"event_key": UUID(int=0)}, {"amount_cents": True}, {"currency": "usd"}, {"kind": "PENDING"}):
            with self.assertRaisesRegex(SubmissionContractError, "fixture_payment_event_invalid"):
                self.event(**changes)
        self.assertFalse(SyntheticPaymentEvent.objects.exists())
        first = self.event()
        with self.assertRaises(Http404):
            self.reconciliation(school_id=self.fixture["school_b"].pk)
        withdraw_consent(**self.scope, receipt_id=self.collection.pk)
        self.assert_unreconciled("consent_review_required")
        revoke_household_access(actor=self.fixture["director_a"], school_id=self.scope["school_id"],
                                household_id=self.scope["household_id"], subject_user_id=self.scope["user"].pk)
        with self.assertRaises((Http404, PermissionDenied)):
            self.reconciliation()
        self.assertEqual(self.event(event_key=first.event_key).pk, first.pk)

    def test_postgres_direct_event_mutation_and_cross_event_reversal_denied(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL immutable payment event triggers required.")
        first = self.event()
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticPaymentEvent.objects.filter(pk=first.pk).update(amount_cents=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticPaymentEvent.objects.filter(pk=first.pk).delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            SyntheticPaymentEvent.objects.bulk_create([SyntheticPaymentEvent(
                attempt=self.attempt, event_key=uuid4(), kind="REVERSED", original=first,
                amount_cents=1, currency="USD",
            )])
