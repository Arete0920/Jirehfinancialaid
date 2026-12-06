"""Admit versioned geographic inputs from a published fictional policy and frozen case."""

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
import json
from types import SimpleNamespace
from uuid import UUID

from .annual_school_plan import allocated_family_education_cost
from .assessment_contract import CandidateAssessmentError
from .detailed_financial_treatment import DetailedFinancialComponent, project_detailed_finances_with_components
from .geographic_context import GEOGRAPHIC_CONTEXT, validate_frozen_geographic_context
from .geographic_need import (
    ApprovedDeduction, ExpenseCategory, GeographicAllowance, GeographicAllowanceBreakdown,
    _breakdown_index, calculate_geographic_need, geographic_policy_from_payload,
)
from .hud_safmr import (
    FY2027_DATASET_VERSION, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256,
    FY2027_EFFECTIVE_FROM, FY2027_EFFECTIVE_UNTIL, FY2027_NORMALIZED_SCHEMA, FY2027_WORKBOOK_SHA256,
)
from .household_declarations import validate_household_declaration_shape
from .regional_need import (
    FictionalLivingAllowance, FictionalLivingAllowanceTable, FictionalRegionalNeedInput, _living_allowance_index,
)
from .submitted_aid_policy import (
    BUCKETS, GEOGRAPHIC_POLICY_SCHEMA, SubmittedAidBucketEvidence, SubmittedAidError, SubmittedAidFixture,
    SubmittedAidStudent, _evidence_state, canonical, detailed_candidate_source_digest, digest_value, exact, fail,
    fixture_digest, instant, integer, policy_digest, published_detailed_treatment, uuid_string, uuid_value, version,
)


_HUD_PIN = {
    "dataset_version": FY2027_DATASET_VERSION,
    "dataset_schema": FY2027_NORMALIZED_SCHEMA,
    "workbook_sha256": FY2027_WORKBOOK_SHA256,
    "extract_sha256": FY2027_DEMO_SHA256,
}
_HOUSING_CATEGORIES = sorted((ExpenseCategory.SHELTER, ExpenseCategory.BASIC_UTILITIES))
# This exact immutable terms version opts into a bounded reference-year
# treatment; other versions retain their existing legacy acceptance contract.
REFERENCE_TAX_TERMS_VERSION = "fictional-geographic-reference-tax-2025-line22-v1"
REFERENCE_TAX_YEAR = 2025
_REFERENCE_REPORTING_YEAR = 2026
_REFERENCE_ITEM = "form-1040-2025-line22"
_TYPED_TAX_CATEGORY = "FICTIONAL_TAX_WAGE"


def reference_tax_treatment_selected(payload):
    return (payload.get("schema") == GEOGRAPHIC_POLICY_SCHEMA
            and payload["geographic"]["terms"]["version"] == REFERENCE_TAX_TERMS_VERSION)


def validate_reference_tax_treatment(payload):
    if reference_tax_treatment_selected(payload):
        terms = payload["geographic"]["terms"]
        if (payload["financial"]["reporting_year"] != _REFERENCE_REPORTING_YEAR
                or terms["tax_categories"] != [ExpenseCategory.FEDERAL_INCOME_TAX.value]
                or terms["additional_categories"] != []):
            fail("geographic_reference_tax_policy_invalid")



