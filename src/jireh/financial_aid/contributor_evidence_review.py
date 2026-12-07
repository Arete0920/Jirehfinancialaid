"""School-only review of an exact private fictional disclosure; never aggregate it."""
from hashlib import sha256
from re import fullmatch
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from jireh.runtime.customer_financial_policy import financial_scope_allowed
from jireh.schools.models import GrantTransitionEvent, HouseholdAccess, School, SchoolStaffAccess
from .contributor_evidence_storage import _context, _read
from .contributor_financial_evidence import ContributorEvidenceError
from .detailed_financial_profile import GROUPS
from .models import (AidApplication, SyntheticContributorEvidence, SyntheticContributorEvidenceReview,
                     SyntheticQuestionnaireDraft, SyntheticContributorReconciliation,
                     SyntheticFinalSubmission, SyntheticAmendmentDecision)
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import _decode_snapshot
from jireh.runtime.customer_contributor_sessions import _configured_grants, _session_binding
from jireh.runtime.customer_family_sessions import nonprivileged_family_account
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


def _current_evidence_ids(app, user):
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
    return tuple(identifiers)


@transaction.atomic
def list_private_contributor_reviews(*, user, school_id, academic_year_id, application_id):
    """Discover current reviewable evidence without exposing contributor amounts or identity."""
    app, _ = _review_case_context(user, school_id, academic_year_id, application_id)
    identifiers = _current_evidence_ids(app, user)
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


def _comparison_lines(household, profiles):
    """Compare explicitly reported amounts, never decide inclusion in aid."""
    lines = []
    for group in ("income", "assets", "debts"):
        household_values = household.get(group, {})
        for field, definition in sorted(GROUPS[group][1].items()):
            if definition[0] not in ("money", "balance"):
                continue
            reported = [profile[group][field] for profile in profiles if field in profile.get(group, {})]
            household_cents = household_values.get(field)
            if not reported and household_cents is None:
                continue
            private_cents = sum(reported) if reported else None
            if len(reported) != len(profiles):
                comparison = "PRIVATE_REPORTING_INCOMPLETE"
            elif household_cents is None:
                comparison = "HOUSEHOLD_NOT_REPORTED"
            elif private_cents > household_cents:
                comparison = "PRIVATE_REPORTED_EXCEEDS_HOUSEHOLD"
            elif private_cents < household_cents:
                comparison = "PRIVATE_REPORTED_BELOW_HOUSEHOLD"
            else:
                comparison = "REPORTED_TOTALS_MATCH"
            lines.append({"group": group, "field": field, "household_cents": household_cents,
                          "private_reported_cents": private_cents, "reported_count": len(reported),
                          "comparison": comparison})
    return lines


def _registry_for_case(app):
    grants = tuple(item for item in _configured_grants() if item.application_id == app.pk)
    if not grants or any((item.school_id, item.household_id, item.academic_year_id) !=
                         (app.school_id, app.household_id, app.academic_year_id) for item in grants):
        return (), None, None
    hashes = sorted(_session_binding(item)["binding"] for item in grants)
    return grants, sha256("|".join(hashes).encode("ascii")).hexdigest(), min(item.expires_at for item in grants)


def _review_authority_current(app, row):
    reviewer = row.reviewer
    grant = row.reviewer_grant
    return (reviewer.is_active and not reviewer.is_superuser and grant.is_active
            and grant.user_id == reviewer.pk and grant.school_id == app.school_id
            and grant.role == SchoolStaffAccess.ROLE_AID_DIRECTOR
            and row.created_at >= grant.updated_at
            and reviewer.user_permissions.filter(content_type__app_label="financial_aid",
                content_type__model="syntheticcontributorevidencereview",
                codename="review_private_contributor_evidence").exists()
            and not HouseholdAccess.objects.filter(user=reviewer, household_id=app.household_id, is_active=True).exists()
            and not GrantTransitionEvent.objects.filter(grant_kind="STAFF", grant_id=grant.pk,
                                                         created_at__gt=row.created_at).exists())


def _basis(snapshot, policy_sha, evidence):
    return {"questionnaire_id": str(snapshot.pk), "questionnaire_revision": snapshot.revision,
            "questionnaire_sha256": sha256(bytes(snapshot.ciphertext)).hexdigest(),
            "policy_sha256": policy_sha, "evidence": sorted(evidence, key=lambda row: row[0])}


def _basis_digest(basis, registry_digest):
    fields = ["private-contributor-reconciliation-v1", registry_digest, basis["questionnaire_id"],
              str(basis["questionnaire_revision"]), basis["questionnaire_sha256"], basis["policy_sha256"]]
    return sha256("|".join(fields + [value for row in basis["evidence"] for value in row]).encode("ascii")).hexdigest()


def _evidence_binding(row, review):
    return [str(row.pk), str(review.pk), row.grant_sha256, review.evidence_sha256]


