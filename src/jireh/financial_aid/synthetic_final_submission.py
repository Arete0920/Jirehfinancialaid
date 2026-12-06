"""Atomic immutable submission in isolated fictional acceptance, never live payments."""
import json
import os
from datetime import UTC
from hmac import compare_digest
from re import fullmatch
from types import SimpleNamespace
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.schools.access import require_household_access
from jireh.schools.grant_admin import _lock_authorized_school
from jireh.schools.models import HouseholdAccess, School, SchoolStaffAccess

from .fees import quote_application_submission_fee
from .geographic_context import (
    BASE_EVIDENCE_FIELDS, GEOGRAPHIC_CONTEXT, validate_frozen_geographic_context,
)
from .models import (
    AidApplication, AidApplicationStudent, FictionalSchoolPlanRevision, SyntheticAidSubmission,
    SyntheticFinalSubmission, SyntheticFinalSubmissionAudit, SyntheticPaymentEvent,
)
from .submission_contract import (
    ConsentPurpose, OfflineConsentRecord, OfflineReviewEvidence, OfflineReviewScope,
    OfflineSubmittedSnapshot, SubmissionContractError, USE_CONSENT_VERSION,
    read_historical_submission, validate_submission_intent,
)
from .synthetic_application_review import read_fictional_application_review
from .synthetic_consent import current_review_receipt, read_current_consent
from .synthetic_intake import current_intake_window, require_intake_window
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import _decode_snapshot, _guard, detailed_submission_basis
from .synthetic_settlement import _reconciled_event, has_settlement_history, read_current_fictional_reconciliation


def _restricted_client():
    from jireh.runtime.restricted_admission import restricted_profile_configured, restricted_profile_requested

    if not restricted_profile_requested():
        return None
    from jireh.runtime import restricted_transition_client

    if not restricted_profile_configured("customer"):
        raise restricted_transition_client.RestrictedTransitionUnavailable("Restricted transition unavailable")
    return restricted_transition_client


def _reload_restricted(row, identity, *, withdrawal=False):
    from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

    saved = type(row).objects.filter(pk=identity).first() if identity == row.pk else None
    excluded = {"created_at", "updated_at"} | ({"withdrawn_at"} if withdrawal else set())
    if (saved is None or any(getattr(saved, field.attname) != getattr(row, field.attname)
            for field in row._meta.concrete_fields if field.name not in excluded)
            or saved.created_at is None or saved.updated_at is None or saved.updated_at < saved.created_at
            or (withdrawal and (saved.created_at != row.created_at or saved.withdrawn_at is None
                               or saved.withdrawn_at < saved.created_at
                               or saved.updated_at < saved.withdrawn_at))):
        raise RestrictedTransitionUnavailable("Restricted transition readback mismatch")
    return saved


def fixture_final_submission_allowed(school_id, household_id, academic_year_id):
    return (
        getattr(settings, "JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE", False) is True
        and getattr(settings, "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE", False) is True
        and financial_scope_allowed(school_id, household_id, academic_year_id)
    )


def _locked_case(*, user, school_id, household_id, academic_year_id):
    if not financial_scope_allowed(school_id, household_id, academic_year_id):
        raise Http404()
    require_household_access(user, school_id=school_id, household_id=household_id)
    if not School.objects.select_for_update().filter(pk=school_id, is_active=True).exists():
        raise Http404()
    grant = HouseholdAccess.objects.select_for_update(of=("self",)).select_related("user").filter(
        household_id=household_id, household__school_id=school_id, household__is_active=True,
        user_id=user.pk, user__is_active=True, is_active=True,
    ).first()
    if grant is None:
        raise Http404()
    if not nonprivileged_family_account(grant.user):
        raise PermissionDenied()
    app = AidApplication.objects.select_for_update(of=("self",)).select_related("school", "household", "academic_year").filter(
        school_id=school_id, household_id=household_id, academic_year_id=academic_year_id,
        academic_year__school_id=school_id,
    ).first()
    if app is None:
        raise Http404()
    return app, grant


