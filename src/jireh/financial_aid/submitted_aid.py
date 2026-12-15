"""Scoped fictional assessments and atomic submitted student/bucket decisions."""
from dataclasses import replace
from functools import wraps
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest as hmac_digest
import json
import os
from pathlib import Path
from re import fullmatch
from types import SimpleNamespace
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import OuterRef, Q, Subquery
from django.http import Http404
from django.utils import timezone

from jireh.runtime.customer_financial_policy import (
    durable_scope_mode, financial_school_allowed, financial_scope_allowed, restrict_durable_financial_applications,
)
from jireh.schools.models import AcademicYear, HouseholdAccess, School, SchoolStaffAccess
from jireh.schools.workspace_contributor_exception import contributor_review_pending

from .annual_school_plan import FictionalAnnualSchoolPlan
from .geographic_context import GEOGRAPHIC_CONTEXT
from .information_request_storage import correspondence_holds_assessment
from .models import (
    AidApplication, AidApplicationStudent, FinancialDocument, FictionalSchoolPlanRevision, SyntheticAidPolicyRevision,
    SyntheticResidenceReview, SyntheticSchoolQuestionRevision, SyntheticSubmittedAssessment,
    SyntheticStudentAidDecision, SyntheticStudentAidDecisionAudit,
)
from .school_plan_revisions import school_plan_payload
from .submitted_aid_policy import (
    BUCKETS, PERMISSIONS, SubmittedAidError, SubmittedAidFixture, canonical, digest_value, evaluate_fixture,
    exact, fail, fixture_digest, fixture_from_json, fixture_json, household_cost_supported, integer, instant, policy_digest,
    project_questionnaire_policy, uuid_string, uuid_value, validate_policy, version,
    DETAILED_POLICY_SCHEMA, DETAILED_POLICY_SCHEMAS, GEOGRAPHIC_POLICY_SCHEMA,
    published_detailed_treatment, evaluate_published_detailed_fixture,
    needs_geographic_policy,
)
from .submission_contract import SubmissionContractError
from .synthetic_amendments import _effective as _read_effective
from .synthetic_final_submission import _locked_case, _read_snapshot, _reload_restricted, _restricted_client
from .questionnaire_validation import QuestionnaireValidationError
from .synthetic_questionnaire_storage import (
    _decode_snapshot, _guard, detailed_submission_basis, detailed_submission_enabled,
)


_PERMISSION_MODELS = {PERMISSIONS["configure"]: "syntheticaidpolicyrevision",
    PERMISSIONS["assess"]: "syntheticsubmittedassessment", PERMISSIONS["decide"]: "syntheticstudentaiddecision"}


def _effective(original, key, version=None):
    try:
        return _read_effective(original, key, version)
    except SubmissionContractError:
        fail("integrity_failed")


def _enabled():
    _restricted_client()
    if getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is not True:
        raise Http404()


def _retry_aborted_assessment(function):
    """Retry only a fully rolled-back PostgreSQL deadlock, with the same action.

    Cross-school staff can also verify another school's evidence. Their shared
    user and permission locks may deadlock despite each school's serialization.
    Never retry inside an enclosing transaction that could retain those locks.
    """
    @wraps(function)
    def wrapped(*args, **kwargs):
        enclosing_transaction = connection.in_atomic_block
        for attempt in range(3):
            try:
                return function(*args, **kwargs)
            except OperationalError as error:
                if getattr(error.__cause__, "sqlstate", None) != "40P01":
                    raise
                if enclosing_transaction:
                    raise  # The outer owner must roll back before any retry.
                if attempt == 2:
                    fail("concurrent_retry")
    return wrapped


def _key(key=None):
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None) if key is None else key
    _guard(key)
    return key


def _permission(user, codename, *, lock=False):
    if codename not in _PERMISSION_MODELS:
        return False
    rows = Permission.objects.filter(content_type__app_label="financial_aid",
        content_type__model=_PERMISSION_MODELS[codename], codename=codename)
    permission = (rows.select_for_update() if lock else rows).first()
    if permission is None:
        return False
    direct = user.user_permissions.through.objects.filter(user_id=user.pk, permission_id=permission.pk)
    if (direct.select_for_update(of=("self",)) if lock else direct).exists():
        return True
    members = user.groups.through.objects.filter(user_id=user.pk)
    groups = list((members.select_for_update(of=("self",)) if lock else members).values_list("group_id", flat=True))
    grants = Group.permissions.through.objects.filter(group_id__in=groups, permission_id=permission.pk)
    return (grants.select_for_update(of=("self",)) if lock else grants).exists()


def aid_authorized(user, school_id, permission):
    if not getattr(user, "is_authenticated", False):
        return False
    current = get_user_model().objects.filter(pk=user.pk, is_active=True, is_superuser=False).first()
    return bool(current and SchoolStaffAccess.objects.filter(user=current, school_id=school_id, school__is_active=True,
        is_active=True, role=SchoolStaffAccess.ROLE_AID_DIRECTOR).exists() and _permission(current, permission))


def _actor(user, school_id, permission=None):
    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied()
    transitions = _restricted_client()
    if transitions is not None and permission is not None:
        authority = {PERMISSIONS["configure"]: "CONFIGURE_POLICY", PERMISSIONS["assess"]: "ASSESS_SUBMITTED",
                     PERMISSIONS["decide"]: "DECIDE_STUDENT"}.get(permission)
        if authority is None or not transitions.lock_authority(
                actor_id=user.pk, school_id=school_id, authority=authority):
            raise PermissionDenied()
    school = School.objects.select_for_update().filter(pk=school_id, is_active=True).first()
    if school is None:
        raise Http404()
    grant = SchoolStaffAccess.objects.select_for_update(of=("self",)).filter(school=school, user_id=user.pk,
        is_active=True, role=SchoolStaffAccess.ROLE_AID_DIRECTOR).first()
    current = get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True, is_superuser=False).first()
    if grant is None or current is None or (permission is not None
            and not _permission(current, permission, lock=transitions is None)):
        raise PermissionDenied()
    return school, current, grant


def _year(school_id, year_id):
    if not financial_school_allowed(school_id, year_id):
        raise Http404()
    year = AcademicYear.objects.select_for_update().filter(pk=year_id, school_id=school_id).first()
    if year is None:
        raise Http404()
    return year


def _case(school_id, year_id, application_id):
    _year(school_id, year_id)
    app = AidApplication.objects.select_for_update(of=("self",)).select_related("school", "household", "academic_year").filter(
        pk=application_id, school_id=school_id, academic_year_id=year_id, household__school_id=school_id,
        household__is_active=True, status=AidApplication.STATUS_SUBMITTED).first()
    if app is None or not financial_scope_allowed(school_id, app.household_id, year_id):
        raise Http404()
    return app, _read_snapshot(app)


def _not_family(user, original):
    if original.actor_user_id == user.pk or HouseholdAccess.objects.filter(
            household_id=original.application.household_id, user_id=user.pk, is_active=True).exists():
        raise PermissionDenied()


def _residence_source_digest(original, state):
    proposal = state["source_proposal"]
    return proposal.review_digest if proposal is not None else original.review_digest


def _residence_fixture_document(state, document_id=None):
    from .synthetic_document_views import (
        RESIDENCE_FIXTURE_CATEGORY, RESIDENCE_FIXTURE_SHA256, RESIDENCE_FIXTURE_ZIP5,
    )

    context = state.get(GEOGRAPHIC_CONTEXT)
    if (state["withdrawn"] or context is None or context["source_version"] != state["version"]
            or context["residence"]["zip5"] != RESIDENCE_FIXTURE_ZIP5):
        return None
    return next((doc for doc in state["documents"]
                 if (document_id is None or doc["id"] == str(document_id))
                 and (doc["category"], doc["sha256"]) == (RESIDENCE_FIXTURE_CATEGORY, RESIDENCE_FIXTURE_SHA256)), None)


def _residence_review_held(app, *, user=None):
    from jireh.runtime.customer_contributor_sessions import independent_contributor_review_required

    return contributor_review_pending(app.pk) or independent_contributor_review_required(app, user=user)


def _residence_authenticator(key, row):
    # PostgreSQL can check relationships but cannot inspect the encrypted ZIP.
    # Authenticate the admission decision with the application-held key.
    binding = (
        str(row.pk), str(row.action_id), str(row.submission_id), str(row.amendment_id),
        row.source_version, row.source_digest, str(row.document_id), row.document_sha256,
        row.reviewer_id, str(row.reviewer_grant_id), row.evidence_method, row.effective_on.isoformat(),
    )
    return hmac_digest(key, b"jireh:synthetic-residence-review:v1\0" + canonical(binding), "sha256").hex()


def _restricted_residence_row(transitions, original, state, user):
    from jireh.runtime.restricted_transition_client import RestrictedTransitionUnavailable

    if not getattr(user, "is_authenticated", False):
        raise PermissionDenied()
    values = transitions.residence_review_read(actor_id=user.pk, submission_id=original.pk,
                                                source_version=state["version"])
    if values is None:
        return None
    fields = {field.attname: field for field in SyntheticResidenceReview._meta.concrete_fields}
    try:
        if type(values) is not dict or set(values) != set(fields):
            raise ValueError()
        decoded = {name: (field.target_field if field.is_relation else field).to_python(values[name])
                   for name, field in fields.items()}
        row = SyntheticResidenceReview(**decoded)
        amendment = state["decision"]
        if (row.submission_id != original.pk or row.source_version != state["version"]
                or row.amendment_id != (amendment.pk if amendment is not None else None)
                or row.created_at is None or row.updated_at is None
                or timezone.is_naive(row.created_at) or timezone.is_naive(row.updated_at)
                or row.updated_at < row.created_at):
            raise ValueError()
        return row
    except (ValidationError, TypeError, ValueError, AttributeError):
        raise RestrictedTransitionUnavailable("Restricted residence readback mismatch") from None


def _residence_review(original, state, key, *, user=None):
    from .synthetic_document_views import RESIDENCE_FIXTURE_EFFECTIVE_ON, RESIDENCE_FIXTURE_METHOD

    transitions = _restricted_client()
    if transitions is None:
        row = SyntheticResidenceReview.objects.filter(submission=original, source_version=state["version"]).first()
    else:
        row = _restricted_residence_row(transitions, original, state, user)
    if row is not None:
        document = _residence_fixture_document(state, row.document_id)
        amendment = state["decision"]
        if (document is None or row.document_sha256 != document["sha256"]
                or row.amendment_id != (amendment.pk if amendment is not None else None)
                or row.evidence_method != RESIDENCE_FIXTURE_METHOD or row.effective_on != RESIDENCE_FIXTURE_EFFECTIVE_ON
                or row.source_digest != _residence_source_digest(original, state)
                or fullmatch(r"[0-9a-f]{64}", row.evidence_authenticator) is None
                or not compare_digest(row.evidence_authenticator, _residence_authenticator(key, row))):
            fail("residence_review_integrity_failed")
    return row


def _residence_runtime_allowed(source_version):
    from jireh.runtime.restricted_admission import restricted_profile_requested

    if not restricted_profile_requested():
        return _geographic_award_runtime_allowed()
    # The journal admits only the current approved, non-withdrawn source.
    # Admission of residence evidence does not admit a corrected assessment or award.
    return type(source_version) is int and source_version >= 1 and _restricted_client() is not None


