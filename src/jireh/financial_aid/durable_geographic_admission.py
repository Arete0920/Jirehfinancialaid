"""Private issuance and resolution of authenticated geographic assessment inputs."""
from hashlib import sha256
from hmac import compare_digest, digest as hmac_digest
import json

from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from jireh.runtime.config import RuntimeConfigurationError
from jireh.runtime.customer_financial_policy import live_durable_scope_records
from jireh.runtime.restricted_fixtures import MAX_FIXTURE_BYTES, _validate_fixture
from jireh.schools.models import School

from .models import SyntheticGeographicAssessmentAdmission, SyntheticTaxWageReview
from .submitted_aid_policy import (
    SubmittedAidError, canonical, evaluate_geographic_assessment_candidate, fail, fixture_digest,
    fixture_from_json, fixture_json,
)


def _cipher_key():
    from .submitted_aid import _key

    return hmac_digest(_key(), b"jireh:durable-geographic-assessment-input:v1", "sha256")


def _aad(row, original):
    from .submitted_aid import _scope

    return canonical(["jireh:durable-geographic-assessment-input:v1", _scope(original), str(row.pk),
        str(row.scope_id), row.source_version, str(row.source_decision_id), str(row.policy_id), row.policy_revision,
        str(row.plan_id), str(row.fixture_id), row.fixture_revision, row.fixture_sha256, row.result_sha256,
        row.expires_at.isoformat()])


def _typed_fixture(value):
    try:
        fixture = fixture_from_json(value)
        _validate_fixture(fixture)
        if fixture_json(fixture) != value:
            fail("fixture_invalid")
        return fixture
    except (RuntimeConfigurationError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        fail("assessment_admission_unavailable")


def decode_assessment_admission(row, original):
    from .submitted_aid import _decrypt, _fixture_binding

    if (row.submission_id != original.pk or row.plan_id != original.plan_id
            or type(row.fixture_ciphertext) not in (bytes, memoryview)):
        fail("assessment_admission_unavailable")
    try:
        raw = _decrypt(row.fixture_ciphertext, _cipher_key(), _aad(row, original), MAX_FIXTURE_BYTES + 28)
        fixture = _typed_fixture(json.loads(raw))
        if not compare_digest(raw, canonical(fixture_json(fixture))) or not compare_digest(
                sha256(raw).hexdigest(), row.fixture_sha256):
            fail("assessment_admission_unavailable")
        _fixture_binding(fixture, row, original)
        return fixture
    except (ValueError, TypeError, RecursionError, OverflowError):
        fail("assessment_admission_unavailable")


def _result_digest(result):
    # Match the journal's PostgreSQL JSONB representation, including key order.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_catalog.encode(pg_catalog.sha256("
                       "pg_catalog.convert_to((%s::jsonb)::text,'UTF8')),'hex')",
                       [canonical(result).decode("utf-8")])
        return cursor.fetchone()[0]


