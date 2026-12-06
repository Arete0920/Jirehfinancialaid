"""Explicit fictional policy and server-owned submitted evidence contracts."""
from copy import deepcopy
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import json
from re import fullmatch
from types import SimpleNamespace
from uuid import UUID

from .geographic_context import GEOGRAPHIC_CONTEXT
from .annual_school_plan import AnnualSchoolPlanError, allocated_family_education_cost, family_education_cost
from .assessment_contract import BucketCalculationRule, CandidateAssessmentError, CandidateAssessmentPolicy, _VERSION, calculate_candidate_assessment
from .buckets import AidBucket
from .hud_area_lookup import (
    FictionalHudAddressGeography, FictionalHudAreaCrosswalk, FictionalHudAreaRow, resolve_fictional_hud_area,
)
from .regional_need import (
    FictionalLivingAllowance, FictionalLivingAllowanceTable, FictionalRegionalNeedInput,
    FictionalRegionalNeedPolicy, calculate_fictional_regional_need,
)
from .synthetic_questionnaire_storage import FictionalQuestionnairePolicy
from .questionnaire_validation import QuestionnaireValidationError


BUCKETS = tuple(bucket.value for bucket in AidBucket)
PERMISSIONS = {"configure": "configure_synthetic_aid_policy", "assess": "assess_synthetic_submitted_aid",
               "decide": "decide_synthetic_student_aid"}
MAX_CENTS = 9223372036854775807
DETAILED_POLICY_SCHEMA = "synthetic-submitted-aid-policy-v3"
GEOGRAPHIC_POLICY_SCHEMA = "synthetic-submitted-aid-policy-v4"
DETAILED_POLICY_SCHEMAS = (DETAILED_POLICY_SCHEMA, GEOGRAPHIC_POLICY_SCHEMA)
_SECTIONS = ("income", "assets", "liabilities", "expenses")
_ROUNDING = ("FLOOR", "HALF_UP", "CEILING")


class SubmittedAidError(ValueError):
    """Stable codes only; financial values and reasons never enter diagnostics."""


def fail(code):
    raise SubmittedAidError("submitted_aid_" + code)


def exact(value, names):
    if type(value) is not dict or set(value) != set(names):
        fail("shape_invalid")


def integer(value, minimum=0, maximum=MAX_CENTS):
    if type(value) is not int or not minimum <= value <= maximum:
        fail("integer_invalid")
    return value


def uuid_value(value):
    if type(value) is not UUID or not value.int:
        fail("identifier_invalid")
    return value


def uuid_string(value):
    if type(value) is not str:
        fail("identifier_invalid")
    try:
        result = UUID(value)
    except ValueError:
        fail("identifier_invalid")
    if str(result) != value or not result.int:
        fail("identifier_invalid")
    return result


def version(value):
    if type(value) is not str or _VERSION.fullmatch(value) is None:
        fail("version_invalid")


def digest_value(value):
    if type(value) is not str or fullmatch(r"[0-9a-f]{64}", value) is None:
        fail("digest_invalid")


def instant(value):
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != timedelta(0):
        fail("time_invalid")
    return value


def canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        fail("shape_invalid")


def policy_digest(payload):
    validate_policy(payload)
    return sha256(canonical(payload)).hexdigest()


def published_detailed_treatment(payload, *, school_id, academic_year_id):
    """Resolve the exact staged treatment against its persisted school/year."""
    from .detailed_financial_treatment import detailed_treatment_from_payload

    if type(payload) is not dict or payload.get("schema") not in DETAILED_POLICY_SCHEMAS:
        fail("detailed_policy_required")
    uuid_value(school_id)
    uuid_value(academic_year_id)
    try:
        treatment = detailed_treatment_from_payload(
            payload["detailed_treatment"], expected_sha256=payload["detailed_treatment_sha256"],
            school_id=str(school_id), academic_year_id=str(academic_year_id),
        )
        financial = payload["financial"]
        if (treatment.reporting_year != financial["reporting_year"]
                or treatment.balance_date.isoformat() != financial["balance_date"]):
            fail("detailed_policy_attachment_mismatch")
    except (CandidateAssessmentError, KeyError, TypeError):
        fail("detailed_policy_attachment_invalid")
    return treatment


