"""Versioned arithmetic for a geographic need candidate using approved inputs."""
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import json

from .assessment_contract import (
    _ROUNDING, _cents, _reject, _rounded_nonnegative, _uuid, CandidateAssessmentError,
)
from .regional_need import (
    _BASIS_POINTS, _SHA256, _marginal_income_lines, _valid_household, _valid_identifier, _valid_rate,
    FictionalGraduatedNeedPolicy, FictionalLivingAllowanceTable, FictionalRegionalNeedCalculation,
    FictionalRegionalNeedInput, IncomeContributionBracket, calculate_fictional_regional_need,
)


class ExpenseCategory(StrEnum):
    SHELTER = "shelter"
    BASIC_UTILITIES = "basic_utilities"
    COMMUNICATIONS = "communications"
    FOOD_AT_HOME = "food_at_home"
    BASIC_CLOTHING = "basic_clothing"
    HOUSEHOLD_SUPPLIES = "household_supplies"
    TRANSPORTATION = "transportation"
    HEALTH_INSURANCE = "health_insurance"
    MEDICAL_OUT_OF_POCKET = "medical_out_of_pocket"
    CHILDCARE = "childcare"
    DISABILITY_SUPPORT = "disability_support"
    EMPLOYEE_PAYROLL_TAX = "employee_payroll_tax"
    FEDERAL_INCOME_TAX = "federal_income_tax"
    STATE_INCOME_TAX = "state_income_tax"
    LOCAL_INCOME_TAX = "local_income_tax"


# Match the persisted submitted-aid cent range independently of JSON runtime settings.
_MAX_WIRE_CENTS = (1 << 63) - 1

_TAX_CATEGORIES = frozenset((
    ExpenseCategory.EMPLOYEE_PAYROLL_TAX, ExpenseCategory.FEDERAL_INCOME_TAX,
    ExpenseCategory.STATE_INCOME_TAX, ExpenseCategory.LOCAL_INCOME_TAX,
))


@dataclass(frozen=True, slots=True, repr=False)
class GeographicAllowance:
    dataset_version: str
    dataset_sha256: str
    annual_cents: int
    categories: tuple[ExpenseCategory, ...]


@dataclass(frozen=True, slots=True, repr=False)
class GeographicAllowanceBreakdown:
    region_code: str
    adults: int
    children: int
    allowances: tuple[GeographicAllowance, ...]


@dataclass(frozen=True, slots=True, repr=False)
class ApprovedDeduction:
    """One approved monetary item, whose identifier is distinct from a document identifier."""

    source_item_id: str
    category: ExpenseCategory
    annual_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class GeographicNeedPolicy:
    school_id: str
    academic_year_id: str
    version: str
    effective_from: date
    effective_until: date
    regional: FictionalGraduatedNeedPolicy
    asset_protection_cents: int
    allowance_breakdown_sha256: str
    tax_categories: tuple[ExpenseCategory, ...]
    additional_categories: tuple[ExpenseCategory, ...]


@dataclass(frozen=True, slots=True, repr=False)
class GeographicNeedCalculation:
    calculation_version: str
    policy_version: str
    policy_sha256: str
    allowance_breakdown_sha256: str
    on: date
    gross_eligible_income_cents: int
    taxes_cents: int
    living_allowance_cents: int
    additional_cents: int
    allowances: tuple[GeographicAllowance, ...]
    taxes: tuple[ApprovedDeduction, ...]
    additional: tuple[ApprovedDeduction, ...]
    available_income_cents: int
    net_assets_before_protection_cents: int
    asset_protection_applied_cents: int
    eligible_assets_cents: int
    income_contribution_cents: int
    asset_contribution_cents: int
    expected_contribution_cents: int
    net_tuition_cents: int
    unmet_tuition_cents: int
    regional: FictionalRegionalNeedCalculation


def _digest(payload, *, error):
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    except ValueError:
        raise CandidateAssessmentError(error) from None
    return sha256(canonical).hexdigest()


def _is_digest(value):
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _bounded_cents(value, *, error):
    amount = _cents(value, error_code=error)
    if amount > _MAX_WIRE_CENTS:
        _reject(error)
    return amount


