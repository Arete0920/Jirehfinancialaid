"""Versioned arithmetic for a geographic need candidate using approved inputs."""
from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import json

from .assessment_contract import _ROUNDING, _cents, _reject, _rounded_nonnegative, _uuid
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


def _digest(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")).hexdigest()


def _is_digest(value):
    return type(value) is str and _SHA256.fullmatch(value) is not None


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
                     _cents(line.annual_cents, error_code="geographic_need_allowance_invalid")])
    return sorted(rows), covered


def _breakdown_index(breakdowns):
    if type(breakdowns) is not tuple or not breakdowns:
        _reject("geographic_need_allowance_invalid")
    index = {}
    canonical_rows = []
    for item in breakdowns:
        if (type(item) is not GeographicAllowanceBreakdown or not _valid_identifier(item.region_code)
                or not _valid_household(item.adults, item.children)):
            _reject("geographic_need_allowance_invalid")
        key = (item.region_code, item.adults, item.children)
        if key in index:
            _reject("geographic_need_duplicate_household_allowance")
        rows, covered = _allowance_rows(item.allowances)
        index[key] = (rows, covered)
        canonical_rows.append([*key, rows])
    return _digest(["geographic-allowance-breakdown-v1", sorted(canonical_rows)]), index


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
    _cents(policy.asset_protection_cents, error_code=code)
    taxes = _categories(policy.tax_categories, error=code)
    additional = _categories(policy.additional_categories, error=code)
    if taxes - _TAX_CATEGORIES or additional & _TAX_CATEGORIES:
        _reject(code)
    _marginal_income_lines(0, regional)
    data = asdict(policy)
    data["regional"]["brackets"] = [asdict(bracket) for bracket in regional.brackets]
    data.update(schema="fictional-geographic-policy-v1", effective_from=policy.effective_from.isoformat(),
                effective_until=policy.effective_until.isoformat(),
                tax_categories=sorted(category.value for category in taxes),
                additional_categories=sorted(category.value for category in additional))
    return data


def geographic_policy_digest(policy):
    return _digest(geographic_policy_payload(policy))


def _pinned_policy_digest(policy, school_id, academic_year_id, expected_sha256):
    digest = geographic_policy_digest(policy)
    if (school_id, academic_year_id) != (policy.school_id, policy.academic_year_id):
        _reject("geographic_need_policy_scope_mismatch")
    if not _is_digest(expected_sha256) or not compare_digest(digest, expected_sha256):
        _reject("geographic_need_policy_digest_mismatch")
    return digest


def geographic_policy_from_payload(payload, *, school_id, academic_year_id, expected_sha256):
    """Restore immutable terms under an independently established policy digest."""
    code = "geographic_need_policy_invalid"
    try:
        if type(payload) is not dict or payload.get("schema") != "fictional-geographic-policy-v1":
            _reject(code)
        data = dict(payload)
        del data["schema"]
        regional = dict(data["regional"])
        regional["brackets"] = tuple(IncomeContributionBracket(**row) for row in regional["brackets"])
        data["regional"] = FictionalGraduatedNeedPolicy(**regional)
        for field in ("effective_from", "effective_until"):
            data[field] = date.fromisoformat(data[field])
        for field in ("tax_categories", "additional_categories"):
            data[field] = tuple(ExpenseCategory(value) for value in data[field])
        policy = GeographicNeedPolicy(**data)
    except (TypeError, KeyError, ValueError):
        _reject(code)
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
            subtotal += _cents(line.annual_cents, error_code="geographic_need_deduction_invalid")
        totals.append(subtotal)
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
    if not _valid_household(inputs.adults, inputs.children):
        _reject("regional_need_household_invalid")

    allowance_sha256, index = _breakdown_index(breakdowns)
    if not compare_digest(allowance_sha256, policy.allowance_breakdown_sha256):
        _reject("geographic_need_allowance_digest_mismatch")
    key = (inputs.region_code, inputs.adults, inputs.children)
    if key not in index:
        _reject("geographic_need_household_allowance_unavailable")
    rows, covered = index[key]
    living_allowance = sum(row[3] for row in rows)
    allowances = tuple(GeographicAllowance(version, checksum, amount, tuple(categories))
                       for categories, version, checksum, amount in rows)
    tax_total, additional_total = _deductions(taxes, additional, policy, covered)
    income = _cents(inputs.eligible_income_cents, error_code="regional_need_income_invalid")
    assets = _cents(inputs.assets_cents, error_code="regional_need_assets_invalid")
    liabilities = _cents(inputs.deductible_liabilities_cents, error_code="regional_need_liabilities_invalid")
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
        asset_contribution_cents=regional.expected_contribution_cents - income_contribution,
        expected_contribution_cents=regional.expected_contribution_cents, net_tuition_cents=inputs.tuition_cents,
        unmet_tuition_cents=regional.unmet_tuition_cents, regional=regional,
    )
