"""Scoped fictional corrections and reviewed withdrawals of immutable submissions."""
import hashlib
import json
import os
from hmac import compare_digest
from re import fullmatch
from types import SimpleNamespace
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.schools.models import GrantTransitionEvent, HouseholdAccess, School, SchoolStaffAccess

from .fictional_school_questions import fictional_question_label, school_questions_for_draft
from .geographic_context import (
    BASE_EVIDENCE_FIELDS, GEOGRAPHIC_CONTEXT, freeze_geographic_context, validate_frozen_geographic_context,
)
from .models import (
    AidApplication, SyntheticAmendmentDecision, SyntheticAmendmentProposal, SyntheticAmendmentReceipt,
)
from .submission_contract import (
    ACCURACY_SHA256, ACCURACY_VERSION, USE_CONSENT_SHA256, USE_CONSENT_VERSION, SubmissionContractError,
)
from .synthetic_final_submission import (
    _locked_case, _read_snapshot, _reload_restricted, _restricted_client,
    read_director_final_submission, snapshot_evidence,
)
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import (
    _decode_snapshot, _encode, _guard, _require_bound_policy, detailed_submission_basis, detailed_submission_enabled,
)

_REVIEW_PERMISSION = "review_synthetic_submission_amendment"
_SECTIONS = ("income", "assets", "liabilities", "expenses")
_REQUESTS = (SyntheticAmendmentReceipt.CORRECTION_REQUEST, SyntheticAmendmentReceipt.WITHDRAWAL_REQUEST)


def _error(code):
    raise SubmissionContractError("amendment_" + code)


def _key(key):
    value = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY if key is None else key
    _guard(value)
    return value


def _action(value):
    if type(value) is not UUID or value.int == 0:
        _error("action_required")


def _version(value):
    if type(value) is not int or value < 1:
        _error("version_invalid")


def _enabled():
    _restricted_client()
    if getattr(settings, "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE", False) is not True:
        raise Http404()


def detailed_correction_enabled(app):
    """Admit only explicitly configured fictional restricted corrections."""
    from jireh.runtime.restricted_admission import restricted_profile_requested

    from jireh.runtime.customer_financial_policy import durable_scope_mode

    restricted = restricted_profile_requested()
    if not detailed_submission_enabled(app, allow_restricted=restricted):
        return False
    if not restricted:
        return True
    if _restricted_client() is None:
        return False
    if durable_scope_mode():
        from .models import SyntheticAidPolicyRevision
        from .submitted_geographic_policy import reference_tax_treatment_selected

        original = _read_snapshot(app)
        context = snapshot_evidence(original, _key(None)).get(GEOGRAPHIC_CONTEXT)
        if context is None:
            return False
        binding = context["policy"]
        policy = SyntheticAidPolicyRevision.objects.filter(pk=binding["id"], revision=binding["revision"],
            policy_sha256=binding["sha256"], school_id=app.school_id, academic_year_id=app.academic_year_id,
            plan_id=original.plan_id).first()
        return policy is not None and reference_tax_treatment_selected(policy.policy_payload)
    return getattr(settings, "JIREH_SYNTHETIC_DETAILED_CORRECTION_ACCEPTANCE", False) is True


def _family(scope):
    app, grant = _locked_case(**scope)
    return app, grant, _read_snapshot(app)