def validate_policy(payload):
    if type(payload) is dict and payload.get("schema") == GEOGRAPHIC_POLICY_SCHEMA:
        from .submitted_geographic_policy import published_geographic_basis, validate_reference_tax_treatment

        if payload.get("calculation_version") != "fictional-geographic-need-v1" or "geographic" not in payload:
            fail("geographic_policy_attachment_invalid")
        base = {key: value for key, value in payload.items() if key != "geographic"}
        base.update(schema=DETAILED_POLICY_SCHEMA, calculation_version="synthetic-arithmetic-v3")
        validate_policy(base)
        binding = base["detailed_treatment"]
        published_geographic_basis(payload["geographic"], school_id=uuid_string(binding["school_id"]),
                                   academic_year_id=uuid_string(binding["academic_year_id"]))
        validate_reference_tax_treatment(payload)
        return deepcopy(payload)
    if type(payload) is dict and payload.get("schema") == DETAILED_POLICY_SCHEMA:
        if (payload.get("calculation_version") != "synthetic-arithmetic-v3"
                or "detailed_treatment" not in payload or "detailed_treatment_sha256" not in payload):
            fail("detailed_policy_attachment_invalid")
        normalized = {key: value for key, value in payload.items()
                      if key not in ("detailed_treatment", "detailed_treatment_sha256")}
        normalized.update(schema="synthetic-submitted-aid-policy-v2",
                          calculation_version="synthetic-arithmetic-v2")
        validate_policy(normalized)
        detail = payload["detailed_treatment"]
        if type(detail) is not dict:
            fail("detailed_policy_attachment_invalid")
        published_detailed_treatment(payload, school_id=uuid_string(detail.get("school_id")),
                                    academic_year_id=uuid_string(detail.get("academic_year_id")))
        return deepcopy(payload)
    explicit_costs = type(payload) is dict and payload.get("schema") == "synthetic-submitted-aid-policy-v2"
    names = ("schema", "currency", "calculation_version", "financial", "need", "bucket_rules", "limits",
             "stacking", "unresolved_evidence", "budget_source", "context_max_age_seconds",
             "assessment_max_age_seconds", "adjustments", "permissions")
    exact(payload, names + (("household_costs",) if explicit_costs else ()))
    if (payload["schema"] not in ("synthetic-submitted-aid-policy-v1", "synthetic-submitted-aid-policy-v2")
            or payload["currency"] != "USD"
            or payload["calculation_version"] != ("synthetic-arithmetic-v2" if explicit_costs else "synthetic-arithmetic-v1")
            or payload["unresolved_evidence"] != "WITHHOLD_ALL"
            or payload["budget_source"] != "PINNED_PLAN_ANNUAL_AID_BUDGET"
            or payload["permissions"] != PERMISSIONS):
        fail("policy_invalid")
    if explicit_costs:
        exact(payload["household_costs"], ("discount_mode",))
        if payload["household_costs"]["discount_mode"] != "VERIFIED_PER_STUDENT_AMOUNTS":
            fail("policy_invalid")
    financial = payload["financial"]
    exact(financial, ("reporting_year", "balance_date", "min_cents", "max_cents", "categories"))
    integer(financial["reporting_year"], 1, 9999)
    integer(financial["min_cents"])
    integer(financial["max_cents"], financial["min_cents"])
    try:
        balance_date = date.fromisoformat(financial["balance_date"])
    except (TypeError, ValueError):
        fail("policy_invalid")
    if balance_date.isoformat() != financial["balance_date"] or balance_date.year != financial["reporting_year"]:
        fail("policy_invalid")
    exact(financial["categories"], _SECTIONS)
    for values in financial["categories"].values():
        if (type(values) is not list or not values or any(type(value) is not str or not value.strip() for value in values)
                or len(set(values)) != len(values)):
            fail("policy_invalid")
    need = payload["need"]
    exact(need, ("dataset_version", "dataset_year", "dataset_sha256", "crosswalk_sha256",
                 "income_contribution_bps", "asset_contribution_bps", "rounding"))
    version(need["dataset_version"])
    integer(need["dataset_year"], 1, 9999)
    digest_value(need["dataset_sha256"])
    digest_value(need["crosswalk_sha256"])
    integer(need["income_contribution_bps"], 0, 10000)
    integer(need["asset_contribution_bps"], 0, 10000)
    if need["rounding"] not in _ROUNDING:
        fail("policy_invalid")
    exact(payload["bucket_rules"], BUCKETS)
    for bucket, rule in payload["bucket_rules"].items():
        exact(rule, ("criterion_version", "basis_source", "numerator", "denominator", "rounding", "maximum_basis_cents",
                    "maximum_recommendation_cents", "maximum_award_cents", "maximum_evidence_age_seconds"))
        version(rule["criterion_version"])
        if rule["basis_source"] != ("DERIVED_REGIONAL_NEED_ALLOCATION" if bucket == "need" else "VERIFIED_FIXTURE_AMOUNT"):
            fail("policy_invalid")
        integer(rule["denominator"], 1, 1000000)
        integer(rule["numerator"], 0, rule["denominator"])
        if rule["rounding"] not in _ROUNDING:
            fail("policy_invalid")
        for name in ("maximum_basis_cents", "maximum_recommendation_cents", "maximum_award_cents"):
            integer(rule[name])
        integer(rule["maximum_evidence_age_seconds"], 1, 2147483647)
    exact(payload["limits"], ("student_review_ceiling_cents", "household_review_ceiling_cents",
                              "student_award_cap_cents", "household_award_cap_cents"))
    for value in payload["limits"].values():
        integer(value)
    stacking = payload["stacking"]
    exact(stacking, ("cost_basis", "mode", "allow_above_recommendation"))
    if (stacking["cost_basis"] not in ("NET_TUITION", "NET_TUITION_AND_REQUIRED_FEES")
            or stacking["mode"] not in ("SUM_WITHIN_COST", "SINGLE_NONZERO_BUCKET")
            or type(stacking["allow_above_recommendation"]) is not bool):
        fail("policy_invalid")
    for name in ("context_max_age_seconds", "assessment_max_age_seconds"):
        integer(payload[name], 1, 2147483647)
    exact(payload["adjustments"], ("allow_zero_release_from_historical_assessment",))
    if type(payload["adjustments"]["allow_zero_release_from_historical_assessment"]) is not bool:
        fail("policy_invalid")
    return deepcopy(payload)