@transaction.atomic
def issue_geographic_assessment_admission(*, admission, original, policy, fixture, monetary_basis):
    """Issue from trusted synthetic setup using the existing evaluator and pinned source."""
    from .submitted_aid import _catalog, _effective, _encrypt, _fixture_binding, _key, _policy_head, _residence_review
    from .submitted_geographic_policy import (
        ReferenceTaxReview, ReviewedGeographicMonetaryBasis, reference_tax_treatment_selected,
    )

    if connection.vendor != "postgresql":
        fail("assessment_admission_unavailable")
    app = original.application
    scope = (app.school_id, app.household_id, app.academic_year_id)
    School.objects.select_for_update().get(pk=app.school_id, is_active=True)
    if not live_durable_scope_records().filter(pk=admission.pk, school_id=scope[0],
            household_id=scope[1], academic_year_id=scope[2]).exists():
        fail("assessment_admission_unavailable")
    head = _policy_head(app.school_id, app.academic_year_id)
    if (head is None or head.pk != policy.pk or policy.plan_id != original.plan_id
            or not reference_tax_treatment_selected(policy.policy_payload)):
        fail("assessment_admission_unavailable")
    # Use the persisted policy for issuance and authenticate the frozen source.
    policy = head
    state = _effective(original, _key())
    typed = _typed_fixture(fixture_json(fixture))
    row = SyntheticGeographicAssessmentAdmission(scope=admission, submission=original,
        source_version=state["version"], source_decision=state["decision"], policy=policy, policy_revision=policy.revision,
        plan_id=original.plan_id, fixture_id=typed.fixture_id, fixture_revision=typed.fixture_revision,
        fixture_sha256=fixture_digest(typed))
    _fixture_binding(typed, row, original)
    residence = _residence_review(original, state, _key())
    if (state["withdrawn"] or residence is None or type(monetary_basis) is not ReviewedGeographicMonetaryBasis
            or type(monetary_basis.reference_tax_review) is not ReferenceTaxReview):
        fail("assessment_admission_unavailable")
    tax = monetary_basis.reference_tax_review
    if not SyntheticTaxWageReview.objects.filter(pk=tax.receipt_id, submission=original, policy=policy,
            source_version=state["version"], confirmation_digest=tax.review_digest,
            reviewed_at=tax.reviewed_at, tax_year=tax.tax_year).exists():
        fail("assessment_admission_unavailable")
    candidate = evaluate_geographic_assessment_candidate(payload=policy.policy_payload, fixture=typed,
        evidence=state, plan=policy.plan.as_plan(), basis=monetary_basis,
        residence_review_sha256=residence.evidence_authenticator, expected_fixture_sha256=row.fixture_sha256,
        expected_policy_sha256=policy.policy_sha256, at=timezone.now(), catalog=_catalog())
    if candidate.result["ready"] is not True:
        fail("assessment_admission_unavailable")
    row.expires_at = candidate.valid_until
    row.result_sha256 = _result_digest(candidate.result | {"schema": "synthetic-submitted-assessment-v4"})
    raw = canonical(fixture_json(typed))
    if len(raw) > MAX_FIXTURE_BYTES:
        fail("assessment_admission_unavailable")
    row.fixture_ciphertext = _encrypt(raw, _cipher_key(), _aad(row, original))
    row.save()
    return row


def current_assessment_admissions(original, state, policy):
    if state["withdrawn"] or policy is None or policy.plan_id != original.plan_id:
        return SyntheticGeographicAssessmentAdmission.objects.none()
    from .submitted_geographic_policy import reference_tax_treatment_selected

    if not reference_tax_treatment_selected(policy.policy_payload):
        return SyntheticGeographicAssessmentAdmission.objects.none()
    app = original.application
    scopes = live_durable_scope_records().filter(school_id=app.school_id, household_id=app.household_id,
                                                 academic_year_id=app.academic_year_id)
    admissions = SyntheticGeographicAssessmentAdmission.objects.filter(
        scope_id__in=scopes.values("id"), submission_id=original.pk,
        source_version=state["version"], source_decision_id=state["decision"].pk if state["decision"] else None,
        policy_id=policy.pk, policy_revision=policy.revision, plan_id=policy.plan_id)
    newer = admissions.filter(fixture_id=OuterRef("fixture_id"), fixture_revision__gt=OuterRef("fixture_revision"))
    return admissions.filter(revoked_at__isnull=True, expires_at__gt=timezone.now()).filter(~Exists(newer))


def admitted_assessment_fixture(original, state, policy, fixture_id, revision):
    row = current_assessment_admissions(original, state, policy).filter(
        fixture_id=fixture_id, fixture_revision=revision).first()
    if row is None:
        fail("assessment_admission_unavailable")
    return decode_assessment_admission(row, original)


def admitted_fixture_choices(original, state, policy):
    choices = []
    for row in current_assessment_admissions(original, state, policy).order_by("fixture_id", "fixture_revision"):
        try:
            decode_assessment_admission(row, original)
        except SubmittedAidError:
            continue
        choices.append({"fixture_id": row.fixture_id, "fixture_revision": row.fixture_revision,
                        "fixture_digest": row.fixture_sha256, "policy_id": row.policy_id,
                        "source_version": row.source_version})
    return choices