def published_geographic_basis(payload, *, school_id, academic_year_id):
    """Validate the exact component table, independent aggregate and HUD references."""
    exact(payload, ("terms", "terms_sha256", "housing", "aggregate_rows", "components"))
    housing = payload["housing"]
    exact(housing, (*_HUD_PIN, "bedrooms"))
    bedrooms = integer(housing["bedrooms"], 0, 4)
    if any(housing[key] != value for key, value in _HUD_PIN.items()):
        fail("geographic_hud_dataset_mismatch")
    if type(payload["aggregate_rows"]) is not list or type(payload["components"]) is not list:
        fail("geographic_policy_attachment_invalid")
    try:
        terms = geographic_policy_from_payload(
            payload["terms"], school_id=str(school_id), academic_year_id=str(academic_year_id),
            expected_sha256=payload["terms_sha256"],
        )
        table = FictionalLivingAllowanceTable(terms.regional.dataset_version, terms.regional.dataset_year,
            tuple(FictionalLivingAllowance(*row) for row in payload["aggregate_rows"] if type(row) is list))
        if len(table.allowances) != len(payload["aggregate_rows"]):
            fail("geographic_policy_attachment_invalid")
        aggregate = _living_allowance_index(table, terms.regional)
        breakdowns = tuple(_component_row(row) for row in payload["components"])
        component_digest, components = _breakdown_index(breakdowns)
    except SubmittedAidError:
        raise
    except (CandidateAssessmentError, TypeError, ValueError):
        fail("geographic_policy_attachment_invalid")
    if (not compare_digest(component_digest, terms.allowance_breakdown_sha256)
            or aggregate != {key: row[2] for key, row in components.items()}):
        fail("geographic_allowance_mismatch")
    if not FY2027_EFFECTIVE_FROM <= terms.effective_from < terms.effective_until <= FY2027_EFFECTIVE_UNTIL:
        fail("geographic_policy_period_invalid")

    # The bounded fixture supports a single HUD area. The housing component
    # covers utilities included in gross rent, so another line cannot deduct them.
    hud, = FY2027_DEMO_ROWS
    housing_cents = hud.monthly_cents[bedrooms] * 12
    expected = [_HOUSING_CATEGORIES, housing["dataset_version"], housing["extract_sha256"], housing_cents]
    for (region, _, _), (rows, _, _) in components.items():
        if (region != hud.hud_area or expected not in rows
                or any(row != expected for row in rows if row[1] == FY2027_DATASET_VERSION)):
            fail("geographic_housing_allowance_mismatch")
    return terms, components, housing_cents


def _component_row(row):
    exact(row, ("region_code", "adults", "children", "allowances"))
    if type(row["allowances"]) is not list:
        fail("geographic_policy_attachment_invalid")
    allowances = []
    for item in row["allowances"]:
        exact(item, ("dataset_version", "dataset_sha256", "annual_cents", "categories"))
        if type(item["categories"]) is not list:
            fail("geographic_policy_attachment_invalid")
        allowances.append(GeographicAllowance(item["dataset_version"], item["dataset_sha256"], item["annual_cents"],
            tuple(ExpenseCategory(value) for value in item["categories"])))
    return GeographicAllowanceBreakdown(row["region_code"], row["adults"], row["children"], tuple(allowances))


def select_geographic_allowance(payload, *, school_id, academic_year_id, context, on):
    """Match the already scoped and reviewed residence to the saved policy data."""
    terms, components, housing_cents = published_geographic_basis(
        payload, school_id=school_id, academic_year_id=academic_year_id,
    )
    if type(on) is not date or not terms.effective_from <= on < terms.effective_until:
        fail("geographic_policy_out_of_period")
    reference = context["residence"]["hud_reference"]
    if reference is None:
        fail("geographic_hud_dataset_mismatch")
    if any(reference[key] != payload["housing"][key] for key in _HUD_PIN):
        fail("geographic_hud_dataset_mismatch")
    bedrooms = payload["housing"]["bedrooms"]
    if reference["gross_monthly_cents_by_bedroom"][bedrooms] * 12 != housing_cents:
        fail("geographic_housing_allowance_mismatch")
    household = context["household"]
    key = (reference["area"], household["resident_adults"], household["resident_dependents"])
    if key not in components:
        fail("geographic_household_allowance_unavailable")
    _, _, total_cents = components[key]
    return {
        "housing_annual_cents": housing_cents, "allowance_annual_cents": total_cents,
        "bedrooms": bedrooms, "housing_dataset_version": reference["dataset_version"],
        "allowance_dataset_version": terms.regional.dataset_version,
    }


