"""Pure, fail-closed submission intent contract for disposable synthetic testing.

No Django model, persistence, financial answer collection, HTTP route, audit,
consent text, payment, or production transition is activated by this module.
Authorization, approved disclosures, completeness, and audit must be enforced
by a future transactional server adapter before this contract may be used.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from re import fullmatch
from uuid import UUID

from .fees import (
    FeeObligationError,
    HouseholdApplicationFeeObligation,
    quote_application_submission_fee,
)


class SubmissionContractError(ValueError):
    """Return a stable non-sensitive error code, never applicant information."""


class ApplicationState(StrEnum):
    DRAFT = "DRAFT"
    SUBMITTED = "SUBMITTED"


@dataclass(frozen=True, slots=True, repr=False)
class SubmissionIntent:
    """An untrusted proposal, not proof of an authorized persisted submission."""

    desired_state: ApplicationState
    consent_version: str
    is_retry: bool
    review_digest: str
    receipt_id: UUID


@dataclass(frozen=True, slots=True, repr=False)
class PendingPaymentIntent:
    """Readiness proposal bound to an authorized review, without persistence."""

    handoff_id: UUID
    review_revision: int
    consent_version: str
    fee_obligation: HouseholdApplicationFeeObligation

@dataclass(frozen=True, slots=True, repr=False)
class OfflinePaymentReconciliation:
    """Offline *test input*, never an authenticated or persisted payment receipt.

    Only trusted server code could later construct this from independently
    authenticated and durably reconciled provider evidence. Client JSON,
    browser redirects, a charge attempt, and this Python object are NOT proof.
    """

    application_id: UUID
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    obligation_key: str
    amount_cents: int
    currency: str
    receipt_id: UUID
    terminal_success: bool
    source_authenticated: bool
    durably_reconciled: bool
    originating_review_digest: str
    attempt_is_current: bool
    authorized_reconciliation_id: UUID | None = None
    reconciled_review_digest: str | None = None


# Draft clause digests from the November 28 release procedures. These are
# design constants, not privacy approval or permission to publish the clauses.
USE_CONSENT_VERSION = "jireh-financial-aid-consent-v1"
USE_CONSENT_SHA256 = "098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff"
ACCURACY_VERSION = "jireh-accuracy-attestation-v1"
ACCURACY_SHA256 = "429e0891b0a08dc33d54a8edf2c8aa47fe4fcc954f8d4ea948109d581c20a6e2"


class ConsentPurpose(StrEnum):
    COLLECTION = "COLLECTION"
    REVIEW_USE = "REVIEW_USE"
    REVIEW_ACCURACY = "REVIEW_ACCURACY"


@dataclass(frozen=True, slots=True, repr=False)
class OfflineReviewScope:
    application_id: UUID
    school_id: UUID
    household_id: UUID
    academic_year_id: UUID
    actor_user_id: int


@dataclass(frozen=True, slots=True, repr=False)
class OfflineConsentRecord:
    """Metadata for one affirmative clause decision; never a financial answer."""

    scope: OfflineReviewScope
    purpose: ConsentPurpose
    clause_version: str
    clause_sha256: str
    review_digest: str | None
    affirmed: bool
    recorded_at: datetime
    withdrawn_at: datetime | None = None


@dataclass(frozen=True, slots=True, repr=False)
class OfflineReviewEvidence:
    """Trusted-caller test inputs, not proof of persisted authorization."""

    scope: OfflineReviewScope
    current_digest: str
    collection: OfflineConsentRecord
    reaffirmation: OfflineConsentRecord
    attestation: OfflineConsentRecord
    observed_at: datetime
    intake_open: bool
    submission_requested: bool


@dataclass(frozen=True, slots=True, repr=False)
class OfflineSubmittedSnapshot:
    scope: OfflineReviewScope
    review_digest: str
    receipt_id: UUID


def _nonzero_uuid(value):
    return type(value) is UUID and value.int != 0


def _digest(value):
    return type(value) is str and fullmatch(r"[0-9a-f]{64}", value) is not None


def _utc_timestamp(value):
    return type(value) is datetime and value.utcoffset() == timedelta(0)


def _valid_scope(scope):
    return (
        type(scope) is OfflineReviewScope
        and all(_nonzero_uuid(value) for value in (
            scope.application_id, scope.school_id, scope.household_id, scope.academic_year_id,
        ))
        and type(scope.actor_user_id) is int and scope.actor_user_id > 0
    )


def _require_clause(record, *, scope, purpose, review_digest, observed_at):
    version, digest = (
        (ACCURACY_VERSION, ACCURACY_SHA256) if purpose is ConsentPurpose.REVIEW_ACCURACY
        else (USE_CONSENT_VERSION, USE_CONSENT_SHA256)
    )
    if (type(record) is not OfflineConsentRecord or not _valid_scope(record.scope)
            or record.scope != scope or record.purpose is not purpose
            or type(record.clause_version) is not str or record.clause_version != version
            or not _digest(record.clause_sha256) or record.clause_sha256 != digest
            or record.affirmed is not True or record.withdrawn_at is not None
            or not _utc_timestamp(record.recorded_at) or record.recorded_at > observed_at):
        raise SubmissionContractError("submission_consent_evidence_invalid")
    if record.review_digest != review_digest or (review_digest is not None and not _digest(record.review_digest)):
        raise SubmissionContractError("submission_review_changed")


def validate_collection_consent(*, scope, record, observed_at, disclosure_is_approved):
    """Offline pre-intake check; caller resolves scope, approval and revocation.

    Does not permit collection, store evidence, or authorize an HTTP request.
    """
    if disclosure_is_approved is not True:
        raise SubmissionContractError("submission_disclosure_not_approved")
    if not _valid_scope(scope) or not _utc_timestamp(observed_at):
        raise SubmissionContractError("submission_consent_evidence_invalid")
    _require_clause(record, scope=scope, purpose=ConsentPurpose.COLLECTION,
                    review_digest=None, observed_at=observed_at)


def _require_current_review(review, fee, consent_version):
    if type(review) is not OfflineReviewEvidence or not _valid_scope(review.scope):
        raise SubmissionContractError("submission_review_evidence_required")
    scope = review.scope
    if (scope.application_id, scope.school_id, scope.household_id, scope.academic_year_id) != (
        fee.application_id, fee.school_id, fee.household_id, fee.academic_year_id,
    ):
        raise SubmissionContractError("submission_review_scope_mismatch")
    if consent_version != USE_CONSENT_VERSION:
        raise SubmissionContractError("submission_consent_version_invalid")
    if not _digest(review.current_digest) or not _utc_timestamp(review.observed_at):
        raise SubmissionContractError("submission_review_evidence_required")
    if review.intake_open is not True:
        raise SubmissionContractError("submission_window_closed")
    if review.submission_requested is not True:
        raise SubmissionContractError("submission_action_required")
    validate_collection_consent(scope=scope, record=review.collection,
                                observed_at=review.observed_at, disclosure_is_approved=True)
    for record, purpose in ((review.reaffirmation, ConsentPurpose.REVIEW_USE),
                            (review.attestation, ConsentPurpose.REVIEW_ACCURACY)):
        _require_clause(record, scope=scope, purpose=purpose,
                        review_digest=review.current_digest, observed_at=review.observed_at)
        if record.recorded_at < review.collection.recorded_at:
            raise SubmissionContractError("submission_consent_evidence_invalid")


def _require_payment_review(payment, review_digest):
    if not _digest(payment.originating_review_digest) or type(payment.attempt_is_current) is not bool:
        raise SubmissionContractError("submission_payment_review_required")
    if payment.attempt_is_current and payment.originating_review_digest == review_digest:
        if payment.authorized_reconciliation_id is None and payment.reconciled_review_digest is None:
            return
    if (not _nonzero_uuid(payment.authorized_reconciliation_id)
            or not _digest(payment.reconciled_review_digest)
            or payment.reconciled_review_digest != review_digest):
        raise SubmissionContractError("submission_payment_exception_review_required")


def _require_submission_retry(state, prior, review, payment):
    if state is ApplicationState.DRAFT:
        if prior is not None:
            raise SubmissionContractError("submission_prior_snapshot_conflict")
        return
    if (type(prior) is not OfflineSubmittedSnapshot or not _valid_scope(prior.scope)
            or prior.scope != review.scope or not _digest(prior.review_digest)
            or prior.review_digest != review.current_digest or not _nonzero_uuid(prior.receipt_id)
            or prior.receipt_id != payment.receipt_id):
        raise SubmissionContractError("submission_prior_snapshot_conflict")


def _validated_fee_obligation(fee_obligation: object) -> HouseholdApplicationFeeObligation:
    if type(fee_obligation) is not HouseholdApplicationFeeObligation:
        raise SubmissionContractError("submission_fee_obligation_invalid")
    try:
        expected = quote_application_submission_fee(
            application_id=fee_obligation.application_id,
            school_id=fee_obligation.school_id,
            household_id=fee_obligation.household_id,
            academic_year_id=fee_obligation.academic_year_id,
        )
    except FeeObligationError:
        raise SubmissionContractError("submission_fee_obligation_invalid") from None
    if fee_obligation != expected:
        raise SubmissionContractError("submission_fee_obligation_invalid")
    return expected


def _require_offline_reconciled_fee(*, fee_obligation: object, payment: object):
    """Check offline reconciliation structure; it does not authenticate a payment."""
    expected = _validated_fee_obligation(fee_obligation)
    if type(payment) is not OfflinePaymentReconciliation:
        raise SubmissionContractError("submission_payment_unreconciled")
    if (
        type(payment.application_id) is not UUID
        or payment.application_id != expected.application_id
        or type(payment.school_id) is not UUID
        or payment.school_id != expected.school_id
        or type(payment.household_id) is not UUID
        or payment.household_id != expected.household_id
        or type(payment.academic_year_id) is not UUID
        or payment.academic_year_id != expected.academic_year_id
        or type(payment.obligation_key) is not str
        or payment.obligation_key != expected.obligation_key
    ):
        raise SubmissionContractError("submission_payment_scope_mismatch")
    if type(payment.amount_cents) is not int or payment.amount_cents != expected.amount_cents:
        raise SubmissionContractError("submission_payment_amount_mismatch")
    if type(payment.currency) is not str or payment.currency != expected.currency:
        raise SubmissionContractError("submission_payment_currency_mismatch")
    if (
        type(payment.receipt_id) is not UUID
        or payment.receipt_id.int == 0
        or payment.terminal_success is not True
        or payment.source_authenticated is not True
        or payment.durably_reconciled is not True
    ):
        raise SubmissionContractError("submission_payment_unreconciled")

def _validate_review_gates(
    *, current_state, accuracy_attested, consent_version, disclosure_is_approved,
    questionnaire_is_complete, authorized_household_scope,
) -> ApplicationState:
    try:
        state = ApplicationState(current_state) if type(current_state) is str else None
    except ValueError:
        state = None
    if state is None:
        raise SubmissionContractError("submission_state_invalid")
    if disclosure_is_approved is not True:
        raise SubmissionContractError("submission_disclosure_not_approved")
    if (
        type(consent_version) is not str
        or not consent_version
        or consent_version != consent_version.strip()
        or len(consent_version) > 64
    ):
        raise SubmissionContractError("submission_consent_version_invalid")
    if accuracy_attested is not True:
        raise SubmissionContractError("submission_attestation_required")
    if authorized_household_scope is not True:
        raise SubmissionContractError("submission_access_denied")
    if questionnaire_is_complete is not True:
        raise SubmissionContractError("submission_incomplete")
    return state


def validate_pending_payment_intent(
    *, current_state: object, accuracy_attested: object, consent_version: object,
    disclosure_is_approved: object, questionnaire_is_complete: object,
    authorized_household_scope: object, fee_obligation: object,
    handoff_id: object, review_revision: object, handoff_is_current: object,
) -> PendingPaymentIntent:
    """Validate offline readiness to seek payment for an authorized draft.

    The trusted caller must resolve scope and freshness against the same
    saved handoff and review. A proposal carries no payment or state change.
    """
    state = _validate_review_gates(
        current_state=current_state, accuracy_attested=accuracy_attested,
        consent_version=consent_version, disclosure_is_approved=disclosure_is_approved,
        questionnaire_is_complete=questionnaire_is_complete,
        authorized_household_scope=authorized_household_scope,
    )
    if state is not ApplicationState.DRAFT:
        raise SubmissionContractError("submission_state_invalid")
    if (handoff_is_current is not True or type(handoff_id) is not UUID or handoff_id.int == 0
            or type(review_revision) is not int or review_revision < 1):
        raise SubmissionContractError("submission_handoff_required")
    return PendingPaymentIntent(
        handoff_id=handoff_id, review_revision=review_revision, consent_version=consent_version,
        fee_obligation=_validated_fee_obligation(fee_obligation),
    )


def validate_submission_intent(
    *, current_state: object, accuracy_attested: object, consent_version: object,
    disclosure_is_approved: object, questionnaire_is_complete: object,
    authorized_household_scope: object, fee_obligation: object, payment_reconciliation: object,
    review_evidence: object, prior_submission: object = None,
) -> SubmissionIntent:
    """Validate a synthetic proposal. A trusted adapter must derive every gate.

    These inputs must come from authorized, durable facts independent of
    request JSON. Offline reconciliation is structural evidence only.
    """
    state = _validate_review_gates(
        current_state=current_state, accuracy_attested=accuracy_attested,
        consent_version=consent_version, disclosure_is_approved=disclosure_is_approved,
        questionnaire_is_complete=questionnaire_is_complete,
        authorized_household_scope=authorized_household_scope,
    )
    _require_offline_reconciled_fee(
        fee_obligation=fee_obligation, payment=payment_reconciliation
    )
    _require_current_review(review_evidence, fee_obligation, consent_version)
    _require_payment_review(payment_reconciliation, review_evidence.current_digest)
    _require_submission_retry(state, prior_submission, review_evidence, payment_reconciliation)
    return SubmissionIntent(
        desired_state=ApplicationState.SUBMITTED,
        consent_version=consent_version,
        is_retry=state is ApplicationState.SUBMITTED,
        review_digest=review_evidence.current_digest,
        receipt_id=payment_reconciliation.receipt_id,
    )


def read_historical_submission(
    *, current_state: object, scope: object, authorized_household_scope: object,
    prior_submission: object,
) -> OfflineSubmittedSnapshot:
    """Read existing offline snapshot evidence without proposing a transition.

    A trusted server adapter must independently resolve current authorization
    and the original persisted snapshot. The intake window, current consent,
    and payment initiation gates belong to new submission actions, not this
    read-only operation. This contract does not grant access or persist data.
    """
    if authorized_household_scope is not True:
        raise SubmissionContractError("submission_access_denied")
    if type(current_state) is not str or current_state != ApplicationState.SUBMITTED:
        raise SubmissionContractError("submission_state_invalid")
    if (not _valid_scope(scope) or type(prior_submission) is not OfflineSubmittedSnapshot
            or not _valid_scope(prior_submission.scope) or prior_submission.scope != scope
            or not _digest(prior_submission.review_digest)
            or not _nonzero_uuid(prior_submission.receipt_id)):
        raise SubmissionContractError("submission_prior_snapshot_conflict")
    return prior_submission