def project_questionnaire_policy(payload, *, member_ids):
    """Project a reviewed fictional policy; callers must authorize scope and members.

    This does not select a saved revision, grant access, or enable live intake.
    Keep the reporting period and balance date from the same validated payload.
    """
    approved = validate_policy(payload)
    if type(member_ids) is not tuple or not member_ids:
        fail("fixture_invalid")
    for member in member_ids:
        uuid_string(member)
    if len(set(member_ids)) != len(member_ids):
        fail("fixture_invalid")
    financial = approved["financial"]
    policy = FictionalQuestionnairePolicy(
        financial["reporting_year"], financial["min_cents"], financial["max_cents"],
        tuple(tuple(financial["categories"][section]) for section in _SECTIONS),
        member_ids,
        detailed_treatment_sha256=(approved["detailed_treatment_sha256"]
                                   if approved["schema"] in DETAILED_POLICY_SCHEMAS else None),
    )
    return policy, date.fromisoformat(financial["balance_date"])


def validate_detailed_policy_attachment(payload, *, parent_policy_payload, parent_policy_id,
                                        expected_parent_sha256, expected_attachment_sha256,
                                        school_id, academic_year_id):
    """Draft-only bridge to the existing school/year policy publication contract.

    The caller must resolve the parent record and its digests from trusted
    immutable storage after authorization. This validates content/scope only;
    it does not publish, activate, authorize, assess, or permit submission.
    """
    from .detailed_financial_treatment import detailed_treatment_from_payload

    exact(payload, ("schema", "parent_policy_id", "parent_policy_sha256",
                    "treatment", "treatment_sha256"))
    if payload["schema"] != "fictional-detailed-treatment-attachment-v1":
        fail("detailed_policy_attachment_invalid")
    uuid_value(parent_policy_id)
    uuid_value(school_id)
    uuid_value(academic_year_id)
    for value in (expected_parent_sha256, expected_attachment_sha256,
                  payload["parent_policy_sha256"], payload["treatment_sha256"]):
        digest_value(value)
    if (type(parent_policy_payload) is not dict or parent_policy_payload.get("schema") in DETAILED_POLICY_SCHEMAS
            or uuid_string(payload["parent_policy_id"]) != parent_policy_id
            or payload["parent_policy_sha256"] != expected_parent_sha256
            or policy_digest(parent_policy_payload) != expected_parent_sha256):
        fail("detailed_policy_parent_mismatch")
    try:
        treatment = detailed_treatment_from_payload(
            payload["treatment"], expected_sha256=payload["treatment_sha256"],
            school_id=str(school_id), academic_year_id=str(academic_year_id),
        )
    except CandidateAssessmentError:
        fail("detailed_policy_attachment_invalid")
    financial = parent_policy_payload["financial"]
    if (treatment.reporting_year != financial["reporting_year"]
            or treatment.balance_date.isoformat() != financial["balance_date"]
            or sha256(canonical(payload)).hexdigest() != expected_attachment_sha256):
        fail("detailed_policy_attachment_mismatch")
    return treatment


def household_cost_supported(payload, student_count):
    """Expose the saved cost contract's capability without selecting a policy."""
    validate_policy(payload)
    if type(student_count) is not int or student_count < 1:
        fail("integer_invalid")
    if payload["schema"] in DETAILED_POLICY_SCHEMAS:
        return False  # Staged intake only; submitted assessment remains held.
    return payload["schema"] == "synthetic-submitted-aid-policy-v2" or student_count <= 2


@dataclass(frozen=True, slots=True, repr=False)
class SubmittedAidBucketEvidence:
    bucket: str
    criterion_version: str
    state: str
    source_id: UUID | None
    source_revision: int | None
    source_sha256: str | None
    bound_submission_version: int | None
    observed_at: datetime | None
    verified_at: datetime | None
    verified_by_user_id: int | None
    document_ids: tuple[UUID, ...]
    basis_cents: int | None


@dataclass(frozen=True, slots=True, repr=False)
class SubmittedAidStudent:
    selection_id: UUID
    grade_band_code: str
    allocated_sibling_discount_cents: int
    allocated_need_cents: int
    buckets: tuple[SubmittedAidBucketEvidence, ...]


@dataclass(frozen=True, slots=True, repr=False)
class SubmittedAidFixture:
    fixture_id: UUID
    fixture_revision: int
    school_id: UUID
    academic_year_id: UUID
    household_id: UUID
    application_id: UUID
    submission_id: UUID
    source_version: int
    policy_id: UUID
    plan_id: UUID
    context_source_id: UUID
    context_source_revision: int
    context_observed_at: datetime
    context_verified_at: datetime
    context_verified_by_user_id: int
    authorized_member_ids: tuple[str, ...]
    adults: int
    children: int
    geography: FictionalHudAddressGeography
    crosswalk: FictionalHudAreaCrosswalk
    allowance_table: FictionalLivingAllowanceTable
    students: tuple[SubmittedAidStudent, ...]


def _json_value(value):
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return instant(value).isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def fixture_json(fixture):
    if type(fixture) is not SubmittedAidFixture:
        fail("fixture_invalid")
    return _json_value(asdict(fixture))


def fixture_digest(fixture):
    return sha256(canonical(fixture_json(fixture))).hexdigest()