@dataclass(frozen=True, slots=True, repr=False)
class GeographicDeductionDocument:
    """Exact frozen fictional document cited for one reviewed deduction."""

    source_item_id: str
    document_id: UUID
    document_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class ReferenceTaxLine:
    logical_form_id: UUID
    document_id: UUID
    document_revision: int
    document_sha256: str
    member_ids: tuple[UUID, ...]
    line: str
    reported_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class ReferenceTaxReview:
    receipt_id: UUID
    review_digest: str
    reviewed_at: datetime
    tax_year: int
    lines: tuple[ReferenceTaxLine, ...]


@dataclass(frozen=True, slots=True, repr=False)
class ReviewedGeographicMonetaryBasis:
    """Explicit fictional review inputs; constructing this is not verification."""

    income_cents: int
    assets_cents: int
    deductible_liabilities_cents: int
    document_ids: tuple[UUID, ...]
    taxes: tuple[ApprovedDeduction, ...]
    additional: tuple[ApprovedDeduction, ...]
    deduction_documents: tuple[GeographicDeductionDocument, ...]
    financial_components: tuple[DetailedFinancialComponent, ...]
    reference_tax_review: ReferenceTaxReview | None = None


def _reference_tax_payload(basis, evidence, docs):
    review = basis.reference_tax_review
    if (type(review) is not ReferenceTaxReview
            or type(review.tax_year) is not int or review.tax_year != REFERENCE_TAX_YEAR
            or type(review.lines) is not tuple or not 1 <= len(review.lines) <= 2
            or basis.deduction_documents != ()):
        fail("geographic_reference_tax_binding_invalid")
    receipt_id = str(uuid_value(review.receipt_id))
    digest_value(review.review_digest)
    reviewed_at = instant(review.reviewed_at)
    expected_members = {member["member_id"] for member in evidence["answers"]["household"]["members"]
        if member["role"] in ("ADULT", "CONTRIBUTOR") and member["financial_contributor"] is True
        and member.get("student_link_id") is None}
    members, forms, documents, rows = set(), set(), set(), []
    for line in review.lines:
        if type(line) is not ReferenceTaxLine or line.line != "22" or type(line.member_ids) is not tuple:
            fail("geographic_reference_tax_binding_invalid")
        form_id = str(uuid_value(line.logical_form_id))
        document_id = str(uuid_value(line.document_id))
        digest_value(line.document_sha256)
        revision = integer(line.document_revision, 1)
        line_members = [str(uuid_value(member)) for member in line.member_ids]
        if (not 1 <= len(line_members) <= 2 or len(set(line_members)) != len(line_members)
                or members.intersection(line_members) or form_id in forms or document_id in documents
                or document_id not in docs or docs[document_id]["version"] != revision
                or not compare_digest(docs[document_id]["sha256"], line.document_sha256)):
            fail("geographic_reference_tax_binding_invalid")
        members.update(line_members)
        forms.add(form_id)
        documents.add(document_id)
        rows.append({"logical_form_id": form_id, "document_id": document_id,
            "document_revision": revision, "document_sha256": line.document_sha256,
            "member_ids": line_members, "line": line.line, "reported_cents": integer(line.reported_cents)})
    if members != expected_members or [row["logical_form_id"] for row in rows] != sorted(forms):
        fail("geographic_reference_tax_binding_invalid")
    total = integer(sum(row["reported_cents"] for row in rows))
    if basis.taxes != (ApprovedDeduction(_REFERENCE_ITEM, ExpenseCategory.FEDERAL_INCOME_TAX, total),):
        fail("geographic_reference_tax_amount_mismatch")
    return {"receipt_id": receipt_id, "review_digest": review.review_digest,
        "reviewed_at": reviewed_at.isoformat(), "tax_year": review.tax_year, "lines": rows}