def _save(row):
    try:
        with transaction.atomic():
            transitions = _restricted_client()
            if transitions is None:
                row.save()
            else:
                row.full_clean()
                if isinstance(row, SyntheticAmendmentProposal):
                    identity = transitions.amend_propose(proposal_id=row.pk, action_id=row.action_id,
                        submission_id=row.submission_id, actor_id=row.collection.actor_user_id,
                        collection_id=row.collection_id, expected_base_version=row.base_version,
                        expected_base_decision_id=row.base_decision_id, review_digest=row.review_digest,
                        answers_ciphertext=bytes(row.answers_ciphertext), evidence_ciphertext=bytes(row.evidence_ciphertext))
                elif isinstance(row, SyntheticAmendmentDecision):
                    identity = transitions.amend_decide(decision_id=row.pk, action_id=row.action_id,
                        request_id=row.request_id, reviewer_id=row.reviewer_user_id,
                        reviewer_grant_id=row.reviewer_grant_id, expected_base_version=row.request.base_version,
                        outcome=row.outcome, reason_ciphertext=bytes(row.reason_ciphertext))
                elif isinstance(row, SyntheticAmendmentReceipt):
                    values = dict(receipt_id=row.pk, action_id=row.action_id, submission_id=row.submission_id,
                        actor_id=row.actor_user_id, grant_id=row.grant_id, expected_grant_epoch=row.grant_epoch)
                    if row.purpose == SyntheticAmendmentReceipt.PURPOSE_COLLECTION:
                        identity = transitions.amend_collect(**values)
                    elif row.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST:
                        identity = transitions.amend_correct(**values, proposal_id=row.proposal_id,
                            expected_review_digest=row.review_digest, reason_ciphertext=bytes(row.reason_ciphertext))
                    elif row.purpose == SyntheticAmendmentReceipt.WITHDRAWAL_REQUEST:
                        identity = transitions.amend_request_withdraw(**values, expected_base_version=row.base_version,
                            reason_ciphertext=bytes(row.reason_ciphertext))
                    else:
                        raise transitions.RestrictedTransitionUnavailable("Restricted amendment operation unavailable")
                else:
                    raise transitions.RestrictedTransitionUnavailable("Restricted amendment operation unavailable")
                row = _reload_restricted(row, identity)
    except (IntegrityError, ValidationError):
        if type(row).objects.filter(action_id=row.action_id).exists():
            _error("action_conflict")
        raise
    return row


def _permission(user, *, lock=False):
    permissions = Permission.objects.filter(
        content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
        codename=_REVIEW_PERMISSION,
    )
    if lock:
        permissions = permissions.select_for_update()
    permission = permissions.first()
    if permission is None:
        return False
    direct = user.user_permissions.through.objects.filter(user_id=user.pk, permission_id=permission.pk)
    if lock:
        direct = direct.select_for_update(of=("self",))
    if direct.exists():
        return True
    memberships = user.groups.through.objects.filter(user_id=user.pk)
    if lock:
        memberships = memberships.select_for_update(of=("self",))
    group_ids = list(memberships.values_list("group_id", flat=True))
    grants = Group.permissions.through.objects.filter(group_id__in=group_ids, permission_id=permission.pk)
    if lock:
        grants = grants.select_for_update(of=("self",))
    return grants.exists()


def amendment_review_authorized(user, school_id=None):
    """Inspect real explicit assignments, never a superuser permission shortcut."""
    if not getattr(user, "is_authenticated", False):
        return False
    current = get_user_model().objects.filter(pk=user.pk, is_active=True, is_superuser=False).first()
    if current is None:
        return False
    grants = SchoolStaffAccess.objects.filter(user_id=current.pk, is_active=True,
        role=SchoolStaffAccess.ROLE_AID_DIRECTOR, school__is_active=True)
    if school_id is not None:
        grants = grants.filter(school_id=school_id)
    return grants.exists() and _permission(current)


def _review_authority(reviewer, school_id):
    if not getattr(reviewer, "is_authenticated", False):
        raise PermissionDenied()
    transitions = _restricted_client()
    if transitions is not None and not transitions.lock_authority(
            actor_id=reviewer.pk, school_id=school_id, authority="AMENDMENT_REVIEW"):
        raise PermissionDenied()
    school = School.objects.select_for_update().filter(pk=school_id, is_active=True).first()
    if school is None:
        raise Http404()
    grant = SchoolStaffAccess.objects.select_for_update(of=("self",)).filter(
        school=school, user_id=reviewer.pk, is_active=True, role=SchoolStaffAccess.ROLE_AID_DIRECTOR,
    ).first()
    user = get_user_model().objects.select_for_update().filter(
        pk=reviewer.pk, is_active=True, is_superuser=False,
    ).first()
    if grant is None or user is None or not _permission(user, lock=transitions is None):
        raise PermissionDenied()
    return user, grant