def _valid_geographic_household(adults, children):
    return _valid_household(adults, children) and max(adults, children) <= _MAX_WIRE_CENTS


def _categories(values, *, error):
    if type(values) is not tuple or any(type(value) is not ExpenseCategory for value in values):
        _reject(error)
    categories = frozenset(values)
    if len(categories) != len(values):
        _reject(error)
    return categories


def _allowance_rows(allowances):
    if type(allowances) is not tuple or not allowances:
        _reject("geographic_need_allowance_invalid")
    covered = set()
    rows = []
    for line in allowances:
        if (type(line) is not GeographicAllowance or not _valid_identifier(line.dataset_version)
                or not _is_digest(line.dataset_sha256)):
            _reject("geographic_need_allowance_invalid")
        categories = _categories(line.categories, error="geographic_need_allowance_invalid")
        if not categories or categories & _TAX_CATEGORIES:
            _reject("geographic_need_allowance_invalid")
        if covered.intersection(categories):
            _reject("geographic_need_expense_overlap")
        covered.update(categories)
        rows.append([sorted(categories), line.dataset_version, line.dataset_sha256,
                     _bounded_cents(line.annual_cents, error="geographic_need_allowance_invalid")])
    subtotal = _bounded_cents(sum(row[3] for row in rows), error="geographic_need_allowance_invalid")
    return sorted(rows), covered, subtotal


def _breakdown_index(breakdowns):
    if type(breakdowns) is not tuple or not breakdowns:
        _reject("geographic_need_allowance_invalid")
    index = {}
    canonical_rows = []
    for item in breakdowns:
        if (type(item) is not GeographicAllowanceBreakdown or not _valid_identifier(item.region_code)
                or not _valid_geographic_household(item.adults, item.children)):
            _reject("geographic_need_allowance_invalid")
        key = (item.region_code, item.adults, item.children)
        if key in index:
            _reject("geographic_need_duplicate_household_allowance")
        rows, covered, subtotal = _allowance_rows(item.allowances)
        index[key] = (rows, covered, subtotal)
        canonical_rows.append([*key, rows])
    digest = _digest(["geographic-allowance-breakdown-v1", sorted(canonical_rows)],
                     error="geographic_need_allowance_invalid")
    return digest, index


def allowance_breakdown_digest(breakdowns):
    """Canonical source and component pin for an independently reviewed regional table."""
    return _breakdown_index(breakdowns)[0]


def geographic_policy_payload(policy):
    """Produce canonical JSON-safe terms for a school and academic year."""
    code = "geographic_need_policy_invalid"
    if type(policy) is not GeographicNeedPolicy:
        _reject(code)
    _uuid(policy.school_id, error_code=code)
    _uuid(policy.academic_year_id, error_code=code)
    regional = policy.regional
    if (not _valid_identifier(policy.version) or not _is_digest(policy.allowance_breakdown_sha256)
            or type(policy.effective_from) is not date or type(policy.effective_until) is not date
            or policy.effective_from >= policy.effective_until
            or type(regional) is not FictionalGraduatedNeedPolicy or not _valid_identifier(regional.dataset_version)
            or type(regional.dataset_year) is not int or not 1 <= regional.dataset_year <= 9999
            or not _is_digest(regional.dataset_sha256) or not _valid_rate(regional.asset_contribution_bps)
            or type(regional.rounding) is not str or regional.rounding not in _ROUNDING):
        _reject(code)
    _bounded_cents(policy.asset_protection_cents, error=code)
    taxes = _categories(policy.tax_categories, error=code)
    additional = _categories(policy.additional_categories, error=code)
    if taxes - _TAX_CATEGORIES or additional & _TAX_CATEGORIES:
        _reject(code)
    _marginal_income_lines(0, regional)
    for bracket in regional.brackets:
        _bounded_cents(bracket.lower_cents, error=code)
        if bracket.upper_cents is not None:
            _bounded_cents(bracket.upper_cents, error=code)
    return {
        "schema": "fictional-geographic-policy-v1",
        "school_id": policy.school_id,
        "academic_year_id": policy.academic_year_id,
        "version": policy.version,
        "effective_from": policy.effective_from.isoformat(),
        "effective_until": policy.effective_until.isoformat(),
        "asset_protection_cents": policy.asset_protection_cents,
        "allowance_breakdown_sha256": policy.allowance_breakdown_sha256,
        "tax_categories": sorted(category.value for category in taxes),
        "additional_categories": sorted(category.value for category in additional),
        "regional": {
            "dataset_version": regional.dataset_version,
            "dataset_year": regional.dataset_year,
            "dataset_sha256": regional.dataset_sha256,
            "asset_contribution_bps": regional.asset_contribution_bps,
            "rounding": regional.rounding,
            "schedule_version": regional.schedule_version,
            "brackets": [{"lower_cents": bracket.lower_cents, "upper_cents": bracket.upper_cents,
                          "rate_bps": bracket.rate_bps} for bracket in regional.brackets],
        },
    }