def _reference_tax_from_payload(value):
    exact(value, ("receipt_id", "review_digest", "reviewed_at", "tax_year", "lines"))
    if type(value["lines"]) is not list or type(value["reviewed_at"]) is not str:
        fail("geographic_reference_tax_binding_invalid")
    try:
        reviewed_at = instant(datetime.fromisoformat(value["reviewed_at"]))
    except (TypeError, ValueError):
        fail("geographic_reference_tax_binding_invalid")
    lines = []
    for row in value["lines"]:
        exact(row, ("logical_form_id", "document_id", "document_revision", "document_sha256",
                    "member_ids", "line", "reported_cents"))
        if type(row["member_ids"]) is not list:
            fail("geographic_reference_tax_binding_invalid")
        lines.append(ReferenceTaxLine(uuid_string(row["logical_form_id"]), uuid_string(row["document_id"]),
            integer(row["document_revision"], 1), row["document_sha256"],
            tuple(uuid_string(member) for member in row["member_ids"]), row["line"], integer(row["reported_cents"])))
    return ReferenceTaxReview(uuid_string(value["receipt_id"]), value["review_digest"], reviewed_at,
                              integer(value["tax_year"], 1, 9999), tuple(lines))


def build_reference_tax_monetary_basis(*, payload, evidence, reviewed):
    """Derive a bounded basis from authenticated review evidence and the frozen profile.

    This pure builder is not an authorization boundary. Current service calls
    independently authenticate the receipt and compare the complete derived basis.
    """
    from .synthetic_tax_wage_receipts import GeographicTaxReviewEvidence

    validate_reference_tax_treatment(payload)
    if not reference_tax_treatment_selected(payload) or type(reviewed) is not GeographicTaxReviewEvidence:
        fail("geographic_typed_tax_treatment_required")
    binding = reviewed.binding
    if (binding.scope.tax_year != REFERENCE_TAX_YEAR or reviewed.reporting_year != _REFERENCE_REPORTING_YEAR
            or binding.scope.policy_sha256 != policy_digest(payload)
            or reviewed.permitted_tax_categories != (ExpenseCategory.FEDERAL_INCOME_TAX.value,)):
        fail("geographic_reference_tax_policy_invalid")
    lines = tuple(sorted((ReferenceTaxLine(item.source.logical_form_id, item.source.document_id,
        item.source.document_revision, item.source.document_sha256, item.source.member_ids,
        item.line, item.reported_cents) for item in binding.lines
        if item.source.field == "FORM_1040_LINE_1A" and item.line == "22"),
        key=lambda item: str(item.logical_form_id)))
    review = ReferenceTaxReview(binding.receipt_id, binding.review_digest, reviewed.reviewed_at,
                                binding.scope.tax_year, lines)
    treatment = published_detailed_treatment(payload, school_id=binding.scope.school_id,
                                            academic_year_id=binding.scope.academic_year_id)
    profile = evidence["answers"]["financial_profile"]
    try:
        totals, components = project_detailed_finances_with_components(profile=profile, policy=treatment,
            expected_policy_sha256=payload["detailed_treatment_sha256"], school_id=str(binding.scope.school_id),
            academic_year_id=str(binding.scope.academic_year_id),
            sources_distinct=profile.get("circumstances", {}).get("sources_distinct") == "YES")
    except CandidateAssessmentError:
        fail("geographic_reference_tax_income_review_required")
    ids = tuple(sorted((uuid_string(row["id"]) for row in evidence["documents"]
                        if row["category"] == _TYPED_TAX_CATEGORY), key=str))
    basis = ReviewedGeographicMonetaryBasis(totals.income_cents, totals.assets_cents,
        totals.deductible_liabilities_cents, ids, (ApprovedDeduction(_REFERENCE_ITEM,
            ExpenseCategory.FEDERAL_INCOME_TAX, integer(sum(line.reported_cents for line in lines))),),
        (), (), components, review)
    docs = {row["id"]: row for row in evidence["documents"] if row["category"] == _TYPED_TAX_CATEGORY}
    _reference_tax_payload(basis, evidence, docs)
    return basis