def _reviewable_residence_source(user, school_id, year_id, application_id, source_version, key):
    from .synthetic_document_views import synthetic_residence_document_allowed

    if not _residence_runtime_allowed(source_version):
        raise Http404()
    _enabled()
    _, reviewer, grant = _actor(user, school_id, PERMISSIONS["assess"])
    app, original = _case(school_id, year_id, application_id)
    if not synthetic_residence_document_allowed(school_id, app.household_id, year_id):
        raise Http404()
    _not_family(reviewer, original)
    integer(source_version, 1)
    if _residence_review_held(app, user=reviewer):
        fail("residence_review_held")
    state = _effective(original, _key(key))
    if state["withdrawn"] or source_version != state["version"]:
        fail("residence_source_changed")
    if state["source_proposal"] is not None and state["source_proposal"].collection.actor_user_id == reviewer.pk:
        raise PermissionDenied()
    return original, state, reviewer, grant


def _checked_residence_document(app, document):
    from .document_lifecycle import DocumentLifecycleError, _verified_document_content
    from .synthetic_document_views import PrivateDocumentStorageError, _backend

    stored = FinancialDocument.objects.select_for_update().filter(pk=document["id"], application=app,
        school_id=app.school_id, household_id=app.household_id, state=FinancialDocument.STATE_ACTIVE,
        category=document["category"], version=document["version"], sha256=document["sha256"],
        byte_count=document["byte_count"], object_key=document["object_key"]).first()
    if stored is None:
        fail("residence_document_required")
    try:
        data = _verified_document_content(_backend(), stored.object_key, stored.byte_count, stored.sha256)
    except (DocumentLifecycleError, PrivateDocumentStorageError, OSError):
        fail("residence_document_integrity_failed")
    return stored, data


@transaction.atomic
def read_submitted_residence_document(*, user, school_id, academic_year_id, application_id, source_version,
                                      document_id, key=None):
    """Return only the exact fictional document bound to the current source."""
    uuid_value(document_id)
    original, state, _, _ = _reviewable_residence_source(
        user, school_id, academic_year_id, application_id, source_version, key)
    document = _residence_fixture_document(state, document_id)
    if document is None:
        raise Http404()
    _, data = _checked_residence_document(original.application, document)
    return data


@_retry_aborted_assessment
@transaction.atomic
def record_submitted_residence_review(*, user, school_id, academic_year_id, application_id, action_id,
                                      source_version, source_digest, document_id, confirmed, key=None):
    """Record support from the fixed fictional residence document for one source revision."""
    from .synthetic_document_views import RESIDENCE_FIXTURE_EFFECTIVE_ON, RESIDENCE_FIXTURE_METHOD

    uuid_value(action_id)
    uuid_value(document_id)
    digest_value(source_digest)
    if confirmed is not True:
        fail("residence_review_held")
    original, state, reviewer, grant = _reviewable_residence_source(
        user, school_id, academic_year_id, application_id, source_version, key)
    key = _key(key)
    if not compare_digest(source_digest, _residence_source_digest(original, state)):
        fail("residence_source_changed")
    document = _residence_fixture_document(state, document_id)
    if document is None:
        fail("residence_document_required")
    prior = _residence_review(original, state, key, user=reviewer)
    if prior is not None:
        if (prior.action_id, prior.reviewer_id, prior.reviewer_grant_id, prior.document_id) != (
                action_id, reviewer.pk, grant.pk, document_id):
            fail("residence_review_conflict")
        if _restricted_client() is not None:
            _checked_residence_document(original.application, document)
        return prior
    stored, _ = _checked_residence_document(original.application, document)
    row = SyntheticResidenceReview(submission=original, amendment=state["decision"], document=stored,
        reviewer=reviewer, reviewer_grant=grant, source_version=source_version, source_digest=source_digest,
        document_sha256=stored.sha256, evidence_method=RESIDENCE_FIXTURE_METHOD,
        effective_on=RESIDENCE_FIXTURE_EFFECTIVE_ON, action_id=action_id)
    row.evidence_authenticator = _residence_authenticator(key, row)
    try:
        with transaction.atomic():
            transitions = _restricted_client()
            if transitions is None:
                row._append()
            else:
                # Uniqueness and constraints are enforced by the journal/DB,
                # not by raw HTTP-role queries against the private receipt table.
                row.full_clean(validate_unique=False, validate_constraints=False)
                identity = transitions.residence_review_append(review_id=row.pk, action_id=row.action_id,
                    actor_id=reviewer.pk, submission_id=original.pk, source_version=source_version,
                    document_id=stored.pk, source_digest=row.source_digest,
                    evidence_authenticator=row.evidence_authenticator)
                saved = _residence_review(original, state, key, user=reviewer)
                if (identity != row.pk or saved is None or any(
                        getattr(saved, field.attname) != getattr(row, field.attname)
                        for field in row._meta.concrete_fields if field.name not in {"created_at", "updated_at"})):
                    fail("residence_review_integrity_failed")
                row = saved
    except IntegrityError:
        if _restricted_client() is not None:
            fail("residence_review_conflict")
        if SyntheticResidenceReview.objects.filter(action_id=action_id).exists():
            fail("residence_review_conflict")
        raise
    return row


@transaction.atomic
def read_submitted_residence_review(*, user, school_id, academic_year_id, application_id, source_version, key=None):
    if not _residence_runtime_allowed(source_version):
        raise Http404()
    _, reviewer, _ = _actor(user, school_id, PERMISSIONS["assess"] if _restricted_client() is not None else None)
    app, original = _case(school_id, academic_year_id, application_id)
    _not_family(reviewer, original)
    if _residence_review_held(app, user=reviewer):
        raise Http404()
    key = _key(key)
    state = _effective(original, key, source_version)
    if _restricted_client() is not None:
        current = _effective(original, key)
        if current["withdrawn"] or current["version"] != source_version:
            raise Http404()
        state = current
    return _residence_review(original, state, key, user=reviewer)


def _policy_head(school_id, year_id):
    return SyntheticAidPolicyRevision.objects.select_related("plan").filter(
        school_id=school_id, academic_year_id=year_id).order_by("-revision").first()


def _validate_detailed_policy_scope(payload, school_id, year_id, *, writing=False):
    schema = payload.get("schema")
    if schema not in DETAILED_POLICY_SCHEMAS:
        return
    published_detailed_treatment(payload, school_id=school_id, academic_year_id=year_id)
    if writing:
        from jireh.runtime.restricted_admission import restricted_profile_available, restricted_profile_requested

        if (getattr(settings, "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE", False) is not True
                or (restricted_profile_requested() and not restricted_profile_available("customer"))):
            fail("detailed_policy_publication_held")
        if schema == GEOGRAPHIC_POLICY_SCHEMA:
            from .submitted_geographic_policy import published_geographic_basis

            if getattr(settings, "JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE", False) is not True:
                fail("geographic_policy_publication_held")
            terms, _, _ = published_geographic_basis(payload["geographic"], school_id=school_id, academic_year_id=year_id)
            year = AcademicYear.objects.get(pk=year_id, school_id=school_id)
            if (terms.effective_from < year.start_date
                    or terms.effective_until - timedelta(days=1) > year.end_date):
                fail("geographic_policy_period_invalid")


def _policy(row_id, school_id, year_id):
    uuid_value(row_id)
    row = SyntheticAidPolicyRevision.objects.select_related("plan").filter(pk=row_id, school_id=school_id,
        academic_year_id=year_id).first()
    if row is None:
        raise Http404()
    if not compare_digest(policy_digest(row.policy_payload), row.policy_sha256):
        fail("integrity_failed")
    _validate_detailed_policy_scope(row.policy_payload, school_id, year_id)
    return row


def _questionnaire_policy_for_revision(*, policy_id, school_id, year_id, expected_digest, member_ids):
    """Resolve an explicitly pinned fictional policy, never the latest revision.

    Internal only: caller must already authorize the application and members.
    This does not grant access or persist a collection-policy binding.
    """
    uuid_value(school_id)
    uuid_value(year_id)
    digest_value(expected_digest)
    row = _policy(policy_id, school_id, year_id)
    if not compare_digest(row.policy_sha256, expected_digest):
        fail("questionnaire_policy_binding_mismatch")
    policy, balance_date = project_questionnaire_policy(row.policy_payload, member_ids=member_ids)
    return replace(policy, revision_id=str(row.pk), revision_sha256=row.policy_sha256,
                   balance_date=balance_date.isoformat()), balance_date


def _latest(school_id, year_id, *, exclude_id=None):
    rows = SyntheticStudentAidDecision.objects.filter(submission__application__school_id=school_id,
        submission__application__academic_year_id=year_id)
    if exclude_id is not None:
        rows = rows.exclude(pk=exclude_id)
    latest = rows.filter(submission_id=OuterRef("submission_id"), selection_id=OuterRef("selection_id"),
        bucket=OuterRef("bucket")).order_by("-revision").values("pk")[:1]
    return rows.filter(pk=Subquery(latest)).select_related("submission__application", "assessment__policy", "audit")


def _budget(school_id, year_id):
    return sum(row.amount_cents for row in _latest(school_id, year_id))


def _require_audits(school_id, year_id, *, except_decision=None):
    rows = SyntheticStudentAidDecision.objects.filter(submission__application__school_id=school_id,
        submission__application__academic_year_id=year_id, audit__isnull=True)
    if except_decision is not None:
        rows = rows.exclude(pk=except_decision)
    if rows.exists():
        fail("audit_required")


def _registry_fixture(fixture_id, *, original, state, policy, revision):
    uuid_value(fixture_id)
    if durable_scope_mode():
        from .durable_geographic_admission import admitted_assessment_fixture

        return admitted_assessment_fixture(original, state, policy, fixture_id, revision)
    registry = getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES", None)
    if type(registry) is not dict:
        fail("fixture_unavailable")
    fixture = registry.get(fixture_id)
    if type(fixture) is not SubmittedAidFixture or fixture.fixture_id != fixture_id:
        fail("fixture_unavailable")
    return fixture


def _catalog():
    return json.loads((Path(__file__).resolve().parents[3] / "docs" / "questionnaire_v1_field_catalog.json").read_text(encoding="utf-8"))


def _scope(original):
    app = original.application
    return f"{app.school_id}:{app.academic_year_id}:{app.household_id}:{app.pk}:{original.pk}"


def _assessment_aad(row):
    return (f"jireh:submitted-aid:assessment:v1:{_scope(row.submission)}:{row.pk}:{row.action_id}:"
        f"{row.source_version}:{row.source_decision_id}:{row.policy_id}:{row.plan_id}:{row.actor_user_id}:{row.actor_grant_id}:"
        f"{row.fixture_id}:{row.fixture_revision}:{row.assessed_at.isoformat()}:{row.valid_until.isoformat()}").encode("ascii")


def _reason_aad(row):
    return (f"jireh:submitted-aid:decision-reason:v1:{_scope(row.submission)}:{row.pk}:{row.action_id}:"
        f"{row.assessment_id}:{row.selection_id}:{row.bucket}:{row.revision}:{row.supersedes_id}:"
        f"{row.amount_cents}:{row.actor_user_id}:{row.actor_grant_id}").encode("ascii")


def _encrypt(plain, key, aad):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, plain, aad)


def _decrypt(ciphertext, key, aad, maximum):
    data = bytes(ciphertext)
    if not 28 < len(data) <= maximum:
        fail("integrity_failed")
    try:
        return AESGCM(key).decrypt(data[:12], data[12:], aad)
    except InvalidTag:
        fail("integrity_failed")