def _read_snapshot(app):
    row = SyntheticFinalSubmission.objects.select_related(
        "application", "consent__collection", "consent__review", "settlement__attempt", "plan",
    ).filter(application=app, audit__isnull=False).first()
    if row is None or app.status != AidApplication.STATUS_SUBMITTED:
        raise Http404()
    # The contract describes the original actor. Current reader authorization
    # is established separately; another active household member may read it.
    scope = OfflineReviewScope(app.pk, app.school_id, app.household_id, app.academic_year_id, row.actor_user_id)
    read_historical_submission(
        current_state=app.status, scope=scope, authorized_household_scope=True,
        prior_submission=OfflineSubmittedSnapshot(scope, row.review_digest, row.settlement_id),
    )
    return row


@transaction.atomic
def read_fictional_final_submission(**scope):
    """Historical read needs current household access, not a new submission gate."""
    app, _ = _locked_case(**scope)
    return _read_snapshot(app)


@transaction.atomic
def read_director_final_submission(*, user, school_id, academic_year_id, application_id):
    school = _lock_authorized_school(actor=user, school_id=school_id)
    app = AidApplication.objects.select_for_update(of=("self",)).filter(
        pk=application_id, school=school, academic_year_id=academic_year_id,
        academic_year__school_id=school.pk, household__school_id=school.pk, household__is_active=True,
        school__staff_access_grants__user_id=user.pk,
        school__staff_access_grants__user__is_active=True,
        school__staff_access_grants__role=SchoolStaffAccess.ROLE_AID_DIRECTOR,
        school__staff_access_grants__is_active=True,
    ).first()
    if app is None or not financial_scope_allowed(school.pk, app.household_id, academic_year_id):
        raise Http404()
    return _read_snapshot(app)


def _evidence_aad(snapshot):
    app = snapshot.application
    return (
        f"jireh:fictional-final-evidence:v1:{app.school_id}:{app.household_id}:{app.academic_year_id}:"
        f"{app.pk}:{snapshot.pk}:{snapshot.questionnaire_id}:{snapshot.questionnaire_revision}:"
        f"{snapshot.review_digest}:{snapshot.actor_user_id}:{snapshot.consent_id}:{snapshot.settlement_id}:{snapshot.plan_id}"
    ).encode("ascii")


def snapshot_evidence(snapshot, key):
    """Decrypt frozen evidence only after the caller has authorized this snapshot."""
    _guard(key)
    data = bytes(snapshot.evidence_ciphertext)
    if not 28 < len(data) <= 65564:
        raise SubmissionContractError("submission_snapshot_integrity_failed")
    try:
        evidence = json.loads(AESGCM(key).decrypt(data[:12], data[12:], _evidence_aad(snapshot)))
        if (type(evidence) is not dict or set(evidence) - {GEOGRAPHIC_CONTEXT} != BASE_EVIDENCE_FIELDS
                or sorted(row["selection_id"] for row in evidence["children"]) != snapshot.selection_ids
                or sorted(row["id"] for row in evidence["documents"]) != snapshot.document_ids):
            raise ValueError
    except (InvalidTag, KeyError, TypeError, ValueError, UnicodeDecodeError):
        raise SubmissionContractError("submission_snapshot_integrity_failed") from None
    frozen = SimpleNamespace(revision=snapshot.questionnaire_revision, ciphertext=snapshot.questionnaire_ciphertext)
    try:
        answers, binding = _decode_snapshot(frozen, snapshot.application, key)
        policy = None
        if "financial_profile" in answers:
            policy = detailed_submission_basis(snapshot.application, answers, binding,
                [row["household_student_id"] for row in evidence["children"]],
                historical_plan_id=snapshot.plan_id)
        validate_frozen_geographic_context(evidence, answers=answers, policy=policy,
            questionnaire_revision=snapshot.questionnaire_revision, source_version=1)
    except (QuestionnaireValidationError, KeyError, TypeError):
        raise SubmissionContractError("submission_snapshot_integrity_failed") from None
    return {"answers": answers, **evidence}


def _frozen_evidence(app, review):
    selections = AidApplicationStudent.objects.for_school(app.school_id).active().filter(
        application=app, household_student__household_id=app.household_id,
    ).select_related("household_student__student").order_by("pk")
    return {
        "children": [{
            "selection_id": str(row.pk), "student_id": str(row.household_student.student_id),
            "household_student_id": str(row.household_student_id), "generation": row.generation,
            "first_name": row.household_student.student.first_name, "last_name": row.household_student.student.last_name,
        } for row in selections],
        "documents": [{
            "id": str(row.pk), "version": row.version, "category": row.category,
            "detected_media_type": row.detected_media_type, "byte_count": row.byte_count,
            "sha256": row.sha256, "object_key": str(row.object_key),
        } for row in review["documents"]],
        "school_questions": review["school_questions"],
    }