def _monetary_basis_payload(basis, evidence, terms):
    if type(basis) is not ReviewedGeographicMonetaryBasis:
        fail("geographic_monetary_basis_invalid")
    if type(basis.document_ids) is not tuple or not basis.document_ids:
        fail("geographic_monetary_documents_required")
    ids = [str(uuid_value(value)) for value in basis.document_ids]
    if len(set(ids)) != len(ids):
        fail("geographic_monetary_documents_invalid")
    # The bounded fictional document profile admits tax material only. A
    # residence document is never monetary evidence. Additional real document
    # categories require their own admission and verification rules.
    typed = terms.version == REFERENCE_TAX_TERMS_VERSION
    if typed != (basis.reference_tax_review is not None):
        fail("geographic_typed_tax_treatment_required")
    if not typed and any(row["category"] == _TYPED_TAX_CATEGORY for row in evidence["documents"]):
        fail("geographic_typed_tax_treatment_required")
    category = _TYPED_TAX_CATEGORY if typed else "FICTIONAL_TAX"
    docs = {row["id"]: row for row in evidence["documents"] if row["category"] == category}
    if not set(ids) <= set(docs) or (typed and set(ids) != set(docs)):
        fail("geographic_monetary_documents_invalid")

    def deductions(lines):
        if type(lines) is not tuple or any(type(line) is not ApprovedDeduction
                or type(line.category) is not ExpenseCategory for line in lines):
            fail("geographic_monetary_basis_invalid")
        for line in lines:
            version(line.source_item_id)
            integer(line.annual_cents)
        return [asdict(line) for line in sorted(lines, key=lambda line: (line.category, line.source_item_id))]

    taxes = deductions(basis.taxes)
    additional = deductions(basis.additional)
    # No additional-expense document profile has been admitted. A fictional
    # tax document cannot substantiate an unrelated expense or its absence.
    if additional or terms.additional_categories:
        fail("geographic_additional_evidence_unavailable")
    # An explicitly reviewed zero is a line with amount zero; omission is
    # not a verified zero. Every permitted tax category needs one such line.
    categories = [line.category for line in basis.taxes]
    if len(set(categories)) != len(categories) or set(categories) != set(terms.tax_categories):
        fail("geographic_deduction_categories_incomplete")

    item_ids = {line.source_item_id for line in basis.taxes}
    if len(item_ids) != len(basis.taxes):
        fail("geographic_deduction_documents_invalid")
    if type(basis.deduction_documents) is not tuple:
        fail("geographic_deduction_documents_invalid")
    reviewed = {}
    for binding in basis.deduction_documents:
        if type(binding) is not GeographicDeductionDocument:
            fail("geographic_deduction_documents_invalid")
        version(binding.source_item_id)
        document_id = str(uuid_value(binding.document_id))
        digest_value(binding.document_sha256)
        if (binding.source_item_id not in item_ids or binding.source_item_id in reviewed
                or document_id not in ids
                or not compare_digest(binding.document_sha256, docs[document_id]["sha256"])):
            fail("geographic_deduction_documents_invalid")
        reviewed[binding.source_item_id] = {"source_item_id": binding.source_item_id,
            "document_id": document_id, "document_sha256": binding.document_sha256}
    if not typed and set(reviewed) != item_ids:
        fail("geographic_deduction_documents_required")
    reference = _reference_tax_payload(basis, evidence, docs) if typed else None

    if (type(basis.financial_components) is not tuple or not basis.financial_components
            or any(type(row) is not DetailedFinancialComponent for row in basis.financial_components)):
        fail("geographic_monetary_components_required")
    return {"income_cents": integer(basis.income_cents), "assets_cents": integer(basis.assets_cents),
            "deductible_liabilities_cents": integer(basis.deductible_liabilities_cents),
            "document_ids": sorted(ids), "taxes": taxes, "additional": additional,
            "deduction_documents": [reviewed[item] for item in sorted(reviewed)],
            "financial_components": [asdict(row) for row in basis.financial_components],
            **({"reference_tax_review": reference} if typed else {})}