def _review_case(school_id, academic_year_id, application_id):
    app = AidApplication.objects.select_for_update(of=("self",)).select_related(
        "school", "household", "academic_year",
    ).filter(pk=application_id, school_id=school_id, academic_year_id=academic_year_id,
        academic_year__school_id=school_id, household__school_id=school_id, household__is_active=True).first()
    if app is None or not financial_scope_allowed(school_id, app.household_id, academic_year_id):
        raise Http404()
    return app, _read_snapshot(app)


def _receipt_current(receipt, grant):
    return (
        receipt.grant_id == grant.pk and receipt.actor_user_id == grant.user_id
        and receipt.grant_epoch == grant.updated_at and receipt.withdrawn_at is None
        and grant.is_active and nonprivileged_family_account(grant.user)
        and not GrantTransitionEvent.objects.filter(grant_kind=GrantTransitionEvent.KIND_HOUSEHOLD,
            grant_id=grant.pk, created_at__gt=receipt.created_at).exists()
    )


def _collection(original, grant, collection_id=None):
    rows = SyntheticAmendmentReceipt.objects.select_related("grant__user").filter(
        submission=original, grant=grant, purpose=SyntheticAmendmentReceipt.PURPOSE_COLLECTION,
        grant_epoch=grant.updated_at, withdrawn_at__isnull=True,
        use_version=USE_CONSENT_VERSION, use_digest=USE_CONSENT_SHA256,
    )
    if collection_id is not None:
        rows = rows.filter(pk=collection_id)
    row = rows.order_by("-created_at", "-pk").first()
    return row if row is not None and _receipt_current(row, grant) else None


def _scope_aad(original):
    app = original.application
    return f"{app.school_id}:{app.household_id}:{app.academic_year_id}:{app.pk}:{original.pk}"


def _proposal_aad(row, purpose):
    consent = row.collection
    return (f"jireh:fictional-amendment:{purpose}:v1:{_scope_aad(row.submission)}:"
            f"{row.pk}:{row.action_id}:{row.base_version}:{row.base_decision_id}:{row.collection_id}:"
            f"{consent.actor_user_id}:{consent.grant_id}:{consent.grant_epoch.isoformat()}").encode("ascii")


def _reason_aad(row):
    if isinstance(row, SyntheticAmendmentDecision):
        binding = (f"decision:{row.pk}:{row.action_id}:{row.request_id}:{row.reviewer_user_id}:"
                   f"{row.reviewer_grant_id}:{row.outcome}:{row.applied_version}")
    else:
        binding = (f"request:{row.pk}:{row.action_id}:{row.purpose}:{row.actor_user_id}:{row.grant_id}:"
                   f"{row.grant_epoch.isoformat()}:{row.base_version}:{row.collection_id}:"
                   f"{row.proposal_id}:{row.review_digest}")
    return f"jireh:fictional-amendment:reason:v1:{_scope_aad(row.submission)}:{binding}".encode("ascii")


def _encrypt(plain, key, aad):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, plain, aad)


def _decrypt(ciphertext, key, aad, maximum):
    data = bytes(ciphertext)
    if not 28 < len(data) <= maximum:
        _error("snapshot_integrity_failed")
    try:
        return AESGCM(key).decrypt(data[:12], data[12:], aad)
    except InvalidTag:
        _error("snapshot_integrity_failed")


def _reason(reason):
    if type(reason) is not str or not reason.strip() or len(reason) > 4096:
        _error("reason_invalid")
    try:
        encoded = reason.encode("utf-8")
    except UnicodeEncodeError:
        _error("reason_invalid")
    if len(encoded) > 16384:
        _error("reason_invalid")
    return encoded


def _read_reason(row, key):
    try:
        text = _decrypt(row.reason_ciphertext, key, _reason_aad(row), 16412).decode("utf-8")
        _reason(text)
        return text
    except UnicodeDecodeError:
        _error("snapshot_integrity_failed")


def _proposal_digest(row):
    return hashlib.sha256(b"\0".join((
        _proposal_aad(row, "review"), bytes(row.answers_ciphertext), bytes(row.evidence_ciphertext),
        json.dumps([row.selection_ids, row.document_ids], separators=(",", ":")).encode("ascii"),
    ))).hexdigest()