def _parse_time(value):
    if type(value) is not str:
        fail("time_invalid")
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        fail("time_invalid")
    return instant(result)


def fixture_from_json(value):
    exact(value, (field.name for field in fields(SubmittedAidFixture)))
    data = deepcopy(value)
    for name in ("fixture_id", "school_id", "academic_year_id", "household_id", "application_id", "submission_id",
                 "policy_id", "plan_id", "context_source_id"):
        data[name] = uuid_string(data[name])
    for name in ("context_observed_at", "context_verified_at"):
        data[name] = _parse_time(data[name])
    if type(data["authorized_member_ids"]) is not list or type(data["students"]) is not list:
        fail("fixture_invalid")
    data["authorized_member_ids"] = tuple(data["authorized_member_ids"])
    students = []
    for student in data["students"]:
        exact(student, (field.name for field in fields(SubmittedAidStudent)))
        student["selection_id"] = uuid_string(student["selection_id"])
        if type(student["buckets"]) is not list:
            fail("fixture_invalid")
        buckets = []
        for evidence in student["buckets"]:
            exact(evidence, (field.name for field in fields(SubmittedAidBucketEvidence)))
            if evidence["source_id"] is not None:
                evidence["source_id"] = uuid_string(evidence["source_id"])
            for name in ("observed_at", "verified_at"):
                if evidence[name] is not None:
                    evidence[name] = _parse_time(evidence[name])
            if type(evidence["document_ids"]) is not list:
                fail("fixture_invalid")
            evidence["document_ids"] = tuple(uuid_string(item) for item in evidence["document_ids"])
            buckets.append(SubmittedAidBucketEvidence(**evidence))
        student["buckets"] = tuple(buckets)
        students.append(SubmittedAidStudent(**student))
    data["students"] = tuple(students)
    exact(data["geography"], (field.name for field in fields(FictionalHudAddressGeography)))
    data["geography"] = FictionalHudAddressGeography(**data["geography"])
    crosswalk = data["crosswalk"]
    exact(crosswalk, ("hud_fiscal_year", "rows"))
    if type(crosswalk["rows"]) is not list:
        fail("fixture_invalid")
    for row in crosswalk["rows"]:
        exact(row, ("geography_code", "area_code"))
    data["crosswalk"] = FictionalHudAreaCrosswalk(crosswalk["hud_fiscal_year"], tuple(FictionalHudAreaRow(**row) for row in crosswalk["rows"]))
    table = data["allowance_table"]
    exact(table, ("dataset_version", "dataset_year", "allowances"))
    if type(table["allowances"]) is not list:
        fail("fixture_invalid")
    for row in table["allowances"]:
        exact(row, ("region_code", "adults", "children", "annual_cents"))
    data["allowance_table"] = FictionalLivingAllowanceTable(table["dataset_version"], table["dataset_year"],
        tuple(FictionalLivingAllowance(**row) for row in table["allowances"]))
    return SubmittedAidFixture(**data)


def _evidence_state(row, *, rule, fixture, documents, at, context_stale):
    if type(row) is not SubmittedAidBucketEvidence or row.criterion_version != rule["criterion_version"]:
        fail("evidence_invalid")
    if row.state not in ("ready", "missing", "unverified", "ineligible") or type(row.document_ids) is not tuple:
        fail("evidence_invalid")
    if len(set(row.document_ids)) != len(row.document_ids) or any(str(uuid_value(item)) not in documents for item in row.document_ids):
        fail("evidence_scope_mismatch")
    if row.state == "missing":
        if row.document_ids or any(getattr(row, name) is not None for name in ("source_id", "source_revision", "source_sha256",
                "bound_submission_version", "observed_at", "verified_at", "verified_by_user_id", "basis_cents")):
            fail("evidence_invalid")
        return "missing", None
    uuid_value(row.source_id)
    integer(row.source_revision, 1)
    digest_value(row.source_sha256)
    integer(row.bound_submission_version, 1, fixture.source_version)
    observed = instant(row.observed_at)
    if observed > at:
        fail("evidence_invalid")
    if row.state == "unverified":
        if any(item is not None for item in (row.verified_at, row.verified_by_user_id, row.basis_cents)):
            fail("evidence_invalid")
    else:
        if not observed <= instant(row.verified_at) <= at:
            fail("evidence_invalid")
        integer(row.verified_by_user_id, 1)
        if row.state == "ineligible" or row.bucket == "need":
            if row.basis_cents is not None:
                fail("evidence_invalid")
        else:
            integer(row.basis_cents)
    expires = observed + timedelta(seconds=rule["maximum_evidence_age_seconds"])
    stale = context_stale or row.bound_submission_version < fixture.source_version or expires <= at
    return "stale" if stale else row.state, expires


def evaluate_fixture(*, payload, fixture, evidence, plan, at, catalog):
    """Expose stable failures from the existing financial calculation contracts."""
    from .saved_fictional_need import SavedFictionalNeedError

    try:
        return _evaluate_fixture(payload=payload, fixture=fixture, evidence=evidence, plan=plan, at=at, catalog=catalog)
    except (CandidateAssessmentError, SavedFictionalNeedError, QuestionnaireValidationError, AnnualSchoolPlanError):
        raise SubmittedAidError("submitted_aid_calculation_unavailable") from None