def geographic_policy_digest(policy):
    return _digest(geographic_policy_payload(policy), error="geographic_need_policy_invalid")


def _pinned_policy_digest(policy, school_id, academic_year_id, expected_sha256):
    scope_error = "geographic_need_policy_scope_mismatch"
    _uuid(school_id, error_code=scope_error)
    _uuid(academic_year_id, error_code=scope_error)
    digest = geographic_policy_digest(policy)
    if (school_id, academic_year_id) != (policy.school_id, policy.academic_year_id):
        _reject(scope_error)
    if not _is_digest(expected_sha256) or not compare_digest(digest, expected_sha256):
        _reject("geographic_need_policy_digest_mismatch")
    return digest


def geographic_policy_from_payload(payload, *, school_id, academic_year_id, expected_sha256):
    """Restore immutable terms under an independently established policy digest."""
    code = "geographic_need_policy_invalid"
    try:
        if type(payload) is not dict or payload.get("schema") != "fictional-geographic-policy-v1":
            _reject(code)
        source = payload["regional"]
        regional = FictionalGraduatedNeedPolicy(
            dataset_version=source["dataset_version"], dataset_year=source["dataset_year"],
            dataset_sha256=source["dataset_sha256"], asset_contribution_bps=source["asset_contribution_bps"],
            rounding=source["rounding"], schedule_version=source["schedule_version"],
            brackets=tuple(IncomeContributionBracket(
                lower_cents=row["lower_cents"], upper_cents=row["upper_cents"], rate_bps=row["rate_bps"],
            ) for row in source["brackets"]),
        )
        policy = GeographicNeedPolicy(
            school_id=payload["school_id"], academic_year_id=payload["academic_year_id"], version=payload["version"],
            effective_from=date.fromisoformat(payload["effective_from"]),
            effective_until=date.fromisoformat(payload["effective_until"]),
            regional=regional, asset_protection_cents=payload["asset_protection_cents"],
            allowance_breakdown_sha256=payload["allowance_breakdown_sha256"],
            tax_categories=tuple(ExpenseCategory(value) for value in payload["tax_categories"]),
            additional_categories=tuple(ExpenseCategory(value) for value in payload["additional_categories"]),
        )
    except (TypeError, KeyError, ValueError):
        raise CandidateAssessmentError(code) from None
    _pinned_policy_digest(policy, school_id, academic_year_id, expected_sha256)
    if payload != geographic_policy_payload(policy):
        _reject(code)
    return policy


def _deductions(taxes, additional, policy, covered):
    totals = []
    seen_items = set()
    for lines, permitted in ((taxes, policy.tax_categories), (additional, policy.additional_categories)):
        if type(lines) is not tuple:
            _reject("geographic_need_deduction_invalid")
        subtotal = 0
        for line in lines:
            if (type(line) is not ApprovedDeduction or not _valid_identifier(line.source_item_id)
                    or type(line.category) is not ExpenseCategory):
                _reject("geographic_need_deduction_invalid")
            if line.category not in permitted:
                _reject("geographic_need_deduction_unapproved")
            if line.source_item_id in seen_items:
                _reject("geographic_need_duplicate_deduction")
            if line.category in covered:
                _reject("geographic_need_expense_overlap")
            seen_items.add(line.source_item_id)
            covered.add(line.category)
            subtotal += _bounded_cents(line.annual_cents, error="geographic_need_deduction_invalid")
        totals.append(_bounded_cents(subtotal, error="geographic_need_deduction_invalid"))
    return tuple(totals)