def _reason(value):
    if type(value) is not str or not value.strip() or len(value) > 4096:
        fail("reason_invalid")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        fail("reason_invalid")
    if len(encoded) > 16384:
        fail("reason_invalid")
    return encoded


def _read_reason(row, key):
    try:
        value = _decrypt(row.reason_ciphertext, key, _reason_aad(row), 16412).decode("utf-8")
    except UnicodeError:
        fail("integrity_failed")
    _reason(value)
    return value


def _fixture_binding(fixture, row, original):
    app = original.application
    expected = (row.fixture_id, row.fixture_revision, app.school_id, app.academic_year_id, app.household_id, app.pk,
        original.pk, row.source_version, row.policy_id, row.plan_id)
    actual = (fixture.fixture_id, fixture.fixture_revision, fixture.school_id, fixture.academic_year_id,
        fixture.household_id, fixture.application_id, fixture.submission_id, fixture.source_version, fixture.policy_id, fixture.plan_id)
    if actual != expected:
        fail("fixture_scope_mismatch")


def _verifier_uses(fixture):
    buckets = []
    for student in sorted(fixture.students, key=lambda item: str(item.selection_id)):
        rows = {item.bucket: item for item in student.buckets}
        for bucket in BUCKETS:
            evidence = rows[bucket]
            if evidence.state in ("ready", "ineligible"):
                buckets.append((str(student.selection_id), bucket, evidence.verified_by_user_id))
    return fixture.context_verified_by_user_id, buckets


def _capture_verifier_bindings(fixture, original, *, accepted_at=None):
    context_user, buckets = _verifier_uses(fixture)
    users = sorted({context_user, *(user_id for _, _, user_id in buckets)})
    captured = {}
    for user_id in users:
        user = get_user_model().objects.filter(pk=user_id).first()
        if user is None:
            fail("verifier_invalid")
        try:
            _, user, grant = _actor(user, original.application.school_id, PERMISSIONS["assess"])
            _not_family(user, original)
        except (PermissionDenied, Http404):
            raise SubmittedAidError("submitted_aid_verifier_invalid") from None
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model=_PERMISSION_MODELS[PERMISSIONS["assess"]], codename=PERMISSIONS["assess"])
        captured[user_id] = {"user_id": user_id, "school_id": str(original.application.school_id),
            "grant_id": str(grant.pk), "role": SchoolStaffAccess.ROLE_AID_DIRECTOR,
            "permission_id": permission.pk, "permission": PERMISSIONS["assess"]}
    accepted_at = timezone.now() if accepted_at is None else instant(accepted_at)
    return {"schema": "synthetic-aid-verifier-bindings-v1", "accepted_at": accepted_at.isoformat(),
        "context": captured[context_user], "buckets": [{"selection_id": selection_id, "bucket": bucket, **captured[user_id]}
            for selection_id, bucket, user_id in buckets]}


def _validate_verifier_bindings(proof, fixture, row, *, current=False):
    exact(proof, ("schema", "accepted_at", "context", "buckets"))
    if proof["schema"] != "synthetic-aid-verifier-bindings-v1" or type(proof["accepted_at"]) is not str:
        fail("integrity_failed")
    try:
        accepted_at = instant(datetime.fromisoformat(proof["accepted_at"]))
    except ValueError:
        fail("integrity_failed")
    if (accepted_at.isoformat() != proof["accepted_at"] or accepted_at < row.assessed_at
            or accepted_at > (row.created_at or timezone.now())):
        fail("integrity_failed")
    context_user, uses = _verifier_uses(fixture)
    if type(proof["buckets"]) is not list or len(proof["buckets"]) != len(uses):
        fail("integrity_failed")

    def check(binding, expected_user, extra=()):
        exact(binding, ("user_id", "school_id", "grant_id", "role", "permission_id", "permission", *extra))
        integer(binding["user_id"], 1)
        integer(binding["permission_id"], 1)
        uuid_string(binding["grant_id"])
        if (binding["user_id"] != expected_user or binding["user_id"] == row.submission.actor_user_id
                or binding["school_id"] != str(row.submission.application.school_id)
                or binding["role"] != SchoolStaffAccess.ROLE_AID_DIRECTOR
                or binding["permission"] != PERMISSIONS["assess"]):
            fail("integrity_failed")

    check(proof["context"], context_user)
    for binding, (selection_id, bucket, user_id) in zip(proof["buckets"], uses):
        check(binding, user_id, ("selection_id", "bucket"))
        if binding["selection_id"] != selection_id or binding["bucket"] != bucket:
            fail("integrity_failed")
    if current and canonical(_capture_verifier_bindings(fixture, row.submission, accepted_at=accepted_at)) != canonical(proof):
        fail("verifier_invalid")


def _assessment_plaintext(row, key):
    digest_value(row.evidence_sha256)
    if not compare_digest(sha256(bytes(row.evidence_ciphertext)).hexdigest(), row.evidence_sha256):
        fail("integrity_failed")
    try:
        data = json.loads(_decrypt(row.evidence_ciphertext, key, _assessment_aad(row), 262172))
    except (ValueError, UnicodeError):
        fail("integrity_failed")
    exact(data, ("schema", "fixture", "fixture_digest", "verifier_bindings", "result", "derived"))
    if data["schema"] != "synthetic-submitted-assessment-evidence-v1":
        fail("integrity_failed")
    return data


def _detailed_award_enabled(app):
    return (detailed_submission_enabled(app)
            and getattr(settings, "JIREH_SYNTHETIC_DETAILED_AWARD_ACCEPTANCE", False) is True)


def _geographic_policy_admission(original, source, policy, key, at, *, user=None):
    from .submitted_geographic_policy import reference_tax_treatment_selected, select_geographic_allowance

    app = original.application
    restricted_reference = (type(source["version"]) is int and source["version"] >= 1
        and not source["withdrawn"] and reference_tax_treatment_selected(policy.policy_payload))
    if (not detailed_submission_enabled(app, allow_restricted=restricted_reference)
            or getattr(settings, "JIREH_SYNTHETIC_GEOGRAPHIC_POLICY_ACCEPTANCE", False) is not True):
        fail("geographic_policy_assessment_held")
    context = source.get(GEOGRAPHIC_CONTEXT)
    if context is None or context["residence"]["zip5"] is None:
        fail("geographic_residence_required")
    binding = context["policy"]
    if ((binding["id"], binding["revision"], binding["sha256"]) !=
            (str(policy.pk), policy.revision, policy.policy_sha256) or policy.plan_id != original.plan_id):
        fail("geographic_policy_source_mismatch")
    if context["residence"]["hud_reference"] is None:
        fail("geographic_hud_dataset_mismatch")
    if _residence_review_held(app, user=user):
        fail("geographic_residence_review_required")
    proof = _residence_review(original, source, key, user=user)
    if proof is None or proof.effective_on > at.date():
        fail("geographic_residence_review_required")
    return select_geographic_allowance(policy.policy_payload["geographic"], school_id=app.school_id,
        academic_year_id=app.academic_year_id, context=context, on=at.date())


def _require_legacy_geographic_tax_basis(original, source, key):
    """Do not replace typed tax review with the older generic sample PDF.

    Typed tax forms have an independent receipt workflow. Until a published
    policy explicitly establishes monetary treatment, neither a matching
    receipt nor a generic document can authorize their use in a calculation.
    Inspect original evidence as well as the effective correction so removal
    of a typed document cannot silently restore the legacy path.
    """
    from .synthetic_tax_wage_documents import CATEGORY, tax_review_configured_for

    app = original.application
    if (tax_review_configured_for(app.school_id, app.academic_year_id, app.pk)
            or any(row["category"] == CATEGORY for row in source["documents"])
            or (source["version"] != 1 and any(row["category"] == CATEGORY
                for row in _effective(original, key, 1)["documents"]))):
        fail("geographic_typed_tax_treatment_required")


@transaction.atomic
def prepare_submitted_geographic_tax_basis(*, user, school_id, academic_year_id, application_id,
                                            source_version, policy_id, receipt_id):
    """Derive the explicit reference-year basis; no assessment or award is recorded."""
    return _prepare_submitted_geographic_tax_basis(user=user, school_id=school_id,
        academic_year_id=academic_year_id, application_id=application_id, source_version=source_version,
        policy_id=policy_id, receipt_id=receipt_id, pending_audit_decision=None)


def _prepare_submitted_geographic_tax_basis(*, user, school_id, academic_year_id, application_id,
                                             source_version, policy_id, receipt_id, pending_audit_decision):
    from .submitted_geographic_policy import build_reference_tax_monetary_basis, reference_tax_treatment_selected
    from .synthetic_tax_wage_receipts import _read_current_geographic_tax_evidence
    from .tax_wage_reconciliation import TaxWageReconciliationError

    try:
        reviewed = _read_current_geographic_tax_evidence(user=user, school_id=school_id,
            academic_year_id=academic_year_id, application_id=application_id, source_version=source_version,
            receipt_id=receipt_id, expected_policy_id=policy_id, pending_audit_decision=pending_audit_decision)
    except TaxWageReconciliationError:
        fail("geographic_reference_tax_evidence_unavailable")
    _, original = _case(school_id, academic_year_id, application_id)
    policy = _policy(policy_id, school_id, academic_year_id)
    if not reference_tax_treatment_selected(policy.policy_payload):
        fail("geographic_typed_tax_treatment_required")
    state = _effective(original, _key())
    if (original.pk != reviewed.binding.scope.submission_id or state["withdrawn"]
            or state["version"] != source_version):
        fail("source_changed")
    return build_reference_tax_monetary_basis(payload=policy.policy_payload, evidence=state, reviewed=reviewed)


def _require_current_geographic_tax_basis(*, user, original, source, policy, key, basis, at,
                                         pending_audit_decision=None):
    from .submitted_geographic_policy import ReviewedGeographicMonetaryBasis, ReferenceTaxReview
    from .submitted_geographic_policy import reference_tax_treatment_selected

    if not reference_tax_treatment_selected(policy.policy_payload):
        _require_legacy_geographic_tax_basis(original, source, key)
        return
    if (type(basis) is not ReviewedGeographicMonetaryBasis
            or type(basis.reference_tax_review) is not ReferenceTaxReview or user is None):
        fail("geographic_typed_tax_treatment_required")
    app = original.application
    actual = _prepare_submitted_geographic_tax_basis(user=user, school_id=app.school_id,
        academic_year_id=app.academic_year_id, application_id=app.pk, source_version=source["version"],
        policy_id=policy.pk, receipt_id=basis.reference_tax_review.receipt_id,
        pending_audit_decision=pending_audit_decision)
    if actual != basis or actual.reference_tax_review.reviewed_at > at:
        fail("geographic_reference_tax_binding_mismatch")


def preview_submitted_geographic_need(*, user, school_id, academic_year_id, application_id,
                                     expected_source_version, policy_id, fixture_id, expected_fixture_revision,
                                     expected_fixture_digest, monetary_basis, key=None):
    """Internal fictional preview only; no route, persistence or award authority."""
    return _preview_submitted_geographic_candidate(
        user=user, school_id=school_id, academic_year_id=academic_year_id, application_id=application_id,
        expected_source_version=expected_source_version, policy_id=policy_id, fixture_id=fixture_id,
        expected_fixture_revision=expected_fixture_revision, expected_fixture_digest=expected_fixture_digest,
        monetary_basis=monetary_basis, assessment=False, key=key)