def detailed_candidate_source_digest(*, fixture, evidence, attachment_sha256):
    """Content identity for authorized fictional source evidence, not a signature.

    This value is for a private verification fixture, not a public API or
    a substitute for independently verified evidence and staff authority.
    """
    if type(fixture) is not SubmittedAidFixture:
        fail("fixture_invalid")
    digest_value(attachment_sha256)
    if type(evidence) is not dict or any(name not in evidence for name in (
            "answers", "children", "documents", "school_questions")):
        fail("detailed_candidate_source_invalid")
    answers = evidence["answers"]
    if (type(answers) is not dict or "financial_profile" not in answers
            or any(answers.get(section) for section in _SECTIONS)
            or set(answers) - {*_SECTIONS, "financial_profile", "household", "school_questions"}):
        fail("detailed_candidate_source_invalid")
    for name in ("children", "documents", "school_questions"):
        if type(evidence[name]) is not list:
            fail("detailed_candidate_source_invalid")
    scope = {name: str(uuid_value(getattr(fixture, name))) for name in (
        "school_id", "academic_year_id", "household_id", "application_id",
        "submission_id", "policy_id", "plan_id",
    )}
    return sha256(canonical({
        "schema": "fictional-detailed-candidate-source-v1",
        "scope": scope, "source_version": integer(fixture.source_version, 1),
        "attachment_sha256": attachment_sha256,
        "evidence": {name: evidence[name] for name in (
            "answers", "children", "documents", "school_questions")},
    })).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class DetailedSubmittedCandidate:
    result: dict
    valid_until: datetime
    derived: dict
    requires_school_authorization: bool = True


def evaluate_detailed_submitted_candidate(*, payload, attachment, expected_policy_sha256,
                                         expected_attachment_sha256, fixture,
                                         expected_fixture_sha256, expected_source_sha256,
                                         evidence, plan, at, catalog):
    """Reuse the five-bucket evaluator for an isolated detailed candidate.

    The caller must supply independently established digests, exact frozen
    evidence, scoped verified fixtures and the plan. No application or award
    record is written, no authority is granted, and the candidate's schema
    cannot be used as a published submitted-assessment result.
    """
    from .detailed_financial_treatment import project_detailed_finances

    try:
        digest_value(expected_fixture_sha256)
        digest_value(expected_source_sha256)
        if not compare_digest(fixture_digest(fixture), expected_fixture_sha256):
            fail("fixture_changed")
        treatment = validate_detailed_policy_attachment(
            attachment, parent_policy_payload=payload, parent_policy_id=fixture.policy_id,
            expected_parent_sha256=expected_policy_sha256,
            expected_attachment_sha256=expected_attachment_sha256,
            school_id=fixture.school_id, academic_year_id=fixture.academic_year_id,
        )
        source_digest = detailed_candidate_source_digest(
            fixture=fixture, evidence=evidence, attachment_sha256=expected_attachment_sha256)
        if not compare_digest(source_digest, expected_source_sha256):
            fail("detailed_candidate_source_changed")
        # A ready current need-evidence assertion must identify these exact
        # answers, documents, source version and treatment. Older assertions
        # remain stale under the existing evaluator, never a current basis.
        for student in fixture.students:
            if type(student) is not SubmittedAidStudent or type(student.buckets) is not tuple:
                fail("evidence_invalid")
            for row in student.buckets:
                if type(row) is not SubmittedAidBucketEvidence:
                    fail("evidence_invalid")
                if (row.bucket == "need" and row.state in ("ready", "ineligible")
                        and row.bound_submission_version == fixture.source_version
                        and row.source_sha256 != source_digest):
                    fail("detailed_candidate_source_changed")
        profile = evidence["answers"]["financial_profile"]
        totals = project_detailed_finances(
            profile=profile, policy=treatment,
            expected_policy_sha256=attachment["treatment_sha256"],
            school_id=str(fixture.school_id), academic_year_id=str(fixture.academic_year_id),
            sources_distinct=profile.get("circumstances", {}).get("sources_distinct") == "YES",
        )
        result, valid_until, derived = _evaluate_fixture(
            payload=payload, fixture=fixture, evidence=evidence, plan=plan, at=at,
            catalog=catalog, detailed_totals=totals,
        )
    except (CandidateAssessmentError, QuestionnaireValidationError, AnnualSchoolPlanError,
            TypeError, KeyError, AttributeError):
        raise SubmittedAidError("submitted_aid_detailed_candidate_unavailable") from None
    result = {**result, "schema": "fictional-detailed-submitted-candidate-v1"}
    return DetailedSubmittedCandidate(result, valid_until, {
        **derived, "source_sha256": source_digest,
        "attachment_sha256": expected_attachment_sha256,
        "treatment_sha256": attachment["treatment_sha256"],
    })


def published_detailed_source_digest(*, payload, fixture, evidence):
    """Bind a verified need assertion to the immutable published policy and case."""
    if payload.get("schema") != DETAILED_POLICY_SCHEMA:
        fail("detailed_policy_required")
    # Keep the earlier candidate digest stable. Domain-separate the published
    # source and bind the complete V3 policy rather than an interim attachment.
    source = detailed_candidate_source_digest(
        fixture=fixture, evidence=evidence, attachment_sha256=policy_digest(payload))
    binding = {"schema": "fictional-published-detailed-source-v1",
               "policy_sha256": policy_digest(payload), "source_sha256": source}
    if GEOGRAPHIC_CONTEXT in evidence:
        binding |= {"schema": "fictional-published-detailed-source-v2",
                    GEOGRAPHIC_CONTEXT: evidence[GEOGRAPHIC_CONTEXT]}
    return sha256(canonical(binding)).hexdigest()