def _proposal_evidence(row, key):
    if not compare_digest(row.review_digest, _proposal_digest(row)):
        _error("snapshot_integrity_failed")
    try:
        answers = json.loads(_decrypt(row.answers_ciphertext, key, _proposal_aad(row, "answers"), 32796))
        evidence = json.loads(_decrypt(row.evidence_ciphertext, key, _proposal_aad(row, "evidence"), 65564))
        if (type(answers) is not dict or type(evidence) is not dict
                or set(evidence) - {GEOGRAPHIC_CONTEXT} != BASE_EVIDENCE_FIELDS
                or sorted(child["selection_id"] for child in evidence["children"]) != row.selection_ids
                or sorted(document["id"] for document in evidence["documents"]) != row.document_ids
                or row.selection_ids != row.submission.selection_ids
                or row.document_ids != row.submission.document_ids):
            raise ValueError
        original = row.submission
        frozen = SimpleNamespace(revision=original.questionnaire_revision,
                                 ciphertext=original.questionnaire_ciphertext)
        original_answers, binding = _decode_snapshot(frozen, original.application, key)
        policy = None
        if "financial_profile" in original_answers or "financial_profile" in answers:
            if "financial_profile" not in original_answers or "financial_profile" not in answers:
                _error("snapshot_integrity_failed")
            policy = detailed_submission_basis(original.application, answers, binding,
                [child["household_student_id"] for child in evidence["children"]],
                historical_plan_id=original.plan_id)
        validate_frozen_geographic_context(evidence, answers=answers, policy=policy,
            questionnaire_revision=original.questionnaire_revision, source_version=row.base_version + 1)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        _error("snapshot_integrity_failed")
    return {"answers": answers, **evidence}


def _history(original):
    requests = list(SyntheticAmendmentReceipt.objects.filter(submission=original, purpose__in=_REQUESTS)
                    .select_related("collection").order_by("created_at", "pk"))
    decisions = {row.request_id: row for row in SyntheticAmendmentDecision.objects.filter(submission=original)}
    result = [{"version": 1, "request": None, "decision": None, "created_at": original.created_at,
               "purpose": "ORIGINAL", "outcome": SyntheticAmendmentDecision.APPROVED}]
    for request in requests:
        decision = decisions.get(request.pk)
        if decision is not None:
            outcome = decision.outcome
        elif request.withdrawn_at is not None:
            outcome = "WITHDRAWN"
        elif (request.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST
                and request.collection.withdrawn_at is not None):
            outcome = "CONSENT_WITHDRAWN"
        else:
            outcome = "PENDING"
        result.append({"version": decision.applied_version if decision else None,
            "request": request, "decision": decision, "created_at": request.created_at,
            "purpose": request.purpose, "outcome": outcome})
    return result


def _effective(original, key, version=None):
    approved = list(SyntheticAmendmentDecision.objects.select_related(
        "request__proposal__collection", "request__proposal__submission__application",
    ).filter(submission=original, outcome=SyntheticAmendmentDecision.APPROVED).order_by("applied_version"))
    if [row.applied_version for row in approved] != list(range(2, len(approved) + 2)):
        _error("snapshot_integrity_failed")
    latest = len(approved) + 1
    if version is None:
        version = latest
    _version(version)
    if version > latest:
        _error("version_invalid")
    relevant = [row for row in approved if row.applied_version <= version]
    source = None
    withdrawn = False
    for row in relevant:
        if row.request.base_version != row.applied_version - 1 or withdrawn:
            _error("snapshot_integrity_failed")
        if row.request.purpose == SyntheticAmendmentReceipt.WITHDRAWAL_REQUEST:
            withdrawn = True
        elif row.request.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST:
            source = row.request.proposal
        else:
            _error("snapshot_integrity_failed")
    evidence = _proposal_evidence(source, key) if source is not None else snapshot_evidence(original, key)
    return {"original_submission": original, "version": version, "source_proposal": source,
            **evidence, "plan": original.plan, "withdrawn": withdrawn,
            "decision": relevant[-1] if relevant else None, "history": _history(original)}


def _current_base(original, expected, key):
    _version(expected)
    state = _effective(original, key)
    if state["withdrawn"]:
        _error("withdrawn")
    if state["version"] != expected:
        _error("base_changed")
    return state