def preview_submitted_geographic_assessment(*, user, school_id, academic_year_id, application_id,
                                            expected_source_version, policy_id, fixture_id, expected_fixture_revision,
                                            expected_fixture_digest, monetary_basis, key=None):
    """Internal five-category candidate; never persists a recommendation or decision."""
    return _preview_submitted_geographic_candidate(
        user=user, school_id=school_id, academic_year_id=academic_year_id, application_id=application_id,
        expected_source_version=expected_source_version, policy_id=policy_id, fixture_id=fixture_id,
        expected_fixture_revision=expected_fixture_revision, expected_fixture_digest=expected_fixture_digest,
        monetary_basis=monetary_basis, assessment=True, key=key)


@transaction.atomic
def _preview_submitted_geographic_candidate(*, user, school_id, academic_year_id, application_id,
                                            expected_source_version, policy_id, fixture_id, expected_fixture_revision,
                                            expected_fixture_digest, monetary_basis, assessment, key):
    from jireh.runtime.restricted_admission import restricted_profile_requested
    from .submitted_aid_policy import evaluate_geographic_assessment_candidate
    from .submitted_geographic_policy import evaluate_geographic_monetary_candidate, reference_tax_treatment_selected

    _enabled()
    _, current, _ = _actor(user, school_id, PERMISSIONS["assess"])
    app, original = _case(school_id, academic_year_id, application_id)
    _not_family(current, original)
    _require_audits(school_id, academic_year_id)
    key = _key(key)
    integer(expected_source_version, 1)
    integer(expected_fixture_revision, 1)
    digest_value(expected_fixture_digest)
    policy = _policy(policy_id, school_id, academic_year_id)
    state = _effective(original, key)
    head = _policy_head(school_id, academic_year_id)
    if (state["withdrawn"] or state["version"] != expected_source_version
            or head is None or head.pk != policy.pk or policy.policy_payload["schema"] != GEOGRAPHIC_POLICY_SCHEMA):
        fail("source_changed")
    if restricted_profile_requested() and not reference_tax_treatment_selected(policy.policy_payload):
        # Restricted preview requires the current approved source verified
        # against both scoped journals and a published reference-tax treatment.
        raise Http404()
    at = timezone.now()
    _require_current_geographic_tax_basis(user=current, original=original, source=state,
        policy=policy, key=key, basis=monetary_basis, at=at)
    fixture = _registry_fixture(fixture_id, original=original, state=state, policy=policy,
                                revision=expected_fixture_revision)
    _fixture_binding(fixture, SimpleNamespace(fixture_id=fixture_id, fixture_revision=expected_fixture_revision,
        source_version=expected_source_version, policy_id=policy.pk, plan_id=original.plan_id), original)
    _geographic_policy_admission(original, state, policy, key, at, user=current)
    residence = _residence_review(original, state, key, user=current)
    if residence is None:
        fail("geographic_residence_review_required")
    inputs = dict(payload=policy.policy_payload, fixture=fixture, evidence=state,
        plan=policy.plan.as_plan(), basis=monetary_basis, residence_review_sha256=residence.evidence_authenticator,
        expected_fixture_sha256=expected_fixture_digest, expected_policy_sha256=policy.policy_sha256, at=at)
    result = (evaluate_geographic_assessment_candidate(**inputs, catalog=_catalog()) if assessment
              else evaluate_geographic_monetary_candidate(**inputs))
    _capture_verifier_bindings(fixture, original)
    return result


def _require_geographic_persistence(original, policy):
    from jireh.runtime.restricted_admission import restricted_profile_requested
    from .submitted_geographic_policy import reference_tax_treatment_selected
    from .synthetic_tax_wage_documents import tax_review_configured_for

    if restricted_profile_requested():
        app = original.application
        if (_restricted_client() is None or not reference_tax_treatment_selected(policy.policy_payload)
                or not tax_review_configured_for(app.school_id, app.academic_year_id, app.pk)):
            raise Http404()
        return
    if getattr(settings, "JIREH_SYNTHETIC_GEOGRAPHIC_ASSESSMENT_ACCEPTANCE", False) is not True:
        fail("geographic_assessment_persistence_held")


def _evaluate_bound_assessment(*, policy, fixture, source, original, key, at, writing=False,
                               geographic_basis=None, geographic_review=None, actor=None, pending_audit_decision=None):
    payload = policy.policy_payload
    if payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA:
        from .submitted_aid_policy import evaluate_geographic_assessment_candidate, replay_geographic_assessment_candidate

        if (geographic_basis is None) == (geographic_review is None):
            fail("geographic_financial_evidence_required")
        if writing:
            from .submitted_geographic_policy import geographic_monetary_basis_from_payload
            from .submitted_geographic_policy import reference_tax_treatment_selected

            _require_geographic_persistence(original, policy)
            current_basis = geographic_basis
            if geographic_review is not None and reference_tax_treatment_selected(payload):
                current_basis = geographic_monetary_basis_from_payload(geographic_review["basis"],
                    payload=payload, fixture=fixture, evidence=source)
            _require_current_geographic_tax_basis(user=actor, original=original, source=source,
                policy=policy, key=key, basis=current_basis, at=at,
                pending_audit_decision=pending_audit_decision)
            _geographic_policy_admission(original, source, policy, key, at, user=actor)
        if not writing and _restricted_client() is not None:
            # Historical replay uses the immutable residence binding sealed by
            # the application. The live journal intentionally rejects old sources.
            if type(geographic_review) is not dict:
                fail("integrity_failed")
            residence_digest = geographic_review.get("residence_review_sha256")
            digest_value(residence_digest)
        else:
            proof = _residence_review(original, source, key, user=actor)
            if proof is None or proof.created_at > at or proof.effective_on > at.date():
                fail("geographic_residence_review_required")
            residence_digest = proof.evidence_authenticator
        inputs = dict(payload=payload, fixture=fixture, evidence=source, plan=policy.plan.as_plan(),
            residence_review_sha256=residence_digest, expected_fixture_sha256=fixture_digest(fixture),
            expected_policy_sha256=policy.policy_sha256, at=at, catalog=_catalog())
        candidate = (evaluate_geographic_assessment_candidate(**inputs, basis=geographic_basis)
                     if geographic_review is None else
                     replay_geographic_assessment_candidate(**inputs, review=geographic_review))
        # Persist a distinct result schema. The nonpersistent preview cannot be
        # inserted as a submitted record or used for an award.
        return candidate.result | {"schema": "synthetic-submitted-assessment-v4"}, candidate.valid_until, candidate.derived
    if geographic_basis is not None or geographic_review is not None:
        fail("geographic_policy_required")
    if payload["schema"] != DETAILED_POLICY_SCHEMA:
        if writing and "financial_profile" in source["answers"]:
            fail("detailed_policy_source_mismatch")
        return evaluate_fixture(payload=payload, fixture=fixture, evidence=source,
                                plan=policy.plan.as_plan(), at=at, catalog=_catalog())
    app = original.application
    if writing and not _detailed_award_enabled(app):
        fail("detailed_policy_assessment_held")
    frozen = SimpleNamespace(revision=original.questionnaire_revision,
                             ciphertext=original.questionnaire_ciphertext)
    try:
        original_answers, binding = _decode_snapshot(frozen, app, key)
        if "financial_profile" not in original_answers or "financial_profile" not in source["answers"]:
            fail("detailed_policy_assessment_held")
        pinned = detailed_submission_basis(
            app, source["answers"], binding,
            [row["household_student_id"] for row in source["children"]],
            historical_plan_id=original.plan_id)
        if (pinned is None or pinned.pk != policy.pk or pinned.policy_sha256 != policy.policy_sha256
                or binding.member_ids != fixture.authorized_member_ids):
            fail("detailed_policy_source_mismatch")
    except (QuestionnaireValidationError, KeyError, TypeError):
        fail("detailed_policy_source_mismatch")
    return evaluate_published_detailed_fixture(payload=payload, fixture=fixture, evidence=source,
                                              plan=policy.plan.as_plan(), at=at, catalog=_catalog())


def _assessment_evidence(row, key, *, configured=False, pending_audit_decision=None):
    data = _assessment_plaintext(row, key)
    fixture = fixture_from_json(data["fixture"])
    digest_value(data["fixture_digest"])
    if not compare_digest(fixture_digest(fixture), data["fixture_digest"]):
        fail("integrity_failed")
    original = row.submission
    _fixture_binding(fixture, row, original)
    policy = _policy(row.policy_id, original.application.school_id, original.application.academic_year_id)
    if original.plan_id != row.plan_id or policy.plan_id != row.plan_id:
        fail("plan_mismatch")
    source = _effective(original, key, row.source_version)
    if source["withdrawn"] or (source["decision"].pk if source["decision"] else None) != row.source_decision_id:
        fail("source_changed")
    if configured and fixture_json(_registry_fixture(row.fixture_id, original=original, state=source,
            policy=policy, revision=row.fixture_revision)) != data["fixture"]:
        fail("fixture_changed")
    if row.assessed_at < (source["decision"].created_at if source["decision"] else original.created_at):
        fail("time_invalid")
    if type(data["derived"]) is not dict:
        fail("integrity_failed")
    result, valid_until, derived = _evaluate_bound_assessment(
        policy=policy, fixture=fixture, source=source, original=original, key=key,
        at=row.assessed_at, writing=configured, geographic_review=data["derived"].get("geographic_review"),
        actor=row.actor_user if configured else None, pending_audit_decision=pending_audit_decision)
    if (canonical(result) != canonical(row.result_payload) or canonical(result) != canonical(data["result"])
            or canonical(derived) != canonical(data["derived"]) or row.valid_until != valid_until):
        fail("integrity_failed")
    _validate_verifier_bindings(data["verifier_bindings"], fixture, row, current=configured)
    return result


def _is_current(row, state, head, at):
    latest_id = SyntheticSubmittedAssessment.objects.filter(submission_id=row.submission_id).order_by(
        "-created_at", "-pk").values_list("pk", flat=True).first()
    return (not state["withdrawn"] and row.source_version == state["version"] and head is not None
            and row.policy_id == head.pk and row.valid_until > at and row.pk == latest_id)


def _assessment(row_id, original):
    uuid_value(row_id)
    row = SyntheticSubmittedAssessment.objects.select_related("submission__application", "policy__plan").filter(
        pk=row_id, submission=original).first()
    if row is None:
        raise Http404()
    return row


def _model_hook(function):
    @wraps(function)
    def checked(row):
        try:
            with transaction.atomic():
                _enabled()
                uuid_value(row.action_id)
                return function(row)
        except (ValueError, TypeError, KeyError, PermissionDenied, Http404) as exc:
            raise ValidationError("Submitted aid record is invalid or unauthorized.") from None
    return checked


@_model_hook
def validate_school_question_record(row):
    _, _, grant = _actor(get_user_model().objects.get(pk=row.created_by_id), row.school_id, PERMISSIONS["configure"])
    _year(row.school_id, row.academic_year_id)
    if grant.pk != row.actor_grant_id:
        fail("authority_changed")
    integer(row.revision, 1, 2147483647)
    row.as_definitions()
    head = _school_question_revisions(row.school_id, row.academic_year_id).first()
    if row.revision != (head.revision + 1 if head else 1):
        fail("revision_changed")