def evaluate_published_detailed_fixture(*, payload, fixture, evidence, plan, at, catalog):
    """Pure replay of a pinned V3 source; caller establishes actor authority."""
    from .detailed_financial_treatment import project_detailed_finances

    try:
        treatment = published_detailed_treatment(
            payload, school_id=fixture.school_id, academic_year_id=fixture.academic_year_id)
        digest = published_detailed_source_digest(payload=payload, fixture=fixture, evidence=evidence)
        for student in fixture.students:
            if type(student) is not SubmittedAidStudent or type(student.buckets) is not tuple:
                fail("evidence_invalid")
            for row in student.buckets:
                if type(row) is not SubmittedAidBucketEvidence:
                    fail("evidence_invalid")
                if (row.bucket == "need" and row.state in ("ready", "ineligible")
                        and row.bound_submission_version == fixture.source_version
                        and (row.source_sha256 != digest or not row.document_ids)):
                    fail("detailed_candidate_source_changed")
        profile = evidence["answers"]["financial_profile"]
        totals = project_detailed_finances(
            profile=profile, policy=treatment, expected_policy_sha256=payload["detailed_treatment_sha256"],
            school_id=str(fixture.school_id), academic_year_id=str(fixture.academic_year_id),
            sources_distinct=profile.get("circumstances", {}).get("sources_distinct") == "YES")
        result, valid_until, derived = _evaluate_fixture(
            payload=payload, fixture=fixture, evidence=evidence, plan=plan, at=at,
            catalog=catalog, detailed_totals=totals)
        return result, valid_until, {**derived, "source_sha256": digest,
                                    "treatment_sha256": payload["detailed_treatment_sha256"]}
    except (CandidateAssessmentError, QuestionnaireValidationError, AnnualSchoolPlanError,
            TypeError, KeyError, AttributeError):
        raise SubmittedAidError("submitted_aid_detailed_calculation_unavailable") from None


def needs_geographic_policy(evidence):
    return (GEOGRAPHIC_CONTEXT in evidence
            or "residential_zip5" in evidence["answers"].get("financial_profile", {}).get("housing", {}))


def evaluate_geographic_assessment_candidate(*, payload, fixture, evidence, plan, basis,
                                             residence_review_sha256, expected_fixture_sha256,
                                             expected_policy_sha256, at, catalog):
    """Evaluate all five categories using reviewed fictional geographic inputs.

    No persistence or award authority. The caller establishes current case,
    residence and verifier authority.
    """
    if type(payload) is not dict or payload.get("schema") != GEOGRAPHIC_POLICY_SCHEMA:
        fail("geographic_policy_required")
    try:
        result, valid_until, derived = _evaluate_fixture(
            payload=payload, fixture=fixture, evidence=evidence, plan=plan, at=at,
            catalog=catalog, geographic_review=(basis, residence_review_sha256,
                                               expected_fixture_sha256, expected_policy_sha256))
        from .submitted_geographic_policy import geographic_monetary_basis_payload, geographic_monetary_source_digest

        review = {"schema": "fictional-geographic-assessment-review-v1",
            "fixture_sha256": expected_fixture_sha256, "policy_sha256": expected_policy_sha256,
            "residence_review_sha256": residence_review_sha256, "assessed_at": at.isoformat(),
            "source_sha256": geographic_monetary_source_digest(
                payload=payload, fixture=fixture, evidence=evidence, plan=plan, basis=basis,
                residence_review_sha256=residence_review_sha256),
            "basis": geographic_monetary_basis_payload(payload=payload, fixture=fixture, evidence=evidence, basis=basis)}
        return DetailedSubmittedCandidate(result, valid_until, {**derived, "geographic_review": review})
    except (CandidateAssessmentError, QuestionnaireValidationError, AnnualSchoolPlanError,
            TypeError, KeyError, AttributeError):
        raise SubmittedAidError("submitted_aid_geographic_calculation_unavailable") from None


def replay_geographic_assessment_candidate(*, payload, fixture, evidence, plan, review,
                                           residence_review_sha256, expected_fixture_sha256,
                                           expected_policy_sha256, at, catalog):
    """Recompute the candidate from canonical review inputs and independent pins.

    The caller must authenticate the review record, source, and residence receipt.
    A matching replay does not itself authorize an assessment or award.
    """
    from .submitted_geographic_policy import geographic_monetary_basis_from_payload

    exact(review, ("schema", "fixture_sha256", "policy_sha256", "residence_review_sha256",
                   "assessed_at", "source_sha256", "basis"))
    if (review["schema"] != "fictional-geographic-assessment-review-v1"
            or review["fixture_sha256"] != expected_fixture_sha256
            or review["policy_sha256"] != expected_policy_sha256
            or review["residence_review_sha256"] != residence_review_sha256
            or review["assessed_at"] != instant(at).isoformat()):
        fail("geographic_review_binding_mismatch")
    digest_value(review["source_sha256"])
    try:
        basis = geographic_monetary_basis_from_payload(review["basis"], payload=payload,
            fixture=fixture, evidence=evidence)
        result = evaluate_geographic_assessment_candidate(payload=payload, fixture=fixture,
            evidence=evidence, plan=plan, basis=basis, residence_review_sha256=residence_review_sha256,
            expected_fixture_sha256=expected_fixture_sha256, expected_policy_sha256=expected_policy_sha256,
            at=at, catalog=catalog)
        if not compare_digest(canonical(review), canonical(result.derived["geographic_review"])):
            fail("geographic_review_binding_mismatch")
        return result
    except (CandidateAssessmentError, QuestionnaireValidationError, AnnualSchoolPlanError,
            TypeError, KeyError, AttributeError):
        raise SubmittedAidError("submitted_aid_geographic_calculation_unavailable") from None


