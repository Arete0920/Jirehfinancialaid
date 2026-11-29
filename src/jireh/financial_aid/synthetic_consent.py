"""Internal, disposable consent evidence. No legal disclosure or public route."""
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.schools.models import GrantTransitionEvent, HouseholdAccess
from jireh.schools.workspace_contributor_exception import contributor_review_pending
from .models import SyntheticConsentReceipt, SyntheticPendingPayment
from .submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION,
    ConsentPurpose, OfflineConsentRecord, OfflineReviewScope, SubmissionContractError,
)
from .synthetic_application_review import read_fictional_application_review
from .synthetic_questionnaire_storage import _locked_draft


def _locked_scope(user, school_id, household_id, academic_year_id):
    if not financial_scope_allowed(school_id, household_id, academic_year_id):
        raise Http404()
    if not getattr(user, "is_authenticated", False) or not nonprivileged_family_account(user):
        raise PermissionDenied()
    draft = _locked_draft(user, school_id, household_id, academic_year_id)
    grant = HouseholdAccess.objects.get(household_id=draft.household_id, user=user, is_active=True)
    return draft, grant


def _require_action(action_id):
    if type(action_id) is not UUID or action_id.int == 0:
        raise SubmissionContractError("consent_action_invalid")


def _require_use(affirmed, version):
    if affirmed is not True or type(version) is not str or version != USE_CONSENT_VERSION:
        raise SubmissionContractError("consent_affirmation_required")


def _current_collection(draft, grant):
    return SyntheticConsentReceipt.objects.filter(
        application=draft, grant=grant, grant_epoch=grant.updated_at,
        review__isnull=True, withdrawn_at__isnull=True,
    ).annotate(grant_changed=models.Exists(GrantTransitionEvent.objects.filter(
        grant_kind=GrantTransitionEvent.KIND_HOUSEHOLD, grant_id=models.OuterRef("grant_id"),
        created_at__gt=models.OuterRef("created_at"),
    ))).filter(grant_changed=False).first()


def current_review_receipt(draft, review):
    """Resolve current consent metadata under the existing school/draft lock.

    The caller must independently revalidate the saved review and actor.
    """
    if review is None:
        return None
    return SyntheticConsentReceipt.objects.filter(
        application=draft, review=review, grant__user_id=review.actor_user_id,
        grant__household_id=draft.household_id, grant__is_active=True, grant__user__is_active=True,
        grant_epoch=models.F("grant__updated_at"), withdrawn_at__isnull=True,
        collection__application=draft, collection__grant_id=models.F("grant_id"),
        collection__grant_epoch=models.F("grant_epoch"), collection__review__isnull=True,
        collection__withdrawn_at__isnull=True,
    ).annotate(grant_changed=models.Exists(GrantTransitionEvent.objects.filter(
        grant_kind=GrantTransitionEvent.KIND_HOUSEHOLD, grant_id=models.OuterRef("grant_id"),
        created_at__gt=models.OuterRef("collection__created_at"),
    ))).filter(grant_changed=False).first()


def require_collection_for_intake(draft, user):
    """Require current affirmative evidence under the caller's existing lock.

    Other disposable profiles retain their independently tested contracts.
    No production financial-intake profile is authorized by this check.
    """
    if not financial_scope_allowed(draft.school_id, draft.household_id, draft.academic_year_id):
        return
    grant = HouseholdAccess.objects.filter(household_id=draft.household_id, user=user, is_active=True).first()
    if grant is None or not nonprivileged_family_account(user) or _current_collection(draft, grant) is None:
        raise SubmissionContractError("consent_collection_required")


def _prior(draft, grant, action_id):
    return SyntheticConsentReceipt.objects.filter(application=draft, grant=grant, action_id=action_id).first()


def _current(row, grant):
    since = row.collection.created_at if row.collection_id else row.created_at
    return (row.withdrawn_at is None and row.grant_epoch == grant.updated_at
            and not GrantTransitionEvent.objects.filter(
                grant_kind=GrantTransitionEvent.KIND_HOUSEHOLD, grant_id=grant.pk,
                created_at__gt=since,
            ).exists())