@_model_hook
def validate_policy_record(row):
    school, user, grant = _actor(get_user_model().objects.get(pk=row.created_by_id), row.school_id, PERMISSIONS["configure"])
    _year(school.pk, row.academic_year_id)
    _require_audits(school.pk, row.academic_year_id)
    if grant.pk != row.actor_grant_id:
        fail("authority_changed")
    plan = FictionalSchoolPlanRevision.objects.filter(pk=row.plan_id, school=school, academic_year_id=row.academic_year_id).first()
    if plan is None:
        fail("plan_mismatch")
    version(row.version)
    integer(row.revision, 1)
    if not compare_digest(policy_digest(row.policy_payload), row.policy_sha256):
        fail("integrity_failed")
    _validate_detailed_policy_scope(row.policy_payload, row.school_id, row.academic_year_id, writing=True)
    head = _policy_head(school.pk, row.academic_year_id)
    if row.revision != (head.revision + 1 if head else 1):
        fail("revision_changed")
    if head is None:
        latest_plan = _school_plans(school.pk, row.academic_year_id).first()
        if latest_plan is None or latest_plan.pk != row.plan_id:
            fail("plan_changed")
    if plan.as_plan().annual_aid_budget_cents < _budget(school.pk, row.academic_year_id):
        fail("budget_exceeded")


@_model_hook
def validate_assessment_record(row):
    original = row.submission
    app = original.application
    _, user, grant = _actor(get_user_model().objects.get(pk=row.actor_user_id), app.school_id, PERMISSIONS["assess"])
    _, original = _case(app.school_id, app.academic_year_id, app.pk)
    _require_audits(app.school_id, app.academic_year_id)
    _not_family(user, original)
    if grant.pk != row.actor_grant_id:
        fail("authority_changed")
    instant(row.assessed_at)
    instant(row.valid_until)
    if row.assessed_at > timezone.now() or row.valid_until <= row.assessed_at:
        fail("time_invalid")
    latest = SyntheticSubmittedAssessment.objects.filter(submission_id=original.pk).order_by("-created_at", "-pk").first()
    if latest is not None and (row.created_at or timezone.now(), row.pk) <= (latest.created_at, latest.pk):
        fail("assessment_order_invalid")
    key = _key()
    state = _effective(original, key)
    head = _policy_head(app.school_id, app.academic_year_id)
    if state["withdrawn"] or row.source_version != state["version"] or head is None or row.policy_id != head.pk:
        fail("source_changed")
    _assessment_evidence(row, key, configured=True)


def _geographic_award_mode_enabled():
    return durable_scope_mode() or getattr(settings, "JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE", False) is True


def _geographic_award_runtime_allowed():
    from jireh.runtime.restricted_admission import restricted_profile_requested

    if restricted_profile_requested():
        return (_geographic_award_mode_enabled() and _restricted_client() is not None)
    return _restricted_client() is None


def _require_geographic_award_runtime(assessment=None):
    from jireh.runtime.restricted_admission import restricted_profile_requested
    from .submitted_geographic_policy import reference_tax_treatment_selected

    if not _geographic_award_runtime_allowed():
        raise Http404()
    if restricted_profile_requested():
        try:
            admitted = (assessment is not None and type(assessment.source_version) is int
                        and assessment.source_version >= 1
                        and reference_tax_treatment_selected(assessment.policy.policy_payload))
        except (KeyError, TypeError, AttributeError):
            admitted = False
        if not admitted:
            raise Http404()


def _require_current_geographic_award(assessment, source, key, at, *, pending_audit_decision=None):
    """New commitments require current authority, not only historical replay."""
    _require_geographic_award_runtime(assessment)
    if not _geographic_award_mode_enabled():
        fail("geographic_award_integration_held")
    _require_geographic_persistence(assessment.submission, assessment.policy)
    from .submitted_geographic_policy import reference_tax_treatment_selected

    original = assessment.submission
    if not reference_tax_treatment_selected(assessment.policy.policy_payload):
        _require_legacy_geographic_tax_basis(original, source, key)
    # The decision actor has already been independently authorized. Revalidate
    # the immutable assessment's own assessor and review binding; never accept
    # a replacement tax receipt from a decision form.
    assessor = None
    if _restricted_client() is not None:
        _, assessor, assessment_grant = _actor(assessment.actor_user,
            original.application.school_id, PERMISSIONS["assess"])
        _not_family(assessor, original)
        if assessment_grant.pk != assessment.actor_grant_id:
            fail("verifier_invalid")
    _geographic_policy_admission(original, source, assessment.policy, key, at, user=assessor)
    proof = _residence_review(original, source, key, user=assessor)
    if proof is None:
        fail("geographic_residence_review_required")
    try:
        _, reviewer, grant = _actor(get_user_model().objects.get(pk=proof.reviewer_id),
            original.application.school_id, PERMISSIONS["assess"])
        _not_family(reviewer, original)
        if grant.pk != proof.reviewer_grant_id:
            fail("verifier_invalid")
    except (PermissionDenied, Http404, get_user_model().DoesNotExist):
        fail("verifier_invalid")
    _assessment_evidence(assessment, key, configured=True, pending_audit_decision=pending_audit_decision)


def _decision_checks(row, key):
    original = row.submission
    app = original.application
    _require_audits(app.school_id, app.academic_year_id, except_decision=row.pk)
    assessment = _assessment(row.assessment_id, original)
    geographic = assessment.policy.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA
    if geographic:
        _require_geographic_award_runtime(assessment)
    result = _assessment_evidence(assessment, key)
    state = _effective(original, key)
    head = _policy_head(app.school_id, app.academic_year_id)
    latest = list(_latest(app.school_id, app.academic_year_id, exclude_id=row.pk))
    same_slot = [item for item in latest if (item.submission_id, item.selection_id, item.bucket) ==
                 (row.submission_id, row.selection_id, row.bucket)]
    prior = same_slot[0] if same_slot else None
    if row.bucket not in BUCKETS or type(row.bucket) is not str:
        fail("bucket_invalid")
    integer(row.amount_cents)
    integer(row.revision, 1)
    if (row.revision != (prior.revision + 1 if prior else 1)
            or row.supersedes_id != (prior.pk if prior else None)):
        fail("revision_changed")
    from .award_response_interlock import require_disposable_successor

    require_disposable_successor(row, prior)
    selection = AidApplicationStudent.objects.filter(pk=row.selection_id, application_id=app.pk).first()
    if selection is None or str(selection.pk) not in original.selection_ids:
        fail("selection_mismatch")
    student = next((item for item in result["students"] if item["selection_id"] == str(selection.pk)), None)
    if student is None:
        fail("selection_mismatch")
    current = _is_current(assessment, state, head, timezone.now()) and result["ready"]
    policy = assessment.policy.policy_payload
    release = (row.amount_cents == 0 and prior is not None and prior.amount_cents > 0 and prior.assessment_id == assessment.pk
        and policy["adjustments"]["allow_zero_release_from_historical_assessment"] is True)
    if not current and not release:
        fail("assessment_not_current")
    if policy["schema"] == DETAILED_POLICY_SCHEMA and not release and not _detailed_award_enabled(app):
        fail("detailed_policy_assessment_held")
    if geographic and not release:
        # The model and audit hooks validate the same atomic decision. Only
        # this exact pending row may lack its audit while being paired.
        _require_current_geographic_award(assessment, state, key, timezone.now(),
                                          pending_audit_decision=row.pk)
    _read_reason(row, key)
    remaining = [item for item in latest if item is not prior]
    student_total = sum(item.amount_cents for item in remaining if item.submission_id == original.pk
                        and item.selection_id == row.selection_id) + row.amount_cents
    household_total = sum(item.amount_cents for item in remaining if item.submission_id == original.pk) + row.amount_cents
    allocated = sum(item.amount_cents for item in remaining) + row.amount_cents
    budget = (head or assessment.policy).plan.as_plan().annual_aid_budget_cents
    if not release:
        bucket = next(item for item in student["buckets"] if item["bucket"] == row.bucket)
        maximum = policy["bucket_rules"][row.bucket]["maximum_award_cents"]
        if not policy["stacking"]["allow_above_recommendation"]:
            maximum = min(maximum, bucket["recommendation_cents"])
        if row.amount_cents > maximum:
            fail("award_cap_exceeded")
        if student_total > min(student["cost_ceiling_cents"], policy["limits"]["student_award_cap_cents"]):
            fail("student_cap_exceeded")
        if household_total > policy["limits"]["household_award_cap_cents"]:
            fail("household_cap_exceeded")
        nonzero = sum(item.amount_cents > 0 for item in remaining if item.submission_id == original.pk
                      and item.selection_id == row.selection_id) + (row.amount_cents > 0)
        if policy["stacking"]["mode"] == "SINGLE_NONZERO_BUCKET" and nonzero > 1:
            fail("stacking_conflict")
        if allocated > budget:
            fail("budget_exceeded")
    return {"schema": "synthetic-student-aid-decision-audit-v1", "submission_id": str(original.pk),
        "assessment_id": str(assessment.pk), "policy_id": str(assessment.policy_id), "selection_id": str(row.selection_id),
        "bucket": row.bucket, "revision": row.revision, "supersedes_id": str(prior.pk) if prior else None,
        "source_version": assessment.source_version, "previous_amount_cents": prior.amount_cents if prior else 0,
        "amount_cents": row.amount_cents, "student_total_cents": student_total, "household_total_cents": household_total,
        "school_allocated_cents": allocated, "school_budget_cents": budget, "release": release}


@_model_hook
def validate_decision_record(row):
    app = row.submission.application
    _, user, grant = _actor(get_user_model().objects.get(pk=row.actor_user_id), app.school_id, PERMISSIONS["decide"])
    _, original = _case(app.school_id, app.academic_year_id, app.pk)
    _not_family(user, original)
    if grant.pk != row.actor_grant_id:
        fail("authority_changed")
    _decision_checks(row, _key())


@_model_hook
def validate_decision_audit_record(row):
    decision = SyntheticStudentAidDecision.objects.select_related("submission__application", "assessment__policy__plan").get(pk=row.decision_id)
    app = decision.submission.application
    _, user, grant = _actor(get_user_model().objects.get(pk=row.actor_user_id), app.school_id, PERMISSIONS["decide"])
    _, original = _case(app.school_id, app.academic_year_id, app.pk)
    _not_family(user, original)
    if row.actor_user_id != decision.actor_user_id or row.action_id != decision.action_id or grant.pk != decision.actor_grant_id:
        fail("audit_invalid")
    if canonical(row.metadata) != canonical(_decision_checks(decision, _key())):
        fail("audit_invalid")


def _school_plans(school_id, academic_year_id):
    return FictionalSchoolPlanRevision.objects.filter(
        school_id=school_id, academic_year_id=academic_year_id).order_by("-revision")


@transaction.atomic
def read_school_plan_configuration(*, user, school_id, academic_year_id, revision=None):
    _enabled()
    school, _, _ = _actor(user, school_id, PERMISSIONS["configure"])
    year = _year(school_id, academic_year_id)
    plans = _school_plans(school_id, academic_year_id)
    latest = plans.first()
    row = latest
    if revision is not None:
        if type(revision) is not int or not 1 <= revision <= 2147483647:
            raise Http404()
        row = plans.filter(revision=revision).first()
        if row is None:
            raise Http404()
    return dict(school=school, year=year, plan=row, latest_revision=latest.revision if latest else 0,
                policy=_policy_head(school_id, academic_year_id))