def _evaluate_fixture(*, payload, fixture, evidence, plan, at, catalog,
                      detailed_totals=None, geographic_review=None):
    """Recompute exact recommendations from submitted answers and explicit allocations."""
    from .saved_fictional_need import _financial_totals

    validate_policy(payload)
    geographic = payload["schema"] == GEOGRAPHIC_POLICY_SCHEMA
    detailed = payload["schema"] in DETAILED_POLICY_SCHEMAS
    if geographic:
        if geographic_review is None or detailed_totals is not None:
            fail("geographic_financial_evidence_required")
    elif geographic_review is not None:
        fail("geographic_policy_required")
    elif detailed and detailed_totals is None:
        fail("detailed_policy_assessment_held")
    if detailed_totals is not None and needs_geographic_policy(evidence):
        fail("regional_need_residential_policy_unavailable")
    instant(at)
    if type(fixture) is not SubmittedAidFixture:
        fail("fixture_invalid")
    for name in ("fixture_id", "school_id", "academic_year_id", "household_id", "application_id", "submission_id",
                 "policy_id", "plan_id", "context_source_id"):
        uuid_value(getattr(fixture, name))
    for name in ("fixture_revision", "source_version", "context_source_revision", "context_verified_by_user_id", "adults"):
        integer(getattr(fixture, name), 1)
    integer(fixture.children)
    if (type(fixture.authorized_member_ids) is not tuple or not fixture.authorized_member_ids
            or len(set(fixture.authorized_member_ids)) != len(fixture.authorized_member_ids)):
        fail("fixture_invalid")
    for member in fixture.authorized_member_ids:
        uuid_string(member)
    if not instant(fixture.context_observed_at) <= instant(fixture.context_verified_at) <= at:
        fail("fixture_invalid")
    context_until = fixture.context_observed_at + timedelta(seconds=payload["context_max_age_seconds"])
    if type(fixture.students) is not tuple or not fixture.students or len(fixture.students) > fixture.children:
        fail("fixture_invalid")
    if not detailed and not household_cost_supported(payload, len(fixture.students)):
        fail("household_cost_policy_required")
    selected = {child["selection_id"] for child in evidence["children"]}
    students = sorted(fixture.students, key=lambda row: str(row.selection_id))
    if (any(type(row) is not SubmittedAidStudent for row in students)
            or len({row.selection_id for row in students}) != len(students)
            or {str(uuid_value(row.selection_id)) for row in students} != selected):
        fail("selection_mismatch")
    rates = {band.code: band.tuition_cents for band in plan.grade_bands}
    for row in students:
        if type(row.grade_band_code) is not str or row.grade_band_code not in rates:
            fail("grade_invalid")
        integer(row.allocated_sibling_discount_cents, 0, rates[row.grade_band_code])
        integer(row.allocated_need_cents, 0, rates[row.grade_band_code] - row.allocated_sibling_discount_cents)
    grades = tuple(row.grade_band_code for row in students)
    explicit_costs = detailed or payload["schema"] == "synthetic-submitted-aid-policy-v2"
    cost = (allocated_family_education_cost(plan, grades, tuple(row.allocated_sibling_discount_cents for row in students))
            if explicit_costs else family_education_cost(plan, grades))
    if sum(row.allocated_sibling_discount_cents for row in students) != cost.discount_cents:
        fail("discount_allocation_invalid")
    if geographic:
        from .submitted_geographic_policy import evaluate_geographic_monetary_candidate

        basis, residence_digest, fixture_sha, policy_sha = geographic_review
        need = evaluate_geographic_monetary_candidate(
            payload=payload, fixture=fixture, evidence=evidence, plan=plan, basis=basis,
            residence_review_sha256=residence_digest, expected_fixture_sha256=fixture_sha,
            expected_policy_sha256=policy_sha, at=at)
        if need.net_tuition_cents != cost.net_tuition_cents:
            fail("geographic_tuition_mismatch")
        totals = {"income": basis.income_cents, "assets": basis.assets_cents,
                  "liabilities": basis.deductible_liabilities_cents, "expenses": 0}
    else:
        policy, balance_date = project_questionnaire_policy(payload, member_ids=fixture.authorized_member_ids)
        if detailed_totals is None:
            totals = _financial_totals(evidence["answers"], catalog=catalog,
                context=SimpleNamespace(questionnaire_policy=policy, balance_date=balance_date))
        else:
            # Private path reached only through the candidate's validated
            # projection. Never combine legacy rows with detailed balances.
            totals = {"income": detailed_totals.income_cents, "assets": detailed_totals.assets_cents,
                      "liabilities": detailed_totals.deductible_liabilities_cents, "expenses": 0}
        need_policy = payload["need"]
        region = resolve_fictional_hud_area(geography=fixture.geography, crosswalk=fixture.crosswalk,
            expected_hud_fiscal_year=need_policy["dataset_year"], expected_crosswalk_sha256=need_policy["crosswalk_sha256"])
        need = calculate_fictional_regional_need(inputs=FictionalRegionalNeedInput(region, fixture.adults, fixture.children, True,
            totals["income"], totals["assets"], totals["liabilities"], cost.net_tuition_cents), table=fixture.allowance_table,
            policy=FictionalRegionalNeedPolicy(**{name: need_policy[name] for name in ("dataset_version", "dataset_year",
                "dataset_sha256", "income_contribution_bps", "asset_contribution_bps", "rounding")}),
            allow_zero_tuition=explicit_costs)
    if sum(row.allocated_need_cents for row in students) != need.unmet_tuition_cents:
        fail("need_allocation_invalid")
    rules = payload["bucket_rules"]
    calculation_policy = CandidateAssessmentPolicy(str(fixture.school_id), str(fixture.academic_year_id), "fixture-evaluation-v1",
        tuple(BucketCalculationRule(AidBucket(bucket), **{key: rules[bucket][key] for key in ("numerator", "denominator",
            "rounding", "maximum_basis_cents", "maximum_recommendation_cents")}) for bucket in BUCKETS),
        payload["limits"]["student_review_ceiling_cents"])
    documents = {item["id"] for item in evidence["documents"]}
    output, expirations = [], [at + timedelta(seconds=payload["assessment_max_age_seconds"]), context_until]
    for student in students:
        if (type(student.buckets) is not tuple or len(student.buckets) != len(BUCKETS)
                or any(type(row) is not SubmittedAidBucketEvidence for row in student.buckets)
                or {row.bucket for row in student.buckets} != set(BUCKETS)):
            fail("evidence_invalid")
        rows = {row.bucket: row for row in student.buckets}
        states, bases = {}, {}
        for bucket in BUCKETS:
            state, expiry = _evidence_state(rows[bucket], rule=rules[bucket], fixture=fixture, documents=documents,
                at=at, context_stale=context_until <= at)
            states[bucket] = state
            if expiry is not None:
                expirations.append(expiry)
            if state == "ready":
                basis = student.allocated_need_cents if bucket == "need" else rows[bucket].basis_cents
                if basis > rules[bucket]["maximum_basis_cents"]:
                    fail("basis_exceeds_cap")
                bases[AidBucket(bucket)] = basis
        ready = all(state == "ready" for state in states.values())
        calculated = calculate_candidate_assessment(policy=calculation_policy, school_id=str(fixture.school_id),
            academic_year_id=str(fixture.academic_year_id), basis_cents_by_bucket=bases) if ready else None
        recommendations = {row.bucket.value: row.recommendation_cents for row in calculated.lines} if calculated else {}
        net = rates[student.grade_band_code] - student.allocated_sibling_discount_cents
        ceiling = net + (plan.required_fee_cents if payload["stacking"]["cost_basis"] == "NET_TUITION_AND_REQUIRED_FEES" else 0)
        output.append({"selection_id": str(student.selection_id), "tuition_cents": rates[student.grade_band_code],
            "sibling_discount_cents": student.allocated_sibling_discount_cents, "required_fee_cents": plan.required_fee_cents,
            "cost_ceiling_cents": ceiling, "ready": ready, "buckets": [{"bucket": bucket, "state": states[bucket],
                "recommendation_cents": recommendations.get(bucket)} for bucket in BUCKETS],
            "recommendation_cents": calculated.total_recommendation_cents if calculated else None})
    ready = all(student["ready"] for student in output)
    total = sum(student["recommendation_cents"] for student in output) if ready else None
    if ready and total > payload["limits"]["household_review_ceiling_cents"]:
        fail("household_review_cap")
    if not ready:
        for student in output:
            student["recommendation_cents"] = None
            for bucket in student["buckets"]:
                bucket["recommendation_cents"] = None
    result_schema = ("fictional-geographic-submitted-candidate-v1" if geographic else
                     "synthetic-submitted-assessment-v3" if detailed else
                     "synthetic-submitted-assessment-v2" if explicit_costs else "synthetic-submitted-assessment-v1")
    result = {"schema": result_schema,
        "source_version": fixture.source_version,
        "policy_sha256": policy_digest(payload), "plan_id": str(fixture.plan_id), "school_budget_cents": plan.annual_aid_budget_cents,
        "ready": ready, "students": output, "household_recommendation_cents": total}
    valid_until = min(expirations) if ready else at + timedelta(seconds=payload["assessment_max_age_seconds"])
    if geographic:
        policy_end = datetime.combine(date.fromisoformat(payload["geographic"]["terms"]["effective_until"]),
                                      datetime.min.time(), tzinfo=timezone.utc)
        valid_until = min(valid_until, policy_end)
        return result, valid_until, {"financial_totals": totals, "regional_need": asdict(need.regional),
                                     "geographic_need": asdict(need) | {"on": need.on.isoformat()}}
    return result, valid_until, {"financial_totals": totals, "regional_need": asdict(need)}