@transaction.atomic
def record_collection_consent(*, action_id, use_affirmed, use_version, **scope):
    draft, grant = _locked_scope(**scope)
    _require_action(action_id)
    _require_use(use_affirmed, use_version)
    prior = _prior(draft, grant, action_id)
    if prior is not None:
        if prior.review_id is not None or not _current(prior, grant):
            raise SubmissionContractError("consent_action_conflict")
        return prior
    if _current_collection(draft, grant) is not None:
        raise SubmissionContractError("consent_action_conflict")
    return SyntheticConsentReceipt.objects.create(
        application=draft, grant=grant, grant_epoch=grant.updated_at, action_id=action_id,
        use_version=USE_CONSENT_VERSION, use_digest=USE_CONSENT_SHA256,
    )


def _confirmed_review(scope, expected_digest):
    state = read_fictional_application_review(**scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
    if (type(expected_digest) is not str or state["digest"] != expected_digest
            or state["confirmation"] is None or state["reasons"]
            or contributor_review_pending(state["draft"].pk)):
        raise SubmissionContractError("submission_review_changed")
    return state["confirmation"]


@transaction.atomic
def record_review_consent(*, action_id, collection_id, expected_digest, use_affirmed, use_version,
                          accuracy_affirmed, accuracy_version, **scope):
    draft, grant = _locked_scope(**scope)
    _require_action(action_id)
    _require_use(use_affirmed, use_version)
    if (accuracy_affirmed is not True or type(accuracy_version) is not str
            or accuracy_version != ACCURACY_VERSION):
        raise SubmissionContractError("submission_attestation_required")
    collection = _current_collection(draft, grant)
    if collection is None or type(collection_id) is not UUID or collection.pk != collection_id:
        raise SubmissionContractError("consent_collection_required")
    review = _confirmed_review(scope, expected_digest)
    prior = _prior(draft, grant, action_id)
    if prior is not None:
        if (prior.review_id != review.pk or prior.collection_id != collection.pk
                or not _current(prior, grant)):
            raise SubmissionContractError("consent_action_conflict")
        return prior
    if SyntheticConsentReceipt.objects.filter(collection=collection, review=review, withdrawn_at__isnull=True).exists():
        raise SubmissionContractError("consent_action_conflict")
    return SyntheticConsentReceipt.objects.create(
        application=draft, grant=grant, grant_epoch=grant.updated_at, action_id=action_id,
        collection=collection, review=review, use_version=USE_CONSENT_VERSION, use_digest=USE_CONSENT_SHA256,
        accuracy_version=ACCURACY_VERSION, accuracy_digest=ACCURACY_SHA256,
    )


@transaction.atomic
def withdraw_consent(*, receipt_id, **scope):
    """Withdraw exactly one receipt; old retries cannot recreate consent."""
    draft, grant = _locked_scope(**scope)
    if type(receipt_id) is not UUID:
        raise Http404()
    receipt = SyntheticConsentReceipt.objects.filter(application=draft, grant=grant, pk=receipt_id).first()
    if receipt is None:
        raise Http404()
    if receipt.withdrawn_at is None:
        when = timezone.now()
        SyntheticConsentReceipt.objects.filter(pk=receipt.pk, withdrawn_at__isnull=True).update(
            withdrawn_at=when, updated_at=when,
        )
        receipt.withdrawn_at = when
        # Invalidate only attempts bound to the withdrawn receipt or collection.
        SyntheticPendingPayment.objects.filter(
            models.Q(consent_receipt=receipt) | models.Q(consent_receipt__collection=receipt),
            application=draft, invalidated_at__isnull=True,
        ).update(invalidated_at=when, updated_at=when)
    return receipt


@transaction.atomic
def read_current_consent(*, expected_digest, **scope):
    """Return three immutable offline clause records; not submission authorization."""
    draft, grant = _locked_scope(**scope)
    collection = _current_collection(draft, grant)
    if collection is None:
        raise SubmissionContractError("consent_collection_required")
    review = _confirmed_review(scope, expected_digest)
    receipt = current_review_receipt(draft, review)
    if receipt is None:
        raise SubmissionContractError("consent_review_required")
    identity = OfflineReviewScope(draft.pk, draft.school_id, draft.household_id, draft.academic_year_id, grant.user_id)
    return (
        OfflineConsentRecord(identity, ConsentPurpose.COLLECTION, collection.use_version, collection.use_digest,
                             None, True, collection.created_at),
        OfflineConsentRecord(identity, ConsentPurpose.REVIEW_USE, receipt.use_version, receipt.use_digest,
                             review.state_digest, True, receipt.created_at),
        OfflineConsentRecord(identity, ConsentPurpose.REVIEW_ACCURACY, receipt.accuracy_version, receipt.accuracy_digest,
                             review.state_digest, True, receipt.created_at),
    )
