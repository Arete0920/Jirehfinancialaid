"""Durable provider-independent settlement evidence for fictional acceptance.

No provider calls, client-supplied settlement assertions, legal submission or
live payment authorization. Late and incorrect events are retained, not fixed
by rewriting history or automatically opening another fee attempt.
"""
from hmac import compare_digest
from re import fullmatch
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404

from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.runtime.fixture_worker_policy import payment_event_scope_allowed
from jireh.schools.models import School
from jireh.schools.workspace_contributor_exception import contributor_review_pending

from .fees import quote_application_submission_fee
from .models import AidApplication, SyntheticPaymentEvent, SyntheticPendingPayment
from .submission_contract import OfflinePaymentReconciliation, SubmissionContractError
from .synthetic_application_review import read_fictional_application_review
from .synthetic_consent import _locked_scope, current_review_receipt
from .synthetic_intake import attempt_window_current


def _uuid(value):
    return type(value) is UUID and value.int != 0


def _require_fixture(school_id, household_id, academic_year_id):
    if (getattr(settings, "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE", False) is not True
            or not financial_scope_allowed(school_id, household_id, academic_year_id)):
        raise Http404()


@transaction.atomic
def record_fictional_payment_event(*, attempt_id, event_key, kind, amount_cents, currency,
                                   original_event_id=None):
    """Trusted server fixture entry point, never an HTTP endpoint or provider adapter."""
    if (not _uuid(attempt_id) or not _uuid(event_key)
            or type(kind) is not str or kind not in (SyntheticPaymentEvent.SETTLED, SyntheticPaymentEvent.REVERSED)
            or type(amount_cents) is not int or not 0 < amount_cents <= 2147483647
            or type(currency) is not str or not fullmatch(r"[A-Z]{3}", currency)
            or (kind == SyntheticPaymentEvent.SETTLED and original_event_id is not None)
            or (kind == SyntheticPaymentEvent.REVERSED and not _uuid(original_event_id))):
        raise SubmissionContractError("fixture_payment_event_invalid")
    attempt = SyntheticPendingPayment.objects.select_related("application").filter(pk=attempt_id).first()
    if attempt is None or attempt.consent_receipt_id is None:
        raise Http404()
    app = attempt.application
    if not payment_event_scope_allowed(app.school_id, app.household_id, app.academic_year_id):
        raise Http404()
    # Record late evidence even after grant revocation or attempt invalidation.
    # The school/draft locks also serialize with new attempt creation.
    School.objects.select_for_update().get(pk=app.school_id)
    AidApplication.objects.select_for_update().get(pk=app.pk)
    expected = dict(attempt_id=attempt_id, kind=kind, amount_cents=amount_cents,
                    currency=currency, original_id=original_event_id)
    row = SyntheticPaymentEvent.objects.filter(event_key=event_key).first()
    if row is None:
        try:
            with transaction.atomic():
                row = SyntheticPaymentEvent.objects.create(event_key=event_key, **expected)
        except (ValidationError, IntegrityError):
            row = SyntheticPaymentEvent.objects.filter(event_key=event_key).first()
            if row is None:
                raise SubmissionContractError("fixture_payment_event_invalid") from None
    if any(getattr(row, field) != value for field, value in expected.items()):
        raise SubmissionContractError("fixture_payment_event_conflict")
    return row


def has_settlement_history(app):
    """A recorded charge requires reconciliation before any further initiation."""
    return SyntheticPaymentEvent.objects.filter(
        attempt__application=app, kind=SyntheticPaymentEvent.SETTLED,
    ).exists()


def _matching_event(app, review, consent):
    settlements = list(SyntheticPaymentEvent.objects.filter(
        attempt__application=app, kind=SyntheticPaymentEvent.SETTLED,
    ).select_related("attempt__handoff__confirmation").order_by("pk")[:2])
    if not settlements:
        raise SubmissionContractError("submission_payment_unreconciled")
    if len(settlements) != 1:
        raise SubmissionContractError("submission_payment_exception_review_required")
    event = settlements[0]
    attempt = event.attempt
    if (attempt.invalidated_at is not None or consent is None or not attempt_window_current(attempt, app)
            or attempt.handoff.confirmation_id != review.pk or attempt.consent_receipt_id != consent.pk):
        raise SubmissionContractError("submission_payment_exception_review_required")
    if SyntheticPaymentEvent.objects.filter(original=event, kind=SyntheticPaymentEvent.REVERSED).exists():
        raise SubmissionContractError("submission_payment_unreconciled")
    return event


@transaction.atomic
def read_current_fictional_reconciliation(*, expected_digest, **scope):
    """Resolve actual persisted fixture evidence under the current grant and review.

    The result is offline contract evidence, NOT an authenticated live payment.
    A future submission transaction must hold the same locks through commit.
    """
    _require_fixture(scope["school_id"], scope["household_id"], scope["academic_year_id"])
    app, grant = _locked_scope(**scope)
    state = read_fictional_application_review(**scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
    review = state["confirmation"]
    if (type(expected_digest) is not str or review is None or state["reasons"]
            or not compare_digest(expected_digest, state["digest"]) or contributor_review_pending(app.pk)):
        raise SubmissionContractError("submission_review_changed")
    consent = current_review_receipt(app, review)
    if consent is None or consent.grant_id != grant.pk:
        raise SubmissionContractError("consent_review_required")
    return _reconciled_event(app, review, consent)


def _reconciled_event(app, review, consent):
    """Resolve original durable event under the caller's school/application locks."""
    event = _matching_event(app, review, consent)
    fee = quote_application_submission_fee(
        application_id=app.pk, school_id=app.school_id, household_id=app.household_id,
        academic_year_id=app.academic_year_id,
    )
    attempt = event.attempt
    if attempt.fee_obligation_key != fee.obligation_key:
        raise SubmissionContractError("submission_payment_scope_mismatch")
    if event.amount_cents != fee.amount_cents or attempt.fee_amount_cents != fee.amount_cents:
        raise SubmissionContractError("submission_payment_amount_mismatch")
    if event.currency != fee.currency or attempt.fee_currency != fee.currency:
        raise SubmissionContractError("submission_payment_currency_mismatch")
    return OfflinePaymentReconciliation(
        application_id=app.pk, school_id=app.school_id, household_id=app.household_id,
        academic_year_id=app.academic_year_id, obligation_key=fee.obligation_key,
        amount_cents=event.amount_cents, currency=event.currency, receipt_id=event.pk,
        terminal_success=True, source_authenticated=True, durably_reconciled=True,
        originating_review_digest=review.state_digest, attempt_is_current=True,
    )