@transaction.atomic
def publish_school_plan(*, user, school_id, academic_year_id, action_id, expected_revision, plan):
    """Publish a planning revision before a policy is bound to the year."""
    from jireh.schools.fictional_need_decisions import decision_budget_for_plan

    _enabled()
    _, current, _ = _actor(user, school_id, PERMISSIONS["configure"])
    _year(school_id, academic_year_id)
    uuid_value(action_id)
    integer(expected_revision, 0, 2147483646)
    if type(plan) is not FictionalAnnualSchoolPlan:
        fail("plan_invalid")
    integer(plan.required_fee_cents)
    integer(plan.annual_aid_budget_cents)
    if len(plan.grade_bands) > 32:
        fail("plan_invalid")
    for band in plan.grade_bands:
        if len(band.code) > 64 or len(band.label) > 120 or "\x00" in band.code or "\x00" in band.label:
            fail("plan_invalid")
        integer(band.capacity, 1, 2147483647)
        integer(band.tuition_cents, 1)

    row = FictionalSchoolPlanRevision(id=action_id, school_id=school_id, academic_year_id=academic_year_id,
        created_by=current, revision=expected_revision + 1, plan_payload=school_plan_payload(plan))
    plans = _school_plans(school_id, academic_year_id)
    prior = plans.filter(pk=action_id).first()
    if prior is not None:
        if (prior.revision != row.revision or prior.created_by_id != row.created_by_id
                or prior.plan_payload != row.plan_payload):
            fail("action_conflict")
        return prior
    latest = plans.first()
    if expected_revision != (latest.revision if latest else 0):
        fail("revision_changed")
    if _policy_head(school_id, academic_year_id) is not None:
        fail("plan_bound_to_policy")
    if decision_budget_for_plan(row)["overallocated"]:
        fail("budget_exceeded")
    row.full_clean()
    transitions = _restricted_client()
    if transitions is not None:
        identity = transitions.plan_publish(action_id=action_id, actor_id=current.pk, school_id=school_id,
            academic_year_id=academic_year_id, expected_revision=expected_revision, plan_payload=row.plan_payload)
        return _reload_restricted(row, identity)
    row.save(force_insert=True)
    return row


def _school_question_revisions(school_id, academic_year_id):
    return SyntheticSchoolQuestionRevision.objects.filter(school_id=school_id,
        academic_year_id=academic_year_id).order_by("-revision")


@transaction.atomic
def read_school_question_configuration(*, user, school_id, academic_year_id, revision=None):
    _enabled()
    school, _, _ = _actor(user, school_id, PERMISSIONS["configure"])
    year = _year(school_id, academic_year_id)
    revisions = _school_question_revisions(school_id, academic_year_id)
    head = revisions.first()
    row = head
    if revision is not None:
        if type(revision) is not int or not 1 <= revision <= 2147483647:
            raise Http404()
        row = revisions.filter(revision=revision).first()
        if row is None:
            raise Http404()
    if row:
        row.as_definitions()
    return dict(school=school, year=year, catalog=row, head_revision=head.revision if head else 0)


@transaction.atomic
def publish_school_questions(*, user, school_id, academic_year_id, action_id, expected_revision, catalog_payload):
    from .school_question_versions import normalize_question_catalog, school_question_catalog_digest

    _enabled()
    _, current, grant = _actor(user, school_id, PERMISSIONS["configure"])
    _year(school_id, academic_year_id)
    uuid_value(action_id)
    integer(expected_revision, 0, 2147483646)
    payload = normalize_question_catalog(catalog_payload)
    digest = school_question_catalog_digest(payload)
    prior = SyntheticSchoolQuestionRevision.objects.filter(action_id=action_id).first()
    if prior is not None:
        if (prior.school_id != school_id or prior.academic_year_id != academic_year_id
                or prior.created_by_id != current.pk or prior.actor_grant_id != grant.pk
                or prior.revision != expected_revision + 1 or prior.catalog_sha256 != digest
                or prior.catalog_payload != payload):
            fail("action_conflict")
        return prior
    head = _school_question_revisions(school_id, academic_year_id).first()
    if expected_revision != (head.revision if head else 0):
        fail("revision_changed")
    row = SyntheticSchoolQuestionRevision(school_id=school_id, academic_year_id=academic_year_id,
        action_id=action_id, revision=expected_revision + 1, created_by=current, actor_grant=grant,
        catalog_payload=payload, catalog_sha256=digest)
    transitions = _restricted_client()
    if transitions is not None:
        row.full_clean()
        identity = transitions.question_publish(catalog_id=row.pk, action_id=action_id, actor_id=current.pk,
            school_id=school_id, academic_year_id=academic_year_id, expected_revision=expected_revision,
            catalog_payload=payload)
        return _reload_restricted(row, identity)
    row.save()
    return row


@transaction.atomic
def read_school_policy_configuration(*, user, school_id, academic_year_id, revision=None):
    """Read only the authorized school/year policy and its immutable plan."""
    _enabled()
    school, _, _ = _actor(user, school_id, PERMISSIONS["configure"])
    year = _year(school_id, academic_year_id)
    head = _policy_head(school_id, academic_year_id)
    row = head
    if revision is not None:
        if type(revision) is not int or not 1 <= revision <= 2147483647:
            raise Http404()
        row = SyntheticAidPolicyRevision.objects.filter(
            school_id=school_id, academic_year_id=academic_year_id, revision=revision).first()
        if row is None:
            raise Http404()
    if row is not None:
        row = _policy(row.pk, school_id, academic_year_id)
        plan = row.plan
        if plan.school_id != school_id or plan.academic_year_id != academic_year_id:
            fail("plan_mismatch")
    else:
        plan = FictionalSchoolPlanRevision.objects.filter(
            school_id=school_id, academic_year_id=academic_year_id).order_by("-revision").first()
    return {"school": school, "year": year, "policy": row,
            "head_revision": head.revision if head else 0, "plan": plan,
            "plan_data": plan.as_plan() if plan is not None else None}


@transaction.atomic
def publish_school_policy_limits(*, user, school_id, academic_year_id, base_policy_id,
                                 base_policy_sha256, expected_revision, action_id, version, limits):
    """Revise only existing limits; never substitute a plan or calculation basis."""
    _enabled()
    _actor(user, school_id, PERMISSIONS["configure"])
    _year(school_id, academic_year_id)
    base = _policy(base_policy_id, school_id, academic_year_id)
    digest_value(base_policy_sha256)
    integer(expected_revision, 1, 2147483646)
    if base.revision != expected_revision or not compare_digest(base.policy_sha256, base_policy_sha256):
        fail("source_changed")
    payload = {**base.policy_payload, "limits": limits}
    return record_synthetic_aid_policy(
        user=user, school_id=school_id, academic_year_id=academic_year_id, plan_id=base.plan_id,
        action_id=action_id, expected_revision=expected_revision, version=version, policy_payload=payload,
    )


@transaction.atomic
def record_synthetic_aid_policy(*, user, school_id, academic_year_id, plan_id, action_id,
                                expected_revision, version: str, policy_payload):
    _enabled()
    school, current, grant = _actor(user, school_id, PERMISSIONS["configure"])
    _year(school.pk, academic_year_id)
    _require_audits(school_id, academic_year_id)
    uuid_value(action_id)
    uuid_value(plan_id)
    integer(expected_revision)
    payload = validate_policy(policy_payload)
    _validate_detailed_policy_scope(payload, school_id, academic_year_id, writing=True)
    digest = policy_digest(payload)
    prior = SyntheticAidPolicyRevision.objects.filter(action_id=action_id).first()
    if prior is not None:
        if (prior.school_id != school_id or prior.academic_year_id != academic_year_id or prior.plan_id != plan_id
                or prior.created_by_id != current.pk or prior.revision != expected_revision + 1
                or prior.version != version or prior.policy_sha256 != digest):
            fail("action_conflict")
        return prior
    head = _policy_head(school_id, academic_year_id)
    if expected_revision != (head.revision if head else 0):
        fail("revision_changed")
    if head is None:
        latest_plan = _school_plans(school_id, academic_year_id).first()
        if latest_plan is None or latest_plan.pk != plan_id:
            fail("plan_changed")
    row = SyntheticAidPolicyRevision(school_id=school_id, academic_year_id=academic_year_id, plan_id=plan_id,
        revision=expected_revision + 1, version=version, created_by=current, actor_grant=grant, action_id=action_id,
        policy_payload=payload, policy_sha256=digest)
    transitions = _restricted_client()
    if transitions is not None:
        row.full_clean()
        identity = transitions.policy_publish(policy_id=row.pk, action_id=row.action_id, actor_id=row.created_by_id,
            school_id=row.school_id, academic_year_id=row.academic_year_id, plan_id=row.plan_id,
            expected_revision=expected_revision, version=row.version, policy_payload=row.policy_payload)
        return _reload_restricted(row, identity)
    row.save()
    return row


@_retry_aborted_assessment
@transaction.atomic
def record_submitted_assessment(*, user, school_id, academic_year_id, application_id, action_id,
                                expected_source_version, policy_id, fixture_id, expected_fixture_revision,
                                expected_fixture_digest, key=None, monetary_basis=None):
    _enabled()
    _, current, grant = _actor(user, school_id, PERMISSIONS["assess"])
    app, original = _case(school_id, academic_year_id, application_id)
    _require_audits(school_id, academic_year_id)
    _not_family(current, original)
    key = _key(key)
    uuid_value(action_id)
    uuid_value(fixture_id)
    integer(expected_source_version, 1)
    integer(expected_fixture_revision, 1)
    digest_value(expected_fixture_digest)
    policy = _policy(policy_id, school_id, academic_year_id)
    state = _effective(original, key)
    head = _policy_head(school_id, academic_year_id)
    if state["withdrawn"] or state["version"] != expected_source_version or head is None or policy.pk != head.pk:
        fail("source_changed")
    if original.plan_id is None or original.plan_id != policy.plan_id:
        fail("plan_mismatch")
    geographic = policy.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA
    if geographic:
        from .submitted_geographic_policy import reference_tax_treatment_selected

        if monetary_basis is not None:
            _require_geographic_persistence(original, policy)
        if not reference_tax_treatment_selected(policy.policy_payload):
            _require_legacy_geographic_tax_basis(original, state, key)
    if not geographic and monetary_basis is not None:
        fail("geographic_policy_required")
    prior = SyntheticSubmittedAssessment.objects.filter(action_id=action_id).select_related("submission__application", "policy__plan").first()
    if prior is not None:
        if (prior.submission_id != original.pk or prior.actor_user_id != current.pk or prior.source_version != expected_source_version
                or prior.policy_id != policy.pk or prior.fixture_id != fixture_id or prior.fixture_revision != expected_fixture_revision):
            fail("action_conflict")
        captured = _assessment_plaintext(prior, key)
        if not compare_digest(captured["fixture_digest"], expected_fixture_digest):
            fail("action_conflict")
        if geographic:
            from .submitted_geographic_policy import geographic_monetary_basis_payload

            _require_geographic_persistence(original, policy)
            if monetary_basis is None:
                fail("geographic_financial_evidence_required")
            reviewed = geographic_monetary_basis_payload(payload=policy.policy_payload,
                fixture=_registry_fixture(fixture_id, original=original, state=state, policy=policy,
                                          revision=expected_fixture_revision), evidence=state, basis=monetary_basis)
            if canonical(reviewed) != canonical(captured["derived"]["geographic_review"]["basis"]):
                fail("action_conflict")
        _assessment_evidence(prior, key, configured=geographic)
        return prior
    if correspondence_holds_assessment(original, current, state["version"]):
        fail("submitted_aid_correspondence_pending")
    fixture = _registry_fixture(fixture_id, original=original, state=state, policy=policy,
                                revision=expected_fixture_revision)
    selected_digest = fixture_digest(fixture)
    if fixture.fixture_revision != expected_fixture_revision or not compare_digest(selected_digest, expected_fixture_digest):
        fail("fixture_changed")
    now = timezone.now()
    row = SyntheticSubmittedAssessment(submission=original, source_version=expected_source_version,
        source_decision=state["decision"], policy=policy, plan=policy.plan, actor_user=current, actor_grant=grant,
        action_id=action_id, fixture_id=fixture_id, fixture_revision=fixture.fixture_revision, assessed_at=now)
    _fixture_binding(fixture, row, original)
    result, row.valid_until, derived = _evaluate_bound_assessment(
        policy=policy, fixture=fixture, source=state, original=original, key=key, at=now, writing=True,
        geographic_basis=monetary_basis, actor=current)
    row.result_payload = result
    verifier_bindings = _capture_verifier_bindings(fixture, original)
    plain = canonical({"schema": "synthetic-submitted-assessment-evidence-v1", "fixture": fixture_json(fixture),
        "fixture_digest": selected_digest, "verifier_bindings": verifier_bindings, "result": result, "derived": derived})
    if len(plain) > 262144:
        fail("evidence_too_large")
    row.evidence_ciphertext = _encrypt(plain, key, _assessment_aad(row))
    row.evidence_sha256 = sha256(row.evidence_ciphertext).hexdigest()
    transitions = _restricted_client()
    if transitions is not None:
        row.full_clean()
        args = dict(assessment_id=row.pk, action_id=row.action_id, actor_id=row.actor_user_id,
            submission_id=row.submission_id, expected_source_version=row.source_version, policy_id=row.policy_id,
            fixture_id=row.fixture_id, fixture_revision=row.fixture_revision, assessed_at=row.assessed_at,
            valid_until=row.valid_until, evidence_ciphertext=bytes(row.evidence_ciphertext), result_payload=row.result_payload)
        if geographic:
            residence = _residence_review(original, state, key, user=current)
            if residence is None:
                fail("geographic_residence_review_required")
            tax_review = monetary_basis.reference_tax_review
            if durable_scope_mode():
                args["result_payload"] = {"fixture_sha256": selected_digest, "result": row.result_payload}
            identity = transitions.geographic_assessment_append(**args, residence_receipt_id=residence.pk,
                tax_receipt_id=tax_review.receipt_id, tax_confirmation_digest=tax_review.review_digest)
        else:
            identity = transitions.assessment_append(**args)
        return _reload_restricted(row, identity)
    row.save()
    return row