def _included_possible(lines, profiles):
    # No missing report is silently replaced by zero; signed losses require
    # exact agreement rather than an ordering comparison. A human reviewer
    # must still explicitly attest inclusion and independent attribution.
    return bool(lines) and all(line["comparison"] == "REPORTED_TOTALS_MATCH" or
        (line["comparison"] == "PRIVATE_REPORTED_BELOW_HOUSEHOLD"
         and line["private_reported_cents"] is not None and line["private_reported_cents"] >= 0
         and not any(profile.get(line["group"], {}).get(line["field"], 0) < 0 for profile in profiles))
        for line in lines)


def _decision_projection(row):
    return {"id": str(row.pk), "outcome": row.outcome} if row else None


def _receipt(app, actor, digest):
    transitions = _restricted_client()
    if transitions is None:
        return SyntheticContributorReconciliation.objects.filter(application=app, basis_sha256=digest).first()
    values = transitions.private_contributor_reconciliation_read(actor_id=actor.pk,
                                                                  application_id=app.pk, basis_sha256=digest)
    if values is None:
        return None
    return _wire_record(SyntheticContributorReconciliation, frozenset({"id", "action_id", "reviewer_id",
        "reviewer_grant_id", "basis_sha256", "outcome"}), values)


def _comparison_context(**scope):
    user = scope["user"]
    app, grant = _review_case_context(**scope)
    result = {"status": "EVIDENCE_UNAVAILABLE", "reconciliation_required": True,
              "fictional_only": True, "contributor_count": 0, "questionnaire_revision": None,
              "lines": [], "basis_sha256": None, "decision": None, "can_include": False}
    unavailable = (result, app, grant, None, None, None, None)
    try:
        grants, registry, expires = _registry_for_case(app)
        expected = {item.grant_id for item in grants}
        identifiers = _current_evidence_ids(app, user)
        if not expected or expires <= timezone.now() or len(identifiers) != len(expected) or len(set(identifiers)) != len(identifiers):
            return unavailable
        snapshot = SyntheticQuestionnaireDraft.objects.get(application=app)
        answers, binding = _decode_snapshot(snapshot, app, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        household = answers["financial_profile"]
        if binding is None or binding.revision_id is None or type(household) is not dict:
            return unavailable
        seen, profiles, evidence = set(), [], []
        for identifier in identifiers:
            row, _, payload, _, receipt = _review_context(**scope, evidence_id=identifier)
            if (row.grant_id not in expected or row.grant_id in seen
                    or row.questionnaire_revision != snapshot.revision
                    or row.policy_sha256 != binding.revision_sha256):
                return unavailable
            seen.add(row.grant_id)
            profiles.append(payload["profile"])
            if receipt is None or receipt.outcome != "VERIFIED" or receipt.reviewer_id == row.actor_user_id:
                continue
            if _restricted_client() is None and not _review_authority_current(app, receipt):
                continue
            evidence.append(_evidence_binding(row, receipt))
        if seen != expected:
            return unavailable
    except (Http404, ContributorEvidenceError, QuestionnaireValidationError, KeyError,
            SyntheticQuestionnaireDraft.DoesNotExist):
        return unavailable
    result.update(contributor_count=len(profiles), questionnaire_revision=snapshot.revision,
                  status="REVIEW_REQUIRED" if len(evidence) != len(profiles) else "COMPARISON_ONLY")
    if len(evidence) != len(profiles):
        return unavailable
    basis = _basis(snapshot, binding.revision_sha256, evidence)
    digest = _basis_digest(basis, registry)
    prior = _receipt(app, user, digest)
    lines = _comparison_lines(household, profiles)
    result.update(lines=lines, basis_sha256=digest, decision=_decision_projection(prior),
                  can_include=_included_possible(lines, profiles))
    if prior:
        result["status"] = "DECIDED"
        result["reconciliation_required"] = _current_reconciliation_digest(app, user=user) is None
    return result, app, grant, basis, registry, expires, prior


@transaction.atomic
def read_private_contributor_reconciliation(**scope):
    """School-only comparison of the exact reviewed private evidence basis."""
    return _comparison_context(**scope)[0]


@transaction.atomic
def record_private_contributor_reconciliation(*, action_id, expected_digest, outcome, confirmed, **scope):
    result, app, grant, basis, registry, expires, prior = _comparison_context(**scope)
    if (type(action_id) is not UUID or not action_id.int or confirmed is not True
            or outcome not in ("INCLUDED", "NEEDS_CORRECTION") or basis is None):
        raise ContributorEvidenceError("contributor_reconciliation_invalid")
    if expected_digest != result["basis_sha256"]:
        raise ContributorEvidenceError("contributor_reconciliation_changed")
    if outcome == "INCLUDED" and not result["can_include"]:
        raise ContributorEvidenceError("contributor_reconciliation_unresolved")
    actor = scope["user"]
    row = SyntheticContributorReconciliation(application=app, reviewer=actor, reviewer_grant=grant,
        action_id=action_id, basis=basis, basis_sha256=expected_digest, registry_sha256=registry,
        expires_at=expires, outcome=outcome)
    if prior:
        if (prior.action_id, prior.reviewer_id, prior.reviewer_grant_id, prior.outcome) != (
                action_id, actor.pk, grant.pk, outcome):
            raise ContributorEvidenceError("contributor_reconciliation_conflict")
        return result
    transitions = _restricted_client()
    try:
        with transaction.atomic():
            if transitions is None:
                row._append()
            else:
                identity = transitions.private_contributor_reconciliation_append(actor_id=actor.pk,
                    application_id=app.pk, decision_id=row.pk, action_id=action_id, basis=basis,
                    basis_sha256=expected_digest, registry_sha256=registry, expires_at=expires, outcome=outcome)
                saved = _receipt(app, actor, expected_digest)
                if (identity != row.pk or saved is None or saved.pk != row.pk or saved.action_id != action_id
                        or saved.reviewer_id != actor.pk or saved.reviewer_grant_id != grant.pk
                        or saved.outcome != outcome or saved.basis_sha256 != expected_digest):
                    raise ContributorEvidenceError("contributor_reconciliation_unavailable")
    except IntegrityError:
        raise ContributorEvidenceError("contributor_reconciliation_conflict") from None
    return _comparison_context(**scope)[0]


def _local_current_basis(app, grants):
    snapshot = SyntheticQuestionnaireDraft.objects.filter(application=app).first()
    if snapshot is None:
        return None
    expected = {item.grant_id: item for item in grants}
    rows = SyntheticContributorEvidence.objects.filter(application=app)
    latest = rows.filter(grant_id=OuterRef("grant_id")).order_by("-revision").values("pk")[:1]
    current = list(rows.filter(pk=Subquery(latest)).select_related("actor_user"))
    if len(current) != len(expected) or {row.grant_id for row in current} != set(expected):
        return None
    evidence, policies = [], set()
    for row in current:
        configured = expected[row.grant_id]
        if (row.questionnaire_revision != snapshot.revision or row.grant_sha256 != _session_binding(configured)["binding"]
                or row.actor_user_id != configured.user_id or row.member_id != configured.member_id
                or not nonprivileged_family_account(row.actor_user)
                or HouseholdAccess.objects.filter(user_id=row.actor_user_id, household_id=app.household_id,
                                                 is_active=True).exists()):
            return None
        review = SyntheticContributorEvidenceReview.objects.filter(evidence=row, outcome="VERIFIED").first()
        if (review is None or review.evidence_sha256 != sha256(bytes(row.ciphertext)).hexdigest()
                or review.reviewer_id == row.actor_user_id or not _review_authority_current(app, review)):
            return None
        evidence.append(_evidence_binding(row, review))
        policies.add(row.policy_sha256)
    if len(policies) != 1:
        return None
    final = SyntheticFinalSubmission.objects.filter(application=app).first()
    if final is not None and (final.questionnaire_id != snapshot.pk or final.questionnaire_revision != snapshot.revision
            or bytes(final.questionnaire_ciphertext) != bytes(snapshot.ciphertext)
            or SyntheticAmendmentDecision.objects.filter(submission=final, outcome="APPROVED").exists()):
        return None
    return _basis(snapshot, policies.pop(), evidence)


def _current_reconciliation_digest(app, *, user=None):
    """Return only opaque current proof; never a contributor identity or amount."""
    if getattr(settings, "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE", False) is not True:
        return None
    try:
        grants, registry, expires = _registry_for_case(app)
    except Http404:
        return None
    if not grants or expires <= timezone.now():
        return None
    transitions = _restricted_client()
    if transitions is not None:
        if not getattr(user, "is_authenticated", False):
            return None
        result = transitions.private_contributor_reconciliation_current(actor_id=user.pk,
            application_id=app.pk, registry_sha256=registry)
        if result is None:
            return None
        if (type(result) is not dict or set(result) != {"basis_sha256"}
                or type(result["basis_sha256"]) is not str or not fullmatch(r"[0-9a-f]{64}", result["basis_sha256"])):
            raise ContributorEvidenceError("contributor_reconciliation_unavailable")
        return result["basis_sha256"]
    basis = _local_current_basis(app, grants)
    if basis is None:
        return None
    digest = _basis_digest(basis, registry)
    row = SyntheticContributorReconciliation.objects.filter(application=app, basis_sha256=digest,
        registry_sha256=registry, expires_at__gt=timezone.now(), outcome="INCLUDED").first()
    if row is None or row.basis != basis or row.expires_at != expires or not _review_authority_current(app, row):
        return None
    return digest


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
