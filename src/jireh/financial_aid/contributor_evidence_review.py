"""School-only review of an exact private fictional disclosure; never aggregate it."""
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404

from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.schools.models import HouseholdAccess, School, SchoolStaffAccess
from .contributor_evidence_storage import _context, _read
from .contributor_financial_evidence import ContributorEvidenceError
from .models import AidApplication, SyntheticContributorEvidence, SyntheticContributorEvidenceReview
from .synthetic_final_submission import _restricted_client


def _review_case_context(user, school_id, academic_year_id, application_id):
    if (not getattr(user, "is_authenticated", False)
            or getattr(settings, "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE", False) is not True):
        raise Http404()
    transitions = _restricted_client()
    if transitions is not None and not transitions.lock_authority(
        actor_id=user.pk, school_id=school_id, authority="PRIVATE_CONTRIBUTOR_REVIEW",
    ):
        raise Http404()
    get_object_or_404(School.objects.select_for_update(), pk=school_id, is_active=True)
    reviewer = get_object_or_404(get_user_model().objects.select_for_update(), pk=user.pk,
                                 is_active=True, is_superuser=False)
    grant = get_object_or_404(SchoolStaffAccess.objects.select_for_update(), school_id=school_id,
                              user=reviewer, role=SchoolStaffAccess.ROLE_AID_DIRECTOR, is_active=True)
    permissions = reviewer.user_permissions.through.objects.filter(
        user_id=reviewer.pk, permission__content_type__app_label="financial_aid",
        permission__content_type__model="syntheticcontributorevidencereview",
        permission__codename="review_private_contributor_evidence")
    if transitions is None:
        permissions = permissions.select_for_update(of=("self",))
    if not permissions.exists():
        raise Http404()
    app = get_object_or_404(AidApplication.objects.select_for_update(of=("self",)), pk=application_id,
                            school_id=school_id, academic_year_id=academic_year_id,
                            household__school_id=school_id, household__is_active=True,
                            academic_year__school_id=school_id, status=AidApplication.STATUS_DRAFT)
    if (not financial_scope_allowed(school_id, app.household_id, academic_year_id)
            or HouseholdAccess.objects.filter(user=reviewer, household_id=app.household_id, is_active=True).exists()):
        raise Http404()
    return app, grant


_EVIDENCE_FIELDS = frozenset({"id", "application_id", "actor_user_id", "grant_id", "member_id",
    "questionnaire_revision", "revision", "grant_sha256", "policy_sha256", "reporting_year", "balance_date"})
_REVIEW_FIELDS = frozenset({"id", "action_id", "reviewer_id", "reviewer_grant_id", "evidence_sha256", "outcome"})


def _wire_record(model, fields, values):
    if type(values) is not dict or set(values) != fields:
        raise ContributorEvidenceError("contributor_review_unavailable")
    uuid_fields = ("id", "application_id", "grant_id", "member_id", "action_id", "reviewer_grant_id")
    try:
        decoded = {name: UUID(value) if name in uuid_fields else value for name, value in values.items()}
    except (ValueError, AttributeError, TypeError):
        raise ContributorEvidenceError("contributor_review_unavailable") from None
    return model(**decoded)


def _restricted_review_rows(transitions, user_id, app_id, evidence_id):
    values = transitions.private_contributor_review_read(actor_id=user_id, application_id=app_id,
                                                         evidence_id=evidence_id)
    if values is None:
        raise Http404()
    if type(values) is not dict or set(values) != {"evidence", "review"} or type(values["evidence"]) is not dict:
        raise ContributorEvidenceError("contributor_review_unavailable")
    data = values["evidence"].copy()
    encoded = data.pop("ciphertext_hex", None)
    if type(encoded) is not str or not 58 <= len(encoded) <= 65592:
        raise ContributorEvidenceError("contributor_review_unavailable")
    row = _wire_record(SyntheticContributorEvidence, _EVIDENCE_FIELDS, data)
    try:
        row.ciphertext = bytes.fromhex(encoded)
    except ValueError:
        raise ContributorEvidenceError("contributor_review_unavailable") from None
    if row.pk != evidence_id or row.application_id != app_id:
        raise ContributorEvidenceError("contributor_review_unavailable")
    review = values["review"]
    return row, _wire_record(SyntheticContributorEvidenceReview, _REVIEW_FIELDS, review) if review is not None else None