@transaction.atomic
def read_effective_family_submission(*, key=None, version=None, **scope):
    _, _, original = _family(scope)
    return _effective(original, _key(key), version)


@transaction.atomic
def read_effective_director_submission(*, user, school_id, academic_year_id, application_id, key=None, version=None):
    original = read_director_final_submission(user=user, school_id=school_id,
        academic_year_id=academic_year_id, application_id=application_id)
    return _effective(original, _key(key), version)


def read_submission_version(*, version, key=None, **scope):
    if "household_id" in scope and "application_id" not in scope:
        return read_effective_family_submission(version=version, key=key, **scope)
    if "application_id" in scope and "household_id" not in scope:
        return read_effective_director_submission(version=version, key=key, **scope)
    raise Http404()


@transaction.atomic
def read_amendment_collection_consent(**scope):
    _, grant, original = _family(scope)
    return _collection(original, grant)


@transaction.atomic
def record_amendment_collection_consent(*, action_id, use_affirmed, use_version, **scope):
    _enabled()
    _, grant, original = _family(scope)
    _action(action_id)
    if use_affirmed is not True or use_version != USE_CONSENT_VERSION:
        _error("collection_required")
    prior = SyntheticAmendmentReceipt.objects.filter(action_id=action_id).first()
    if prior is not None:
        if (prior.submission_id != original.pk or prior.purpose != SyntheticAmendmentReceipt.PURPOSE_COLLECTION
                or not _receipt_current(prior, grant)):
            _error("action_conflict")
        return prior
    if _effective(original, _key(None))["withdrawn"]:
        _error("withdrawn")
    if _collection(original, grant) is not None:
        _error("action_conflict")
    return _save(SyntheticAmendmentReceipt(submission=original, action_id=action_id,
        purpose=SyntheticAmendmentReceipt.PURPOSE_COLLECTION, actor_user_id=grant.user_id, grant=grant,
        grant_epoch=grant.updated_at, use_version=USE_CONSENT_VERSION, use_digest=USE_CONSENT_SHA256))


@transaction.atomic
def save_correction_proposal(*, action_id, expected_base_version, collection_id, answers, catalog, policy,
                             key=None, **scope):
    _enabled()
    app, grant, original = _family(scope)
    key = _key(key)
    _action(action_id)
    _version(expected_base_version)
    if type(collection_id) is not UUID:
        _error("collection_required")
    collection = _collection(original, grant, collection_id)
    if collection is None:
        _error("collection_required")
    base = _effective(original, key, expected_base_version)
    frozen = SimpleNamespace(revision=original.questionnaire_revision,
                             ciphertext=original.questionnaire_ciphertext)
    _, binding = _decode_snapshot(frozen, app, key)
    _require_bound_policy(binding, policy)
    prior = SyntheticAmendmentProposal.objects.filter(action_id=action_id).select_related(
        "submission__application", "collection",
    ).first()
    previous = base["answers"]
    if prior is not None:
        if (prior.submission_id != original.pk or prior.collection_id != collection.pk
                or prior.base_version != expected_base_version):
            _error("action_conflict")
        # An exact accepted retry retains its own links if live relationships
        # subsequently change; this evidence cannot authorize a new action.
        previous = _proposal_evidence(prior, key)["answers"]
    payload = _encode(answers, catalog, policy, draft=app, previous=previous, correction_reanswer=prior is None)
    normalized = json.loads(payload)
    detailed_policy = None
    if "financial_profile" in normalized:
        if not detailed_correction_enabled(app):
            _error("review_required")
        try:
            detailed_policy = detailed_submission_basis(app, normalized, binding,
                [child["household_student_id"] for child in base["children"]],
                historical_plan_id=original.plan_id)
        except QuestionnaireValidationError:
            _error("review_required")
    elif any(not normalized.get(section) for section in _SECTIONS):
        _error("review_required")
    if prior is not None:
        if previous != normalized:
            _error("action_conflict")
        return prior
    base = _current_base(original, expected_base_version, key)
    questions = school_questions_for_draft(app, normalized.get("school_questions", []))
    if questions.completion_missing():
        _error("review_required")
    evidence = {"children": base["children"], "documents": base["documents"], "school_questions": [
        {"label": fictional_question_label(answer.definition), "version": answer.definition.version,
         "value": ("Yes" if answer.value else "No") if type(answer.value) is bool else answer.value}
        for answer in questions.saved
    ]}
    freeze_geographic_context(evidence, answers=normalized, policy=detailed_policy,
        questionnaire_revision=original.questionnaire_revision, source_version=expected_base_version + 1,
        required=GEOGRAPHIC_CONTEXT in base)
    manifest = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(manifest) > 65536:
        _error("size_invalid")
    row = SyntheticAmendmentProposal(submission=original, action_id=action_id, collection=collection,
        base_version=expected_base_version, base_decision=base["decision"],
        selection_ids=list(original.selection_ids), document_ids=list(original.document_ids))
    row.answers_ciphertext = _encrypt(payload, key, _proposal_aad(row, "answers"))
    row.evidence_ciphertext = _encrypt(manifest, key, _proposal_aad(row, "evidence"))
    row.review_digest = _proposal_digest(row)
    _proposal_evidence(row, key)
    return _save(row)


