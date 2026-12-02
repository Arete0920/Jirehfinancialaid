"""School-only review of an exact private fictional disclosure; never aggregate it."""
from hashlib import sha256
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404

from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.runtime.restricted_admission import restricted_profile_requested
from jireh.schools.models import School, SchoolStaffAccess
from .contributor_evidence_storage import _context, _read
from .contributor_financial_evidence import ContributorEvidenceError
from .models import AidApplication, SyntheticContributorEvidence, SyntheticContributorEvidenceReview


def _review_context(user, school_id, academic_year_id, application_id, evidence_id):
    if restricted_profile_requested() or not getattr(user, "is_authenticated", False):
        raise Http404()
    get_object_or_404(School.objects.select_for_update(), pk=school_id, is_active=True)
    reviewer = get_object_or_404(get_user_model().objects.select_for_update(), pk=user.pk, is_active=True)
    grant = get_object_or_404(SchoolStaffAccess.objects.select_for_update(), school_id=school_id,
                              user=reviewer, role=SchoolStaffAccess.ROLE_AID_DIRECTOR, is_active=True)
    permissions = reviewer.user_permissions.through.objects.select_for_update(of=("self",)).filter(
        user_id=reviewer.pk, permission__content_type__app_label="financial_aid",
        permission__content_type__model="syntheticcontributorevidencereview",
        permission__codename="review_private_contributor_evidence")
    if not permissions.exists():
        raise Http404()
    app = get_object_or_404(AidApplication.objects.select_for_update(of=("self",)), pk=application_id,
                            school_id=school_id, academic_year_id=academic_year_id,
                            household__school_id=school_id, household__is_active=True,
                            academic_year__school_id=school_id, status=AidApplication.STATUS_DRAFT)
    if not financial_scope_allowed(school_id, app.household_id, academic_year_id):
        raise Http404()
    row = get_object_or_404(SyntheticContributorEvidence, pk=evidence_id, application=app)
    if SyntheticContributorEvidence.objects.filter(grant_id=row.grant_id, revision__gt=row.revision).exists():
        raise Http404()
    # Reuse the contributor's current authorization and policy/revision checks.
    # A stale, expired, or removed grant never broadens school access.
    bound_app, binding, key, _ = _context(row.actor_user, row.grant_id)
    if bound_app.pk != app.pk:
        raise Http404()
    payload = _read(row, binding, key)
    return row, grant, payload, sha256(bytes(row.ciphertext)).hexdigest()


def _projection(row, payload, digest, review):
    return {"evidence_id": str(row.pk), "revision": row.revision, "questionnaire_revision": row.questionnaire_revision,
            "evidence_sha256": digest, "profile": payload["profile"], "observed_at": payload["observed_at"],
            "review": ({"id": str(review.pk), "outcome": review.outcome} if review else None),
            "reconciliation_required": True, "fictional_only": True}


@transaction.atomic
def read_private_contributor_review(**scope):
    row, _, payload, digest = _review_context(**scope)
    review = SyntheticContributorEvidenceReview.objects.filter(evidence=row).first()
    return _projection(row, payload, digest, review)


@transaction.atomic
def record_private_contributor_review(*, action_id, expected_digest, outcome, confirmed, **scope):
    row, grant, payload, digest = _review_context(**scope)
    if type(action_id) is not UUID or not action_id.int or confirmed is not True or outcome not in ("VERIFIED", "NEEDS_CORRECTION"):
        raise ContributorEvidenceError("contributor_review_invalid")
    if expected_digest != digest:
        raise ContributorEvidenceError("contributor_review_changed")
    prior = SyntheticContributorEvidenceReview.objects.filter(evidence=row).first()
    if prior is not None:
        if (prior.action_id, prior.reviewer_id, prior.reviewer_grant_id, prior.outcome, prior.evidence_sha256) != (
                action_id, scope["user"].pk, grant.pk, outcome, digest):
            raise ContributorEvidenceError("contributor_review_conflict")
        return _projection(row, payload, digest, prior)
    if SyntheticContributorEvidenceReview.objects.filter(action_id=action_id).exists():
        raise ContributorEvidenceError("contributor_review_conflict")
    review = SyntheticContributorEvidenceReview(evidence=row, reviewer_id=scope["user"].pk, reviewer_grant=grant,
                                                action_id=action_id, evidence_sha256=digest, outcome=outcome)
    review._append()
    return _projection(row, payload, digest, review)