def _review_context(user, school_id, academic_year_id, application_id, evidence_id):
    app, grant = _review_case_context(user, school_id, academic_year_id, application_id)
    transitions = _restricted_client()
    if transitions is None:
        row = get_object_or_404(SyntheticContributorEvidence, pk=evidence_id, application=app)
        if SyntheticContributorEvidence.objects.filter(grant_id=row.grant_id, revision__gt=row.revision).exists():
            raise Http404()
        review = SyntheticContributorEvidenceReview.objects.filter(evidence=row).first()
    else:
        row, review = _restricted_review_rows(transitions, user.pk, app.pk, evidence_id)
    if row.actor_user_id == user.pk:
        raise Http404()
    # Reuse the contributor's current authorization and policy/revision checks.
    # A stale, expired, or removed grant never broadens school access.
    bound_app, binding, key, _ = _context(row.actor_user, row.grant_id, allow_restricted=transitions is not None)
    if bound_app.pk != app.pk:
        raise Http404()
    payload = _read(row, binding, key)
    digest = sha256(bytes(row.ciphertext)).hexdigest()
    if review is not None and (review.evidence_sha256 != digest or review.outcome not in ("VERIFIED", "NEEDS_CORRECTION")):
        raise ContributorEvidenceError("contributor_review_unavailable")
    return row, grant, payload, digest, review


def _projection(row, payload, digest, review):
    return {"evidence_id": str(row.pk), "revision": row.revision, "questionnaire_revision": row.questionnaire_revision,
            "evidence_sha256": digest, "profile": payload["profile"], "observed_at": payload["observed_at"],
            "review": ({"id": str(review.pk), "outcome": review.outcome} if review else None),
            "reconciliation_required": True, "fictional_only": True}


@transaction.atomic
def list_private_contributor_reviews(*, user, school_id, academic_year_id, application_id):
    """Discover current reviewable evidence without exposing contributor amounts or identity."""
    app, _ = _review_case_context(user, school_id, academic_year_id, application_id)
    transitions = _restricted_client()
    if transitions is None:
        rows = SyntheticContributorEvidence.objects.filter(application=app)
        latest = rows.filter(grant_id=OuterRef("grant_id")).order_by("-revision").values("pk")[:1]
        identifiers = rows.filter(pk=Subquery(latest)).order_by("pk").values_list("pk", flat=True)[:101]
    else:
        values = transitions.private_contributor_review_list(actor_id=user.pk, application_id=app.pk)
        if type(values) is not dict or set(values) != {"ids"} or type(values["ids"]) is not list or len(values["ids"]) > 101:
            raise ContributorEvidenceError("contributor_review_unavailable")
        try:
            identifiers = tuple(UUID(value) for value in values["ids"])
        except (ValueError, AttributeError, TypeError):
            raise ContributorEvidenceError("contributor_review_unavailable") from None
    entries, unavailable = [], False
    for evidence_id in identifiers:
        if len(entries) >= 100:
            unavailable = True
            break
        try:
            current, _, _, _, receipt = _review_context(user, school_id, academic_year_id, application_id, evidence_id)
        except (Http404, ContributorEvidenceError):
            unavailable = True
            continue
        entries.append({"evidence_id": str(current.pk), "revision": current.revision,
                        "outcome": receipt.outcome if receipt else None})
    return {"entries": entries, "unavailable": unavailable}


@transaction.atomic
def read_private_contributor_review(**scope):
    row, _, payload, digest, review = _review_context(**scope)
    return _projection(row, payload, digest, review)


@transaction.atomic
def record_private_contributor_review(*, action_id, expected_digest, outcome, confirmed, **scope):
    row, grant, payload, digest, prior = _review_context(**scope)
    if type(action_id) is not UUID or not action_id.int or confirmed is not True or outcome not in ("VERIFIED", "NEEDS_CORRECTION"):
        raise ContributorEvidenceError("contributor_review_invalid")
    if expected_digest != digest:
        raise ContributorEvidenceError("contributor_review_changed")
    if prior is not None:
        if (prior.action_id, prior.reviewer_id, prior.reviewer_grant_id, prior.outcome, prior.evidence_sha256) != (
                action_id, scope["user"].pk, grant.pk, outcome, digest):
            raise ContributorEvidenceError("contributor_review_conflict")
        return _projection(row, payload, digest, prior)
    review = SyntheticContributorEvidenceReview(evidence=row, reviewer_id=scope["user"].pk, reviewer_grant=grant,
                                                action_id=action_id, evidence_sha256=digest, outcome=outcome)
    transitions = _restricted_client()
    if transitions is None:
        if SyntheticContributorEvidenceReview.objects.filter(action_id=action_id).exists():
            raise ContributorEvidenceError("contributor_review_conflict")
        review._append()
    else:
        try:
            with transaction.atomic():
                identity = transitions.private_contributor_review_append(actor_id=review.reviewer_id,
                    application_id=row.application_id, evidence_id=row.pk, review_id=review.pk,
                    action_id=action_id, evidence_digest=digest, outcome=outcome)
        except IntegrityError:
            raise ContributorEvidenceError("contributor_review_conflict") from None
        _, saved = _restricted_review_rows(transitions, review.reviewer_id, row.application_id, row.pk)
        if (identity != review.pk or saved is None or any(
            getattr(saved, field) != getattr(review, field) for field in _REVIEW_FIELDS
        )):
            raise ContributorEvidenceError("contributor_review_unavailable")
        review = saved
    return _projection(row, payload, digest, review)