def geographic_monetary_basis_payload(*, payload, fixture, evidence, basis):
    """Canonical JSON-compatible review inputs for a future encrypted record."""
    terms, _, _ = published_geographic_basis(payload["geographic"], school_id=fixture.school_id,
        academic_year_id=fixture.academic_year_id)
    return json.loads(canonical(_monetary_basis_payload(basis, evidence, terms)))


def geographic_monetary_basis_from_payload(value, *, payload, fixture, evidence):
    """Reconstruct the exact reviewed input contract, never grant authority."""
    typed = reference_tax_treatment_selected(payload)
    names = ("income_cents", "assets_cents", "deductible_liabilities_cents", "document_ids",
             "taxes", "additional", "deduction_documents", "financial_components")
    exact(value, names + (("reference_tax_review",) if typed else ()))
    for name in ("document_ids", "taxes", "additional", "deduction_documents", "financial_components"):
        if type(value[name]) is not list:
            fail("geographic_monetary_basis_invalid")

    def deduction(row):
        exact(row, ("source_item_id", "category", "annual_cents"))
        version(row["source_item_id"])
        if type(row["category"]) is not str:
            fail("geographic_monetary_basis_invalid")
        try:
            category = ExpenseCategory(row["category"])
        except ValueError:
            fail("geographic_monetary_basis_invalid")
        return ApprovedDeduction(row["source_item_id"], category, integer(row["annual_cents"]))

    bindings = []
    for row in value["deduction_documents"]:
        exact(row, ("source_item_id", "document_id", "document_sha256"))
        version(row["source_item_id"])
        digest_value(row["document_sha256"])
        bindings.append(GeographicDeductionDocument(row["source_item_id"], uuid_string(row["document_id"]),
                                                   row["document_sha256"]))
    components = []
    for row in value["financial_components"]:
        exact(row, ("group", "row_index", "fields", "income_cents", "assets_cents",
                    "deductible_liabilities_cents"))
        version(row["group"])
        if row["row_index"] is not None:
            integer(row["row_index"])
        if type(row["fields"]) is not list or not row["fields"]:
            fail("geographic_monetary_basis_invalid")
        fields = []
        for field in row["fields"]:
            if type(field) is not list or len(field) != 3:
                fail("geographic_monetary_basis_invalid")
            name, state, amount = field
            version(name)
            if state == "VALUE":
                integer(amount)
            elif state not in ("DECLARED_ABSENT", "NOT_APPLICABLE", "ATTESTED_NOT_APPLICABLE") or amount is not None:
                fail("geographic_monetary_basis_invalid")
            fields.append((name, state, amount))
        components.append(DetailedFinancialComponent(row["group"], row["row_index"], tuple(fields),
            integer(row["income_cents"]), integer(row["assets_cents"]),
            integer(row["deductible_liabilities_cents"])))
    basis = ReviewedGeographicMonetaryBasis(
        integer(value["income_cents"]), integer(value["assets_cents"]),
        integer(value["deductible_liabilities_cents"]), tuple(uuid_string(item) for item in value["document_ids"]),
        tuple(deduction(row) for row in value["taxes"]), tuple(deduction(row) for row in value["additional"]),
        tuple(bindings), tuple(components),
        _reference_tax_from_payload(value["reference_tax_review"]) if typed else None)
    normalized = geographic_monetary_basis_payload(payload=payload, fixture=fixture, evidence=evidence, basis=basis)
    if not compare_digest(canonical(value), canonical(normalized)):
        fail("geographic_monetary_basis_invalid")
    return basis