def _find_proposal(original, proposal_id):
    if type(proposal_id) is not UUID:
        raise Http404()
    row = SyntheticAmendmentProposal.objects.select_related("submission__application", "collection").filter(
        pk=proposal_id, submission=original,
    ).first()
    if row is None:
        raise Http404()
    return row


@transaction.atomic
def read_correction_proposal(*, proposal_id, key=None, **scope):
    _, _, original = _family(scope)
    row = _find_proposal(original, proposal_id)
    return {"proposal": row, "digest": row.review_digest, "base_version": row.base_version,
            **_proposal_evidence(row, _key(key))}


@transaction.atomic
def list_correction_proposals(**scope):
    _, _, original = _family(scope)
    requests = {row.proposal_id: row for row in SyntheticAmendmentReceipt.objects.filter(
        submission=original, purpose=SyntheticAmendmentReceipt.CORRECTION_REQUEST)}
    decisions = {row.request_id: row for row in SyntheticAmendmentDecision.objects.filter(submission=original)}
    return [{"proposal": proposal, "request": requests.get(proposal.pk),
             "decision": decisions.get(requests[proposal.pk].pk) if proposal.pk in requests else None}
            for proposal in SyntheticAmendmentProposal.objects.select_related("collection").filter(
                submission=original).order_by("-created_at", "-pk")]


def _receipt_retry(prior, original, grant, *, purpose, base_version, reason, key, proposal=None):
    if (prior.submission_id != original.pk or prior.purpose != purpose
            or prior.actor_user_id != grant.user_id or prior.grant_id != grant.pk
            or prior.grant_epoch != grant.updated_at or prior.withdrawn_at is not None
            or prior.base_version != base_version or prior.proposal_id != (proposal.pk if proposal else None)
            or _read_reason(prior, key) != reason or not _receipt_current(prior, grant)):
        _error("action_conflict")
    return prior


@transaction.atomic
def request_correction(*, action_id, proposal_id, expected_digest, reviewed, use_affirmed, use_version,
                       accuracy_affirmed, accuracy_version, reason, key=None, **scope):
    _enabled()
    _, grant, original = _family(scope)
    key = _key(key)
    _action(action_id)
    plain_reason = _reason(reason)
    if (reviewed is not True or use_affirmed is not True or use_version != USE_CONSENT_VERSION
            or accuracy_affirmed is not True or accuracy_version != ACCURACY_VERSION):
        _error("review_required")
    proposal = _find_proposal(original, proposal_id)
    if (type(expected_digest) is not str or not fullmatch(r"[0-9a-f]{64}", expected_digest)
            or not compare_digest(expected_digest, proposal.review_digest)):
        _error("review_changed")
    collection = _collection(original, grant, proposal.collection_id)
    if collection is None:
        _error("collection_required")
    evidence = _proposal_evidence(proposal, key)
    if (_restricted_client() is not None and "financial_profile" in evidence["answers"]
            and not detailed_correction_enabled(original.application)):
        _error("review_required")
    prior = SyntheticAmendmentReceipt.objects.filter(action_id=action_id).first()
    if prior is not None:
        return _receipt_retry(prior, original, grant, purpose=SyntheticAmendmentReceipt.CORRECTION_REQUEST,
            base_version=proposal.base_version, reason=reason, key=key, proposal=proposal)
    _current_base(original, proposal.base_version, key)
    if SyntheticAmendmentReceipt.objects.filter(proposal=proposal).exists():
        _error("request_conflict")
    row = SyntheticAmendmentReceipt(submission=original, action_id=action_id,
        purpose=SyntheticAmendmentReceipt.CORRECTION_REQUEST, actor_user_id=grant.user_id, grant=grant,
        grant_epoch=grant.updated_at, base_version=proposal.base_version, collection=collection,
        proposal=proposal, review_digest=proposal.review_digest, use_version=USE_CONSENT_VERSION,
        use_digest=USE_CONSENT_SHA256, accuracy_version=ACCURACY_VERSION, accuracy_digest=ACCURACY_SHA256)
    row.reason_ciphertext = _encrypt(plain_reason, key, _reason_aad(row))
    _read_reason(row, key)
    return _save(row)