def _persist_snapshot(app, grant, review, consent, payment, action_id):
    evidence = _frozen_evidence(app, review)
    plan = FictionalSchoolPlanRevision.objects.filter(
        school_id=app.school_id, academic_year_id=app.academic_year_id,
    ).order_by("-revision").first()
    detailed_policy = review.get("detailed_policy")
    if detailed_policy is not None and (plan is None or plan.pk != detailed_policy.plan_id):
        raise SubmissionContractError("submission_review_changed")
    if review.get(GEOGRAPHIC_CONTEXT) is not None:
        evidence[GEOGRAPHIC_CONTEXT] = review[GEOGRAPHIC_CONTEXT]
    snapshot = SyntheticFinalSubmission(
        application=app, action_id=action_id, actor_user_id=grant.user_id, consent=consent,
        settlement_id=payment.receipt_id, questionnaire=review["snapshot"],
        questionnaire_revision=review["revision"], review_digest=review["digest"],
        questionnaire_ciphertext=bytes(review["snapshot"].ciphertext), plan=plan,
        selection_ids=sorted(row["selection_id"] for row in evidence["children"]),
        document_ids=sorted(row["id"] for row in evidence["documents"]),
    )
    plain = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(plain) > 65536:
        raise SubmissionContractError("submission_snapshot_size_invalid")
    nonce = os.urandom(12)
    snapshot.evidence_ciphertext = nonce + AESGCM(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY).encrypt(
        nonce, plain, _evidence_aad(snapshot),
    )
    transitions = _restricted_client()
    if transitions is not None:
        snapshot.full_clean()
        identity = transitions.submit(snapshot_id=snapshot.pk, action_id=snapshot.action_id,
            actor_id=snapshot.actor_user_id, application_id=app.pk, consent_id=snapshot.consent_id,
            settlement_id=snapshot.settlement_id, questionnaire_id=snapshot.questionnaire_id,
            questionnaire_revision=snapshot.questionnaire_revision, review_digest=snapshot.review_digest,
            plan_id=snapshot.plan_id, evidence_ciphertext=bytes(snapshot.evidence_ciphertext))
        saved = _reload_restricted(snapshot, identity)
        app.refresh_from_db(fields=["status", "updated_at"])
        if (app.status != AidApplication.STATUS_SUBMITTED
                or not SyntheticFinalSubmissionAudit.objects.filter(
                    submission=saved, actor_user_id=grant.user_id).exists()):
            raise transitions.RestrictedTransitionUnavailable("Restricted submission readback mismatch")
        return saved
    snapshot.save()
    SyntheticFinalSubmissionAudit.objects.create(submission=snapshot, actor_user_id=grant.user_id)
    app.status = AidApplication.STATUS_SUBMITTED
    app.save(update_fields=["status", "updated_at"])
    return snapshot


def _submission_intent(app, payment, records, *, prior=None):
    collection, reaffirmation, attestation = records
    now = timezone.now().astimezone(UTC)
    return validate_submission_intent(
        current_state=app.status, accuracy_attested=True, consent_version=USE_CONSENT_VERSION,
        disclosure_is_approved=True, questionnaire_is_complete=True, authorized_household_scope=True,
        fee_obligation=quote_application_submission_fee(
            application_id=app.pk, school_id=app.school_id, household_id=app.household_id,
            academic_year_id=app.academic_year_id,
        ), payment_reconciliation=payment,
        review_evidence=OfflineReviewEvidence(
            collection.scope, payment.originating_review_digest, collection, reaffirmation, attestation,
            now, current_intake_window(app, now=now) is not None, True,
        ), prior_submission=prior,
    )