def calculate_geographic_need(
    *, inputs: FictionalRegionalNeedInput, table: FictionalLivingAllowanceTable, policy: GeographicNeedPolicy,
    school_id: str, academic_year_id: str, expected_policy_sha256: str, on: date,
    breakdowns: tuple[GeographicAllowanceBreakdown, ...], taxes: tuple[ApprovedDeduction, ...],
    additional: tuple[ApprovedDeduction, ...],
) -> GeographicNeedCalculation:
    """Calculate a candidate from an already authorized residence and financial basis."""
    policy_sha256 = _pinned_policy_digest(policy, school_id, academic_year_id, expected_policy_sha256)
    if type(on) is not date or not policy.effective_from <= on < policy.effective_until:
        _reject("geographic_need_policy_out_of_period")

    if type(inputs) is not FictionalRegionalNeedInput:
        _reject("regional_need_input_invalid")
    if inputs.address_verified is not True or not _valid_identifier(inputs.region_code):
        _reject("regional_need_location_unverified")
    if not _valid_geographic_household(inputs.adults, inputs.children):
        _reject("regional_need_household_invalid")

    allowance_sha256, index = _breakdown_index(breakdowns)
    if not compare_digest(allowance_sha256, policy.allowance_breakdown_sha256):
        _reject("geographic_need_allowance_digest_mismatch")
    key = (inputs.region_code, inputs.adults, inputs.children)
    if key not in index:
        _reject("geographic_need_household_allowance_unavailable")
    rows, covered, living_allowance = index[key]
    allowances = tuple(GeographicAllowance(version, checksum, amount, tuple(categories))
                       for categories, version, checksum, amount in rows)
    tax_total, additional_total = _deductions(taxes, additional, policy, covered)
    income = _bounded_cents(inputs.eligible_income_cents, error="regional_need_income_invalid")
    assets = _bounded_cents(inputs.assets_cents, error="regional_need_assets_invalid")
    liabilities = _bounded_cents(inputs.deductible_liabilities_cents, error="regional_need_liabilities_invalid")
    tuition = _bounded_cents(inputs.tuition_cents, error="regional_need_tuition_invalid")
    net_assets = max(assets - liabilities, 0)
    protection_applied = min(net_assets, policy.asset_protection_cents)
    eligible_assets = net_assets - protection_applied

    regional = calculate_fictional_regional_need(
        inputs=replace(inputs, eligible_income_cents=max(income - tax_total - additional_total, 0),
                       assets_cents=eligible_assets, deductible_liabilities_cents=0),
        table=table, policy=policy.regional, allow_zero_tuition=True,
    )
    if regional.allowance_cents != living_allowance:
        _reject("geographic_need_allowance_total_mismatch")
    total_contribution = _bounded_cents(regional.expected_contribution_cents,
                                        error="geographic_need_contribution_out_of_range")
    income_numerator = sum(line.contribution_numerator for line in regional.income_bracket_lines)
    income_contribution = _rounded_nonnegative(income_numerator, _BASIS_POINTS, regional.rounding)
    return GeographicNeedCalculation(
        calculation_version="fictional-geographic-need-v1", policy_version=policy.version,
        policy_sha256=policy_sha256, allowance_breakdown_sha256=allowance_sha256, on=on,
        gross_eligible_income_cents=income, taxes_cents=tax_total, living_allowance_cents=living_allowance,
        additional_cents=additional_total, allowances=allowances,
        taxes=tuple(sorted(taxes, key=lambda row: row.category)),
        additional=tuple(sorted(additional, key=lambda row: row.category)),
        available_income_cents=regional.available_income_cents, net_assets_before_protection_cents=net_assets,
        asset_protection_applied_cents=protection_applied, eligible_assets_cents=eligible_assets,
        income_contribution_cents=income_contribution,
        asset_contribution_cents=total_contribution - income_contribution,
        expected_contribution_cents=total_contribution, net_tuition_cents=tuition,
        unmet_tuition_cents=regional.unmet_tuition_cents, regional=regional,
    )