@transaction.atomic
def request_withdrawal(*, action_id, expected_base_version, confirmed, reason, key=None, **scope):
    _enabled()
    _, grant, original = _family(scope)
    key = _key(key)
    _action(action_id)
    _version(expected_base_version)
    plain_reason = _reason(reason)
    if confirmed is not True:
        _error("action_required")
    prior = SyntheticAmendmentReceipt.objects.filter(action_id=action_id).first()
    if prior is not None:
        return _receipt_retry(prior, original, grant, purpose=SyntheticAmendmentReceipt.WITHDRAWAL_REQUEST,
            base_version=expected_base_version, reason=reason, key=key)
    _current_base(original, expected_base_version, key)
    row = SyntheticAmendmentReceipt(submission=original, action_id=action_id,
        purpose=SyntheticAmendmentReceipt.WITHDRAWAL_REQUEST, actor_user_id=grant.user_id,
        grant=grant, grant_epoch=grant.updated_at, base_version=expected_base_version)
    row.reason_ciphertext = _encrypt(plain_reason, key, _reason_aad(row))
    _read_reason(row, key)
    return _save(row)


def _request(school_id, academic_year_id, application_id, request_id):
    if type(request_id) is not UUID:
        raise Http404()
    row = SyntheticAmendmentReceipt.objects.select_related("submission__application", "proposal", "collection").filter(
        pk=request_id, purpose__in=_REQUESTS, submission__application_id=application_id,
        submission__application__school_id=school_id, submission__application__academic_year_id=academic_year_id,
    ).first()
    if row is None:
        raise Http404()
    return row


def _request_evidence(row, key):
    if row.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST:
        if (row.proposal is None or row.proposal.submission_id != row.submission_id
                or row.proposal.collection_id != row.collection_id
                or row.proposal.base_version != row.base_version
                or row.review_digest != row.proposal.review_digest):
            _error("snapshot_integrity_failed")
        return _proposal_evidence(row.proposal, key)
    base = _effective(row.submission, key, row.base_version)
    return {name: base[name] for name in ("answers", "children", "documents", "school_questions")}


@transaction.atomic
def list_amendment_requests(*, reviewer, school_id, academic_year_id, application_id):
    _review_authority(reviewer, school_id)
    _, original = _review_case(school_id, academic_year_id, application_id)
    return [{"request": entry["request"], "decision": entry["decision"]}
            for entry in _history(original) if entry["request"] is not None]


@transaction.atomic
def read_amendment_request(*, reviewer, school_id, academic_year_id, application_id, request_id, key=None):
    _review_authority(reviewer, school_id)
    _, original = _review_case(school_id, academic_year_id, application_id)
    row = _request(school_id, academic_year_id, application_id, request_id)
    key = _key(key)
    current = _effective(original, key)
    decision = SyntheticAmendmentDecision.objects.filter(request=row).select_related("submission__application").first()
    return {"request": row, "proposal": row.proposal, "evidence": _request_evidence(row, key),
            "reason": _read_reason(row, key), "decision": decision,
            "decision_reason": _read_reason(decision, key) if decision else None,
            "base_version": row.base_version, "current_version": current["version"],
            "withdrawn": current["withdrawn"], "original_submission": original}