def _revalidate_retry(app, grant, snapshot, action_id, digest):
    if (snapshot.action_id != action_id or snapshot.actor_user_id != grant.user_id
            or not compare_digest(snapshot.review_digest, digest)):
        raise SubmissionContractError("submission_prior_snapshot_conflict")
    from jireh.runtime.customer_contributor_sessions import independent_contributor_review_required
    from jireh.schools.workspace_contributor_exception import contributor_review_pending

    if contributor_review_pending(app.pk) or independent_contributor_review_required(app, user=grant.user):
        raise SubmissionContractError("submission_review_changed")
    consent = current_review_receipt(app, snapshot.consent.review)
    if consent is None or consent.pk != snapshot.consent_id or consent.grant_id != grant.pk:
        raise SubmissionContractError("consent_review_required")
    payment = _reconciled_event(app, consent.review, consent)
    scope = OfflineReviewScope(app.pk, app.school_id, app.household_id, app.academic_year_id, snapshot.actor_user_id)
    collection = consent.collection
    records = (
        OfflineConsentRecord(scope, ConsentPurpose.COLLECTION, collection.use_version, collection.use_digest,
                             None, True, collection.created_at),
        OfflineConsentRecord(scope, ConsentPurpose.REVIEW_USE, consent.use_version, consent.use_digest,
                             digest, True, consent.created_at),
        OfflineConsentRecord(scope, ConsentPurpose.REVIEW_ACCURACY, consent.accuracy_version, consent.accuracy_digest,
                             digest, True, consent.created_at),
    )
    _submission_intent(app, payment, records, prior=OfflineSubmittedSnapshot(scope, digest, snapshot.settlement_id))
    return snapshot


@transaction.atomic
def submit_fictional_application(*, action_id, expected_digest, confirmed, **scope):
    """Commit the snapshot, required audit and state, or roll back all three."""
    _restricted_client()
    if not fixture_final_submission_allowed(scope["school_id"], scope["household_id"], scope["academic_year_id"]):
        raise Http404()
    app, grant = _locked_case(**scope)
    if confirmed is not True or type(action_id) is not UUID or action_id.int == 0:
        raise SubmissionContractError("submission_action_required")
    if type(expected_digest) is not str or not fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise SubmissionContractError("submission_review_changed")
    require_intake_window(app)
    if app.status == AidApplication.STATUS_SUBMITTED:
        return _revalidate_retry(app, grant, _read_snapshot(app), action_id, expected_digest)
    if app.status != AidApplication.STATUS_DRAFT or SyntheticAidSubmission.objects.filter(application=app).exists():
        raise SubmissionContractError("submission_state_invalid")
    payment = read_current_fictional_reconciliation(**scope, expected_digest=expected_digest)
    review = read_fictional_application_review(**scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
    records = read_current_consent(**scope, expected_digest=expected_digest)
    consent = current_review_receipt(app, review["confirmation"])
    if consent is None or consent.grant_id != grant.pk:
        raise SubmissionContractError("consent_review_required")
    _submission_intent(app, payment, records)
    return _persist_snapshot(app, grant, review, consent, payment, action_id)


@transaction.atomic
def final_submission_context(*, expected_digest, **scope):
    if not fixture_final_submission_allowed(scope["school_id"], scope["household_id"], scope["academic_year_id"]):
        return None
    app, _ = _locked_case(**scope)
    result = {"settlement_recorded": has_settlement_history(app), "ready": False, "action_id": uuid4(),
              "intake_open": current_intake_window(app) is not None}
    if (app.status != AidApplication.STATUS_DRAFT or not result["intake_open"]
            or not result["settlement_recorded"] or SyntheticAidSubmission.objects.filter(application=app).exists()):
        return result
    try:
        read_current_fictional_reconciliation(**scope, expected_digest=expected_digest)
    except SubmissionContractError:
        return result
    result["ready"] = True
    return result


def receipt_metadata(snapshot):
    """Safe status fields; encrypted answers and object locators stay private."""
    return {
        "receipt_id": str(snapshot.pk), "submitted_at": snapshot.created_at.isoformat(),
        "questionnaire_revision": snapshot.questionnaire_revision,
        "child_count": len(snapshot.selection_ids), "document_count": len(snapshot.document_ids),
        "settlement_reversed": SyntheticPaymentEvent.objects.filter(
            original_id=snapshot.settlement_id, kind=SyntheticPaymentEvent.REVERSED,
        ).exists(),
    }