def geographic_monetary_source_digest(*, payload, fixture, evidence, plan, basis, residence_review_sha256):
    """Identity of exact review inputs for a private need-evidence assertion.

    The caller must independently authenticate the frozen case, published
    plan, residence receipt and monetary review. A content digest grants no
    permission and does not establish the correctness of a financial amount.
    """
    if type(payload) is not dict or payload.get("schema") != GEOGRAPHIC_POLICY_SCHEMA:
        fail("geographic_policy_required")
    if type(fixture) is not SubmittedAidFixture or type(evidence) is not dict:
        fail("fixture_invalid")
    digest_value(residence_review_sha256)
    policy_sha = policy_digest(payload)
    source_sha = detailed_candidate_source_digest(fixture=fixture, evidence=evidence, attachment_sha256=policy_sha)
    context = evidence.get(GEOGRAPHIC_CONTEXT)
    if type(context) is not dict or evidence.get("withdrawn", False) is not False:
        fail("geographic_policy_source_mismatch")
    if (context["source_version"] != fixture.source_version
            or evidence.get("version", fixture.source_version) != fixture.source_version
            or context["policy"]["id"] != str(fixture.policy_id) or context["policy"]["sha256"] != policy_sha):
        fail("geographic_policy_source_mismatch")
    answers = evidence["answers"]
    validate_household_declaration_shape(answers["household"]["members"],
                                         authorized_member_ids=fixture.authorized_member_ids)
    validate_frozen_geographic_context(evidence, answers=answers, policy=SimpleNamespace(
        pk=fixture.policy_id, revision=integer(context["policy"]["revision"], 1),
        version=context["policy"]["version"], policy_sha256=policy_sha, policy_payload=payload),
        questionnaire_revision=integer(context["questionnaire_revision"], 1), source_version=fixture.source_version)
    household = context["household"]
    if (integer(fixture.adults, 1), integer(fixture.children)) != (
            household["resident_adults"], household["resident_dependents"]):
        fail("geographic_monetary_household_mismatch")
    if (type(fixture.students) is not tuple or not fixture.students or len(fixture.students) > fixture.children
            or any(type(student) is not SubmittedAidStudent for student in fixture.students)):
        fail("fixture_invalid")
    students = sorted(fixture.students, key=lambda student: str(uuid_value(student.selection_id)))
    if [str(student.selection_id) for student in students] != context["tuition_selection_ids"]:
        fail("selection_mismatch")
    cost = allocated_family_education_cost(plan, tuple(student.grade_band_code for student in students),
        tuple(student.allocated_sibling_discount_cents for student in students))
    terms, _, _ = published_geographic_basis(payload["geographic"], school_id=fixture.school_id,
        academic_year_id=fixture.academic_year_id)
    return sha256(canonical({"schema": "fictional-geographic-monetary-source-v4",
        "policy_sha256": policy_sha, "source_sha256": source_sha, GEOGRAPHIC_CONTEXT: context,
        "fixture_id": str(uuid_value(fixture.fixture_id)), "fixture_revision": integer(fixture.fixture_revision, 1),
        "context_source_id": str(uuid_value(fixture.context_source_id)),
        "context_source_revision": integer(fixture.context_source_revision, 1),
        "member_ids": list(fixture.authorized_member_ids), "plan": asdict(plan),
        "tuition": [{"selection_id": str(student.selection_id), "grade": student.grade_band_code,
                     "discount_cents": student.allocated_sibling_discount_cents,
                      "allocated_need_cents": integer(student.allocated_need_cents)} for student in students],
        "net_tuition_cents": integer(cost.net_tuition_cents), "residence_review_sha256": residence_review_sha256,
        "monetary_basis": _monetary_basis_payload(basis, evidence, terms)})).hexdigest()