@transaction.atomic
def review_amendment_request(*, reviewer, school_id, academic_year_id, application_id, action_id,
                             request_id, expected_base_version, outcome, reason, key=None):
    _enabled()
    current_user, reviewer_grant = _review_authority(reviewer, school_id)
    row = _request(school_id, academic_year_id, application_id, request_id)
    if row.actor_user_id == current_user.pk:
        raise PermissionDenied()
    requester_grant = HouseholdAccess.objects.select_for_update(of=("self",)).select_related("user").filter(
        pk=row.grant_id, household__school_id=school_id,
    ).first()
    if requester_grant is not None:
        requester_grant.user = get_user_model().objects.select_for_update().get(pk=requester_grant.user_id)
    _, original = _review_case(school_id, academic_year_id, application_id)
    key = _key(key)
    _action(action_id)
    _version(expected_base_version)
    plain_reason = _reason(reason)
    if outcome not in (SyntheticAmendmentDecision.APPROVED, SyntheticAmendmentDecision.REJECTED):
        _error("decision_invalid")
    if expected_base_version != row.base_version:
        _error("base_changed")
    evidence = _request_evidence(row, key)
    if (_restricted_client() is not None and outcome == SyntheticAmendmentDecision.APPROVED
            and row.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST
            and "financial_profile" in evidence["answers"]
            and not detailed_correction_enabled(original.application)):
        _error("review_required")
    _read_reason(row, key)
    prior = SyntheticAmendmentDecision.objects.filter(action_id=action_id).select_related("submission__application").first()
    if prior is not None:
        if (prior.submission_id != original.pk or prior.request_id != row.pk
                or prior.reviewer_user_id != current_user.pk or prior.outcome != outcome
                or _read_reason(prior, key) != reason):
            _error("action_conflict")
        return prior
    if SyntheticAmendmentDecision.objects.filter(request=row).exists():
        _error("request_conflict")
    applied_version = None
    if outcome == SyntheticAmendmentDecision.APPROVED:
        current = _current_base(original, expected_base_version, key)
        if requester_grant is None or not _receipt_current(row, requester_grant):
            _error("review_required")
        if row.purpose == SyntheticAmendmentReceipt.CORRECTION_REQUEST:
            collection = _collection(original, requester_grant, row.collection_id)
            if (collection is None or row.use_version != USE_CONSENT_VERSION or row.use_digest != USE_CONSENT_SHA256
                    or row.accuracy_version != ACCURACY_VERSION or row.accuracy_digest != ACCURACY_SHA256):
                _error("review_required")
        applied_version = current["version"] + 1
    decision = SyntheticAmendmentDecision(submission=original, action_id=action_id, request=row,
        reviewer_user=current_user, reviewer_grant=reviewer_grant, outcome=outcome, applied_version=applied_version)
    decision.reason_ciphertext = _encrypt(plain_reason, key, _reason_aad(decision))
    _read_reason(decision, key)
    return _save(decision)


@transaction.atomic
def withdraw_amendment_receipt(*, receipt_id, **scope):
    """Withdraw prospective consent or an undecided request, preserving past decisions."""
    _enabled()
    _, grant, original = _family(scope)
    if type(receipt_id) is not UUID:
        raise Http404()
    row = SyntheticAmendmentReceipt.objects.filter(pk=receipt_id, submission=original, grant=grant).first()
    if row is None:
        raise Http404()
    if SyntheticAmendmentDecision.objects.filter(request=row).exists():
        _error("request_conflict")
    if row.withdrawn_at is None:
        transitions = _restricted_client()
        if transitions is not None:
            identity = transitions.amend_revoke(receipt_id=row.pk, actor_id=grant.user_id,
                expected_grant_epoch=grant.updated_at)
            return _reload_restricted(row, identity, withdrawal=True)
        now = timezone.now()
        SyntheticAmendmentReceipt.objects.filter(pk=row.pk, withdrawn_at__isnull=True).update(
            withdrawn_at=now, updated_at=now,
        )
        row.withdrawn_at = now
    return row