@transaction.atomic
def record_student_bucket_decision(*, user, school_id, academic_year_id, application_id, action_id,
                                   assessment_id, selection_id, bucket, expected_revision, amount_cents, reason, key=None):
    _enabled()
    _, current, grant = _actor(user, school_id, PERMISSIONS["decide"])
    app, original = _case(school_id, academic_year_id, application_id)
    _require_audits(school_id, academic_year_id)
    _not_family(current, original)
    key = _key(key)
    uuid_value(action_id)
    uuid_value(selection_id)
    integer(expected_revision)
    integer(amount_cents)
    if type(bucket) is not str or bucket not in BUCKETS:
        fail("bucket_invalid")
    plain_reason = _reason(reason)
    assessment = _assessment(assessment_id, original)
    geographic = assessment.policy.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA
    if geographic:
        _require_geographic_award_runtime(assessment)
    prior_action = SyntheticStudentAidDecision.objects.filter(action_id=action_id).select_related("submission__application", "assessment__policy").first()
    if prior_action is not None:
        if (prior_action.submission_id != original.pk or prior_action.assessment_id != assessment_id
                or prior_action.selection_id != selection_id or prior_action.bucket != bucket
                or prior_action.revision != expected_revision + 1 or prior_action.amount_cents != amount_cents
                or prior_action.actor_user_id != current.pk or _read_reason(prior_action, key) != reason):
            fail("action_conflict")
        result = _assessment_evidence(assessment, key)
        state = _effective(original, key)
        if not (_is_current(assessment, state, _policy_head(school_id, academic_year_id), timezone.now()) and result["ready"]):
            if not prior_action.audit.metadata["release"]:
                fail("assessment_not_current")
        if geographic and not prior_action.audit.metadata["release"]:
            _require_current_geographic_award(assessment, state, key, timezone.now())
        return prior_action
    prior = _latest(school_id, academic_year_id).filter(submission=original, selection_id=selection_id, bucket=bucket).first()
    if expected_revision != (prior.revision if prior else 0):
        fail("revision_changed")
    row = SyntheticStudentAidDecision(submission=original, assessment=assessment, selection_id=selection_id, bucket=bucket,
        revision=expected_revision + 1, supersedes=prior, amount_cents=amount_cents, actor_user=current,
        actor_grant=grant, action_id=action_id)
    row.reason_ciphertext = _encrypt(plain_reason, key, _reason_aad(row))
    metadata = _decision_checks(row, key)
    transitions = _restricted_client()
    if transitions is not None:
        row.full_clean()
        args = dict(decision_id=row.pk, action_id=row.action_id, actor_id=row.actor_user_id,
            submission_id=row.submission_id, assessment_id=row.assessment_id, selection_id=row.selection_id,
            bucket=row.bucket, expected_revision=expected_revision, amount_cents=row.amount_cents,
            reason_ciphertext=bytes(row.reason_ciphertext))
        if geographic:
            # _decision_checks has authenticated the complete historical or
            # current assessment. Pass only its exact sealed receipt identities.
            review = _assessment_plaintext(assessment, key)["derived"]["geographic_review"]
            tax = review["basis"]["reference_tax_review"]
            identity = transitions.geographic_student_decide(**args,
                residence_authenticator=review["residence_review_sha256"],
                tax_receipt_id=uuid_string(tax["receipt_id"]), tax_confirmation_digest=tax["review_digest"])
        else:
            identity = transitions.student_decide(**args)
        saved = _reload_restricted(row, identity)
        audit = SyntheticStudentAidDecisionAudit.objects.filter(decision=saved).first()
        if (audit is None or audit.actor_user_id != saved.actor_user_id or audit.action_id != saved.action_id
                or canonical(audit.metadata) != canonical(metadata)):
            raise transitions.RestrictedTransitionUnavailable("Restricted decision audit readback mismatch")
        return saved
    row._save_with_audit(metadata)
    return row


def _assessment_view(row, state, head, key):
    result = _assessment_evidence(row, key)
    current = _is_current(row, state, head, timezone.now())
    if current and row.policy.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA and _restricted_client() is not None:
        try:
            with transaction.atomic():
                _assessment_evidence(row, key, configured=True)
        except (SubmittedAidError, PermissionDenied, Http404, IntegrityError):
            current = False
    return {"assessment": row, "policy": row.policy, "source_version": row.source_version,
        "current_source_version": state["version"], "current": current, "withdrawn": state["withdrawn"],
        "stale": not current, "ready": result["ready"], "students": result["students"],
        "totals": {"recommendation_cents": result["household_recommendation_cents"], "school_budget_cents": result["school_budget_cents"]},
        "evidence_states": [{"selection_id": row["selection_id"], "bucket": item["bucket"], "state": item["state"]}
                            for row in result["students"] for item in row["buckets"]]}


@transaction.atomic
def read_submitted_assessment(*, user, school_id, academic_year_id, application_id, assessment_id, key=None):
    _, current, _ = _actor(user, school_id)
    _, original = _case(school_id, academic_year_id, application_id)
    key = _key(key)
    assessment = _assessment(assessment_id, original)
    if assessment.policy.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA:
        if _restricted_client() is not None:
            _actor(current, school_id, PERMISSIONS["assess"])
        _not_family(current, original)
    return _assessment_view(assessment, _effective(original, key),
        _policy_head(school_id, academic_year_id), key)


@transaction.atomic
def read_synthetic_aid_policies(*, user, school_id, academic_year_id):
    _actor(user, school_id)
    _year(school_id, academic_year_id)
    return list(SyntheticAidPolicyRevision.objects.select_related("plan").filter(school_id=school_id,
        academic_year_id=academic_year_id).order_by("-revision"))


@transaction.atomic
def read_submitted_aid_fixture_choices(*, user, school_id, academic_year_id, application_id):
    durable = durable_scope_mode()
    _, current, _ = _actor(user, school_id, PERMISSIONS["assess"] if durable else None)
    _, original = _case(school_id, academic_year_id, application_id)
    if durable:
        from .durable_geographic_admission import admitted_fixture_choices

        _not_family(current, original)
        return admitted_fixture_choices(original, _effective(original, _key()),
                                        _policy_head(school_id, academic_year_id))
    registry = getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES", {})
    if type(registry) is not dict:
        return []
    return [{"fixture_id": value.fixture_id, "fixture_revision": value.fixture_revision,
             "fixture_digest": fixture_digest(value), "policy_id": value.policy_id, "source_version": value.source_version}
            for key, value in registry.items() if type(value) is SubmittedAidFixture and key == value.fixture_id
            and (value.school_id, value.academic_year_id, value.application_id, value.submission_id) ==
                (school_id, academic_year_id, application_id, original.pk)]


def _reference_tax_assessment_offer(original, state, head, user):
    """Discover a server-derived, ready fictional assessment for this reviewer.

    No submitted monetary inputs are accepted by the form. The writer still
    authenticates the receipt and the selected fixture in its own transaction.
    """
    from .submitted_geographic_policy import reference_tax_treatment_selected
    from .synthetic_tax_wage_receipts import read_submitted_tax_review_panel
    from .tax_wage_reconciliation import TaxWageReconciliationError

    if not reference_tax_treatment_selected(head.policy_payload):
        return None
    app = original.application
    scope = dict(user=user, school_id=app.school_id, academic_year_id=app.academic_year_id,
                 application_id=app.pk)
    try:
        _require_geographic_persistence(original, head)
        case, receipt = read_submitted_tax_review_panel(**scope, source_version=state["version"])
        if receipt is None or receipt.policy_id != head.pk:
            return None
        basis = prepare_submitted_geographic_tax_basis(**scope, source_version=state["version"],
            policy_id=head.pk, receipt_id=receipt.receipt_id)
    except (SubmittedAidError, TaxWageReconciliationError, PermissionDenied, Http404):
        return None
    options = []
    for choice in read_submitted_aid_fixture_choices(**scope):
        if choice["policy_id"] != head.pk or choice["source_version"] != state["version"]:
            continue
        try:
            candidate = preview_submitted_geographic_assessment(**scope,
                expected_source_version=state["version"], policy_id=head.pk, fixture_id=choice["fixture_id"],
                expected_fixture_revision=choice["fixture_revision"],
                expected_fixture_digest=choice["fixture_digest"], monetary_basis=basis)
        except (SubmittedAidError, PermissionDenied, Http404):
            continue
        if candidate.result["ready"] is True:
            options.append(choice | {"fixture_id": str(choice["fixture_id"]), "policy_id": str(choice["policy_id"])})
    if not options:
        return None
    return {"receipt_id": str(receipt.receipt_id), "review_digest": case.review_digest,
            "tax_year": basis.reference_tax_review.tax_year, "fixtures": options}