def evaluate_geographic_monetary_candidate(*, payload, fixture, evidence, plan, basis, residence_review_sha256,
                                           expected_fixture_sha256, expected_policy_sha256, at):
    """Calculate a household need preview after independently authorized review.

    The stored server-owned fixture must contain fresh need assertions for
    every selected student, each binding the identical monetary source. No
    award or submitted assessment is created; the existing runtime hold stays.
    """
    try:
        digest_value(expected_fixture_sha256)
        digest_value(expected_policy_sha256)
        if not compare_digest(fixture_digest(fixture), expected_fixture_sha256):
            fail("fixture_changed")
        if not compare_digest(policy_digest(payload), expected_policy_sha256):
            fail("geographic_policy_source_mismatch")
        source_sha = geographic_monetary_source_digest(payload=payload, fixture=fixture, evidence=evidence,
            plan=plan, basis=basis, residence_review_sha256=residence_review_sha256)
        instant(at)
        if basis.reference_tax_review is not None and basis.reference_tax_review.reviewed_at > at:
            fail("geographic_reference_tax_review_time_invalid")
        if not instant(fixture.context_observed_at) <= instant(fixture.context_verified_at) <= at:
            fail("fixture_invalid")
        integer(fixture.context_verified_by_user_id, 1)
        context_stale = fixture.context_observed_at + timedelta(seconds=payload["context_max_age_seconds"]) <= at
        for student in fixture.students:
            if (type(student.buckets) is not tuple or len(student.buckets) != len(BUCKETS)
                    or any(type(row) is not SubmittedAidBucketEvidence for row in student.buckets)
                    or {row.bucket for row in student.buckets} != set(BUCKETS)):
                fail("evidence_invalid")
            for row in student.buckets:
                if row.state in ("ready", "ineligible"):
                    integer(row.verified_by_user_id, 1)
            need = next(row for row in student.buckets if row.bucket == "need")
            state, _ = _evidence_state(need, rule=payload["bucket_rules"]["need"], fixture=fixture,
                documents={row["id"] for row in evidence["documents"]}, at=at, context_stale=context_stale)
            if (state != "ready" or need.source_sha256 != source_sha
                    or set(need.document_ids) != set(basis.document_ids)):
                fail("geographic_financial_evidence_required")
        treatment = published_detailed_treatment(payload, school_id=fixture.school_id, academic_year_id=fixture.academic_year_id)
        profile = evidence["answers"]["financial_profile"]
        totals, components = project_detailed_finances_with_components(profile=profile, policy=treatment,
            expected_policy_sha256=payload["detailed_treatment_sha256"], school_id=str(fixture.school_id),
            academic_year_id=str(fixture.academic_year_id),
            sources_distinct=profile.get("circumstances", {}).get("sources_distinct") == "YES")
        if (totals.income_cents, totals.assets_cents, totals.deductible_liabilities_cents) != (
                basis.income_cents, basis.assets_cents, basis.deductible_liabilities_cents):
            fail("geographic_monetary_totals_mismatch")
        # Canonical comparison distinguishes explicit zero, omission, field
        # substitution and repeated row identity, even when sums are equal.
        if not compare_digest(canonical([asdict(row) for row in components]),
                              canonical([asdict(row) for row in basis.financial_components])):
            fail("geographic_monetary_components_mismatch")
        attachment = payload["geographic"]
        context = evidence[GEOGRAPHIC_CONTEXT]
        select_geographic_allowance(attachment, school_id=fixture.school_id, academic_year_id=fixture.academic_year_id,
                                    context=context, on=at.date())
        terms, _, _ = published_geographic_basis(attachment, school_id=fixture.school_id, academic_year_id=fixture.academic_year_id)
        table = FictionalLivingAllowanceTable(terms.regional.dataset_version, terms.regional.dataset_year,
            tuple(FictionalLivingAllowance(*row) for row in attachment["aggregate_rows"]))
        students = fixture.students
        cost = allocated_family_education_cost(plan, tuple(student.grade_band_code for student in students),
            tuple(student.allocated_sibling_discount_cents for student in students))
        return calculate_geographic_need(inputs=FictionalRegionalNeedInput(context["residence"]["hud_reference"]["area"],
            fixture.adults, fixture.children, True, basis.income_cents, basis.assets_cents,
            basis.deductible_liabilities_cents, cost.net_tuition_cents), table=table, policy=terms,
            school_id=str(fixture.school_id), academic_year_id=str(fixture.academic_year_id),
            expected_policy_sha256=attachment["terms_sha256"], on=at.date(),
            breakdowns=tuple(_component_row(row) for row in attachment["components"]),
            taxes=basis.taxes, additional=basis.additional)
    except SubmittedAidError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SubmittedAidError("submitted_aid_geographic_calculation_unavailable") from None