def _assessment_blocker(original, state, head, key):
    """Advertise the same scoped financial basis that the write service accepts."""
    if state["withdrawn"]:
        return None
    if head is None:
        return "submitted_aid_household_cost_policy_required"
    detailed = "financial_profile" in state["answers"]
    if head.policy_payload["schema"] != DETAILED_POLICY_SCHEMA:
        if detailed:
            return "submitted_aid_detailed_policy_source_mismatch"
        if not household_cost_supported(head.policy_payload, len(state["children"])):
            return "submitted_aid_household_cost_policy_required"
        return None
    app = original.application
    if not detailed or not _detailed_award_enabled(app):
        return "submitted_aid_detailed_policy_assessment_held"
    if needs_geographic_policy(state):
        return "submitted_aid_regional_need_residential_policy_unavailable"
    frozen = SimpleNamespace(revision=original.questionnaire_revision,
                             ciphertext=original.questionnaire_ciphertext)
    try:
        _, binding = _decode_snapshot(frozen, app, key)
        pinned = detailed_submission_basis(
            app, state["answers"], binding,
            [row["household_student_id"] for row in state["children"]],
            historical_plan_id=original.plan_id)
    except QuestionnaireValidationError:
        return "submitted_aid_detailed_policy_source_mismatch"
    if pinned is None or pinned.pk != head.pk or pinned.policy_sha256 != head.policy_sha256:
        return "submitted_aid_detailed_policy_source_mismatch"
    return None


def _case_projection(original, user, key, *, director):
    app = original.application
    state = _effective(original, key)
    head = _policy_head(app.school_id, app.academic_year_id)
    assessment_rows = SyntheticSubmittedAssessment.objects.select_related(
        "submission__application", "policy__plan").filter(submission=original)
    geographic_history = SyntheticStudentAidDecision.objects.filter(submission=original,
        assessment__policy__policy_payload__schema=GEOGRAPHIC_POLICY_SCHEMA)
    writable = getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE", False) is True
    separate = director and original.actor_user_id != user.pk and not HouseholdAccess.objects.filter(
        household_id=app.household_id, user_id=user.pk, is_active=True).exists()
    assessment_authorized = bool(writable and separate and not state["withdrawn"]
        and aid_authorized(user, app.school_id, PERMISSIONS["assess"]))
    restricted_assessment_reader = (_restricted_client() is not None and separate
        and aid_authorized(user, app.school_id, PERMISSIONS["assess"]))
    # Preserve historical decisions and their supporting assessments even
    # after a feature is disabled. Uncommitted previews remain internal.
    geographic_runtime_allowed = _geographic_award_runtime_allowed()
    # A disabled acceptance flag cannot erase an already committed award.
    # Both restricted HTTP surfaces still require their normal case authority.
    if geographic_history.exists() and not geographic_runtime_allowed and _restricted_client() is None:
        raise Http404()
    decide = bool(writable and separate and aid_authorized(user, app.school_id, PERMISSIONS["decide"]))
    expose_geographic = (separate and geographic_runtime_allowed and _geographic_award_mode_enabled()
        and (_restricted_client() is None or restricted_assessment_reader or (durable_scope_mode() and decide)))
    if not expose_geographic and not restricted_assessment_reader:
        assessment_rows = assessment_rows.filter(
            ~Q(policy__policy_payload__schema=GEOGRAPHIC_POLICY_SCHEMA)
            | Q(pk__in=geographic_history.values("assessment_id")))
    assessments = [_assessment_view(row, state, head, key) for row in assessment_rows.order_by("-created_at", "-pk")]
    latest = assessments[0] if assessments else None
    rows = list(_latest(app.school_id, app.academic_year_id).filter(submission=original))
    by_slot = {(row.selection_id, row.bucket): row for row in rows}
    geographic_admission = None
    reference_tax_assessment = None
    if head is not None and head.policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA and not state["withdrawn"]:
        unavailable_reason = "submitted_aid_geographic_review_pending"
        if director and geographic_runtime_allowed and _restricted_client() is None:
            try:
                geographic_admission = _geographic_policy_admission(original, state, head, key, timezone.now())
            except SubmittedAidError as error:
                unavailable_reason = str(error)
            else:
                unavailable_reason = "submitted_aid_geographic_financial_evidence_required"
                if assessment_authorized:
                    reference_tax_assessment = _reference_tax_assessment_offer(original, state, head, user)
                    if reference_tax_assessment is not None:
                        unavailable_reason = None
        elif restricted_assessment_reader and assessment_authorized:
            reference_tax_assessment = _reference_tax_assessment_offer(original, state, head, user)
            if reference_tax_assessment is not None:
                unavailable_reason = None
    else:
        unavailable_reason = _assessment_blocker(original, state, head, key)
    if assessment_authorized and correspondence_holds_assessment(original, user, state["version"]):
        unavailable_reason = "submitted_aid_correspondence_pending"
    can_assess = assessment_authorized and unavailable_reason is None
    geographic_decision_ready = False
    if (decide and expose_geographic and latest and latest["current"] and latest["ready"]
            and latest["policy"].policy_payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA):
        try:
            _require_current_geographic_award(latest["assessment"], state, key, timezone.now())
        except (SubmittedAidError, PermissionDenied, Http404):
            pass
        else:
            geographic_decision_ready = True
    results = {row["selection_id"]: row for row in latest["students"]} if latest else {}
    students = []
    for child in state["children"]:
        result = results.get(child["selection_id"])
        recommendations = {item["bucket"]: item["recommendation_cents"] for item in result["buckets"]} if result else {}
        buckets = []
        for bucket in BUCKETS:
            decision = by_slot.get((UUID(child["selection_id"]), bucket))
            can_release = bool(decide and decision is not None and decision.amount_cents > 0 and
                decision.assessment.policy.policy_payload["adjustments"]["allow_zero_release_from_historical_assessment"])
            buckets.append({"bucket": bucket, "recommendation_cents": recommendations.get(bucket), "decision": decision,
                "amount_cents": decision.amount_cents if decision else None, "revision": decision.revision if decision else 0,
                "can_decide": bool(decide and latest and latest["current"] and latest["ready"]
                                   and (geographic_decision_ready if latest["policy"].policy_payload["schema"]
                                        == GEOGRAPHIC_POLICY_SCHEMA else unavailable_reason is None)),
                "can_release": can_release})
        students.append({name: child[name] for name in ("selection_id", "student_id", "first_name", "last_name")} | {"buckets": buckets})
    current_ids = {row.pk for row in rows}
    history = []
    for row in SyntheticStudentAidDecision.objects.select_related("submission__application", "assessment__policy", "audit").filter(
            submission=original).order_by("created_at", "pk"):
        _read_reason(row, key)
        history.append({"decision": row,
            "kind": "RELEASE" if row.audit.metadata["release"] else "ADJUSTMENT" if row.supersedes_id else "INITIAL",
            "source_version": row.assessment.source_version, "policy_version": row.assessment.policy.version,
            "current": row.pk in current_ids})
    geographic_summary = residence_review_source = None
    if director and not state["withdrawn"] and (context := state.get(GEOGRAPHIC_CONTEXT)):
        from .synthetic_document_views import synthetic_residence_document_allowed

        residence, household = context["residence"], context["household"]
        reference = residence["hud_reference"] or {}
        # Residence review is an independent evidence step, not admission of
        # the geographic monetary assessment or awards.
        residence_runtime_allowed = (separate and _residence_runtime_allowed(state["version"])
            and (_restricted_client() is None or assessment_authorized))
        held = not residence_runtime_allowed or _residence_review_held(app, user=user)
        review_unavailable = not residence_runtime_allowed
        try:
            proof = None if held else _residence_review(original, state, key, user=user)
        except SubmittedAidError:
            proof = None
            review_unavailable = True
        geographic_summary = {
            "zip5": residence["zip5"],
            "evidence_status": residence["evidence_status"],
            "hud_area": reference.get("area_name"), "dataset_version": reference.get("dataset_version"),
            "resident_adults": household["resident_adults"], "resident_dependents": household["resident_dependents"],
            "policy_version": context["policy"]["version"], "source_version": context["source_version"],
        }
        if proof is not None:
            geographic_summary.update(evidence_status="fictional_document_supported",
                                      evidence_effective_on=proof.effective_on.isoformat(), evidence_method=proof.evidence_method)
        elif review_unavailable:
            geographic_summary["evidence_status"] = "review_unavailable"
        elif (assessment_authorized and not held
              and synthetic_residence_document_allowed(app.school_id, app.household_id, app.academic_year_id)
              and (state["source_proposal"] is None or state["source_proposal"].collection.actor_user_id != user.pk)
              and (doc := _residence_fixture_document(state)) is not None):
            residence_review_source = {"source_version": state["version"],
                "source_digest": _residence_source_digest(original, state), "document_id": doc["id"]}
    return {"original_submission": original, "source_version": state["version"], "withdrawn": state["withdrawn"],
        "geographic_summary": geographic_summary, "residence_review_source": residence_review_source,
        "geographic_policy_admission": geographic_admission if director else None,
        "reference_tax_assessment": reference_tax_assessment if director else None,
        "current_policy": head, "assessment": latest, "assessments": assessments, "students": students,
        "approved_total_cents": sum(row.amount_cents for row in rows),
        "recommended_total_cents": latest["totals"]["recommendation_cents"] if latest and latest["current"] else None,
        "history": history, "can_assess": can_assess, "assessment_authorized": assessment_authorized,
        "assessment_unavailable_reason": unavailable_reason}


@transaction.atomic
def read_family_aid_decisions(*, user, school_id, household_id, academic_year_id, key=None):
    app, _ = _locked_case(user=user, school_id=school_id, household_id=household_id, academic_year_id=academic_year_id)
    return _case_projection(_read_snapshot(app), user, _key(key), director=False)


@transaction.atomic
def read_director_aid_decisions(*, user, school_id, academic_year_id, application_id, key=None):
    _actor(user, school_id)
    _, original = _case(school_id, academic_year_id, application_id)
    return _case_projection(original, user, _key(key), director=True)


@transaction.atomic
def read_school_aid_totals(*, user, school_id, academic_year_id):
    _actor(user, school_id)
    _year(school_id, academic_year_id)
    policy = _policy_head(school_id, academic_year_id)
    latest = _latest(school_id, academic_year_id)
    if durable_scope_mode():
        admitted = restrict_durable_financial_applications(AidApplication.objects.all(),
            school_id=school_id, academic_year_id=academic_year_id)
        # Budget checks must continue to include every commitment, including
        # revoked scopes. Do not expose or misstate a partially admitted total.
        if latest.exclude(submission__application_id__in=admitted.values("pk")).exists():
            raise Http404()
        latest = latest.filter(submission__application_id__in=admitted.values("pk"))
    rows = list(latest)
    key, checked = _key(), set()
    for row in rows:
        _read_reason(row, key)
        if row.assessment_id not in checked:
            _assessment_evidence(row.assessment, key)
            checked.add(row.assessment_id)
    allocated = sum(row.amount_cents for row in rows)
    budget = policy.plan.as_plan().annual_aid_budget_cents if policy else None
    return {"policy": policy, "plan_revision": policy.plan.revision if policy else None, "budget_cents": budget,
        "allocated_cents": allocated, "remaining_cents": budget - allocated if budget is not None else None,
        "overallocated": budget is not None and allocated > budget,
        "by_bucket": {bucket: sum(row.amount_cents for row in rows if row.bucket == bucket) for bucket in BUCKETS}}
