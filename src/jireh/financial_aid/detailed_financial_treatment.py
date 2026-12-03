"""Pure detailed-profile treatment and regional need candidate, with no runtime authority.

A caller must independently establish the school/year policy, its expected digest,
the reporting date, authorized evidence and tuition context. This module does not
read or write applications, accept real data, mark evidence verified, approve aid,
or permit submission. The existing regional allowance is applied exactly once.
"""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from hmac import compare_digest
import json

from .assessment_contract import CandidateAssessmentError, _uuid, _VERSION
from .detailed_financial_profile import COVERAGE_GROUPS, GROUPS, PROFILE_VERSION, validate_detailed_profile
from .regional_need import (FictionalRegionalNeedCalculation, FictionalRegionalNeedInput,
                            calculate_fictional_regional_need)


_INFORMATIONAL = "INFORMATIONAL"
_INCOME = "INCOME"
_ASSET = "ASSET"
_LIABILITY = "LIABILITY"

# Eligibility is never inferred from these classifications. They only restrict
# which treatment a separately reviewed policy can select for a field.
_MONEY_PATHS = frozenset(
    f"{group}.{field}"
    for group, (_, fields, _) in GROUPS.items()
    for field, spec in fields.items()
    if spec[0] in ("money", "balance")
)
_POSSIBLE_TREATMENT = {
    **{f"income.{field}": _INCOME for field, spec in GROUPS["income"][1].items()
       if spec[0] == "money"},
    **{f"assets.{field}": _ASSET for field, spec in GROUPS["assets"][1].items()
       if spec[0] == "balance"},
    **{f"debts.{field}": _LIABILITY for field, spec in GROUPS["debts"][1].items()
       if spec[0] == "balance"},
    **{f"{group}.market_value": _ASSET for group in ("housing", "properties", "vehicles")},
    **{f"{group}.{field}": _LIABILITY for group in ("housing", "properties")
       for field in ("mortgage_balance", "equity_loan_balance")},
    "vehicles.loan_balance": _LIABILITY,
    # Household income and assets must exclude these separately reported items
    # if a reviewed policy elects to include them. There is no automatic inclusion.
    "education.student_income": _INCOME,
    "education.education_savings": _ASSET,
    "education.trust_balance": _ASSET,
}
_SECURED = {
    "housing.mortgage_balance": "housing.market_value",
    "housing.equity_loan_balance": "housing.market_value",
    "properties.mortgage_balance": "properties.market_value",
    "properties.equity_loan_balance": "properties.market_value",
    "vehicles.loan_balance": "vehicles.market_value",
}
_PRESENCE = {
    "properties": "has_properties",
    "vehicles": "has_vehicles",
    "education": "has_education_costs",
}


@dataclass(frozen=True, slots=True, repr=False)
class DetailedFieldTreatment:
    path: str
    disposition: str


@dataclass(frozen=True, slots=True, repr=False)
class DetailedFinancialTreatmentPolicy:
    school_id: str
    academic_year_id: str
    version: str
    reporting_year: int
    balance_date: date
    secured_debt_mode: str
    missing_value_mode: str
    fields: tuple[DetailedFieldTreatment, ...]


@dataclass(frozen=True, slots=True, repr=False)
class DetailedFinancialTotals:
    policy_version: str
    policy_sha256: str
    income_cents: int
    assets_cents: int
    deductible_liabilities_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class DetailedFinancialComponent:
    """One policy-selected group row, with exact normalized source amounts.

    A row with index None records an explicitly absent repeated group.
    Fields retain zero versus omission and the row totals reflect any secured
    debt cap. These are calculation facts, not independent evidence.
    """

    group: str
    row_index: int | None
    fields: tuple[tuple[str, str, int | None], ...]
    income_cents: int
    assets_cents: int
    deductible_liabilities_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class DetailedNeedCandidate:
    totals: DetailedFinancialTotals
    regional_need: FictionalRegionalNeedCalculation
    requires_school_authorization: bool = True
    financial_verification_established: bool = False


def _fail(code):
    raise CandidateAssessmentError(code)


def detailed_treatment_paths():
    """Stable inventory for policy authors; no selected treatment defaults."""
    return tuple((path, (_INFORMATIONAL, _POSSIBLE_TREATMENT[path])
                  if path in _POSSIBLE_TREATMENT else (_INFORMATIONAL,))
                 for path in sorted(_MONEY_PATHS))


def _validate_policy(policy):
    if type(policy) is not DetailedFinancialTreatmentPolicy:
        _fail("detailed_treatment_policy_required")
    _uuid(policy.school_id, error_code="detailed_treatment_school_invalid")
    _uuid(policy.academic_year_id, error_code="detailed_treatment_year_invalid")
    if (type(policy.version) is not str or _VERSION.fullmatch(policy.version) is None
            or type(policy.reporting_year) is not int or not 1900 <= policy.reporting_year <= 9998
            or type(policy.balance_date) is not date or policy.balance_date.year != policy.reporting_year
            or policy.secured_debt_mode not in ("FULL_BALANCE", "CAP_AT_ASSET_VALUE")
            or policy.missing_value_mode not in ("EXPLICIT_VALUES_ONLY", "ATTESTED_NOT_APPLICABLE")
            or type(policy.fields) is not tuple):
        _fail("detailed_treatment_policy_invalid")
    allowed = dict(detailed_treatment_paths())
    rules = {}
    for item in policy.fields:
        if (type(item) is not DetailedFieldTreatment or type(item.path) is not str
                or type(item.disposition) is not str or item.path not in allowed
                or item.path in rules or item.disposition not in allowed[item.path]):
            _fail("detailed_treatment_rule_invalid")
        rules[item.path] = item.disposition
    if set(rules) != _MONEY_PATHS or _INCOME not in rules.values():
        _fail("detailed_treatment_incomplete")
    for debt, asset in _SECURED.items():
        if rules[debt] == _LIABILITY and rules[asset] != _ASSET:
            _fail("detailed_treatment_unpaired_debt")
    return rules


def detailed_treatment_payload(policy):
    """Canonical JSON-safe representation; no implied approval or defaults."""
    rules = _validate_policy(policy)
    return {
        "version": policy.version,
        "school_id": policy.school_id,
        "academic_year_id": policy.academic_year_id,
        "reporting_year": policy.reporting_year,
        "balance_date": policy.balance_date.isoformat(),
        "secured_debt_mode": policy.secured_debt_mode,
        "missing_value_mode": policy.missing_value_mode,
        "profile_schema": PROFILE_VERSION,
        "fields": [list(item) for item in sorted(rules.items())],
        "expense_treatment": "REGIONAL_ALLOWANCE_ONLY",
        "business_treatment": "RECONCILE_REPORTED_HOUSEHOLD_SHARE_V1",
    }


def detailed_treatment_digest(policy):
    return sha256(json.dumps(detailed_treatment_payload(policy), sort_keys=True,
                             separators=(",", ":")).encode("ascii")).hexdigest()


def detailed_treatment_from_payload(payload, *, expected_sha256, school_id, academic_year_id):
    """Reconstruct exact reviewed bytes with an independently supplied digest.

    A matching digest authenticates content identity, not the caller's authority
    or evidence. The eventual persistence path must authorize the school/year
    and read the independently approved digest from its immutable record.
    """
    names = {"version", "school_id", "academic_year_id", "reporting_year", "balance_date",
             "secured_debt_mode", "missing_value_mode", "profile_schema", "fields",
             "expense_treatment", "business_treatment"}
    if type(payload) is not dict or set(payload) != names:
        _fail("detailed_treatment_payload_invalid")
    if (type(payload["balance_date"]) is not str or type(payload["fields"]) is not list
            or len(payload["fields"]) != len(_MONEY_PATHS)):
        _fail("detailed_treatment_payload_invalid")
    try:
        valuation = date.fromisoformat(payload["balance_date"])
    except ValueError:
        _fail("detailed_treatment_payload_invalid")
    if any(type(row) is not list or len(row) != 2 or any(type(item) is not str for item in row)
           for row in payload["fields"]):
        _fail("detailed_treatment_payload_invalid")
    policy = DetailedFinancialTreatmentPolicy(
        payload["school_id"], payload["academic_year_id"], payload["version"],
        payload["reporting_year"], valuation, payload["secured_debt_mode"], payload["missing_value_mode"],
        tuple(DetailedFieldTreatment(*row) for row in payload["fields"]),
    )
    if detailed_treatment_payload(policy) != payload:
        _fail("detailed_treatment_payload_invalid")
    if (type(expected_sha256) is not str or len(expected_sha256) != 64
            or any(c not in "0123456789abcdef" for c in expected_sha256)
            or not compare_digest(detailed_treatment_digest(policy), expected_sha256)
            or school_id != policy.school_id or academic_year_id != policy.academic_year_id):
        _fail("detailed_treatment_policy_binding_mismatch")
    return policy


def _applicable(group, field, row):
    if group == "housing":
        return row["tenure"] == "OWN"
    if group == "vehicles":
        if field == "market_value":
            return row["ownership"] != "LEASED"
        if field == "loan_balance":
            return row["ownership"] == "FINANCED"
    return True


def _rows(profile, group):
    if group in _PRESENCE:
        declared = profile.get("circumstances", {}).get(_PRESENCE[group])
        if declared == "NO":
            return ()
        if declared != "YES" or group not in profile:
            _fail("detailed_treatment_presence_unresolved")
        return profile[group]
    if group not in profile:
        _fail("detailed_treatment_section_incomplete")
    return (profile[group],)


def _deductible_secured_debt(amount, asset, mode):
    if mode == "CAP_AT_ASSET_VALUE":
        return min(amount, asset)
    return amount


def _business_projection(profile, rules, policy):
    """Use itemized household shares once; an existing summary must reconcile.

    Losses require a reviewed treatment; never silently discard or subtract
    them. Gross assets and liabilities are supporting details only, not a
    second asset/debt basis. No draft is mutated.
    """
    presence = profile.get("circumstances", {}).get("has_businesses")
    if presence is None:
        return profile
    records = profile.get("businesses", [])
    if presence == "YES" and not records:
        _fail("detailed_treatment_business_incomplete")
    result = dict(profile)
    for group, field, disposition in (("income", "income_annual", _INCOME),
                                      ("assets", "net_equity", _ASSET)):
        if rules[f"{group}.business"] != disposition:
            continue
        summary = dict(profile.get(group, {}))
        if presence == "YES":
            if group == "income" and any(row.get("loss_annual", 0) > 0 for row in records):
                _fail("detailed_treatment_business_loss_review_required")
            if any(field not in row for row in records):
                _fail("detailed_treatment_business_incomplete")
            if group == "assets":
                valuation = policy.balance_date.isoformat()
                if any(row.get("balance_date") != valuation for row in records):
                    _fail("detailed_treatment_balance_date_mismatch")
                if summary.get("balance_date", valuation) != valuation:
                    _fail("detailed_treatment_balance_date_mismatch")
                summary["balance_date"] = valuation
        total = sum(row[field] for row in records)
        if "business" in summary and summary["business"] != total:
            _fail("detailed_treatment_business_summary_mismatch")
        if records or group == "income" or "balance_date" in summary:
            summary["business"] = total
        else:
            summary.pop("business", None)
        result[group] = summary
    return result


def project_detailed_finances(*, profile, policy, expected_policy_sha256,
                               school_id, academic_year_id, sources_distinct):
    """Return the existing aggregate projection without changing its contract."""
    totals, _ = project_detailed_finances_with_components(
        profile=profile, policy=policy, expected_policy_sha256=expected_policy_sha256,
        school_id=school_id, academic_year_id=academic_year_id, sources_distinct=sources_distinct)
    return totals


def project_detailed_finances_with_components(*, profile, policy, expected_policy_sha256,
                                               school_id, academic_year_id, sources_distinct):
    """Normalize a detailed profile and expose the exact policy-selected components.

    Required assessed values must be explicit unless the policy permits a
    section-level attestation that omitted amounts do not apply. Zero remains
    distinct from unanswered. Repeated groups require a positive declaration or an
    explicit absence. Changed income requires separate reviewed evidence.
    The caller supplies source-distinctness only after reviewing the scope of
    reported totals; this boolean is not proof of independent verification.
    """
    rules = _validate_policy(policy)
    digest = detailed_treatment_digest(policy)
    if (type(expected_policy_sha256) is not str or expected_policy_sha256 != digest
            or school_id != policy.school_id or academic_year_id != policy.academic_year_id):
        _fail("detailed_treatment_policy_binding_mismatch")
    if sources_distinct is not True:
        _fail("detailed_treatment_sources_unresolved")
    validate_detailed_profile(profile, reporting_year=policy.reporting_year)
    if profile.get("circumstances", {}).get("income_changed") != "NO":
        _fail("detailed_treatment_income_review_required")

    profile = _business_projection(profile, rules, policy)
    totals = {_INCOME: 0, _ASSET: 0, _LIABILITY: 0}
    components = []
    for group in sorted(GROUPS):
        selected = sorted((path.split(".", 1)[1], disposition)
                          for path, disposition in rules.items()
                          if path.startswith(group + ".") and disposition != _INFORMATIONAL)
        if not selected:
            continue
        rows = _rows(profile, group)
        if not rows:
            components.append(DetailedFinancialComponent(group, None,
                tuple((field, "DECLARED_ABSENT", None) for field, _ in selected), 0, 0, 0))
        for index, row in enumerate(rows):
            subtotals = {_INCOME: 0, _ASSET: 0, _LIABILITY: 0}
            fields = []
            secured = 0
            asset_value = 0
            for field, disposition in selected:
                if not _applicable(group, field, row):
                    fields.append((field, "NOT_APPLICABLE", None))
                    continue
                if field not in row:
                    if (policy.missing_value_mode == "ATTESTED_NOT_APPLICABLE"
                            and group in COVERAGE_GROUPS and row.get("complete") == "YES"):
                        fields.append((field, "ATTESTED_NOT_APPLICABLE", None))
                        continue
                    _fail("detailed_treatment_required_value_missing")
                value = row[field]
                fields.append((field, "VALUE", value))
                if disposition in (_ASSET, _LIABILITY) and row.get("balance_date") != policy.balance_date.isoformat():
                    _fail("detailed_treatment_balance_date_mismatch")
                if f"{group}.{field}" in _SECURED:
                    secured += value
                else:
                    subtotals[disposition] += value
                    if disposition == _ASSET and field == "market_value":
                        asset_value = value
            subtotals[_LIABILITY] += _deductible_secured_debt(secured, asset_value, policy.secured_debt_mode)
            components.append(DetailedFinancialComponent(group, index, tuple(fields),
                subtotals[_INCOME], subtotals[_ASSET], subtotals[_LIABILITY]))
            for disposition, amount in subtotals.items():
                totals[disposition] += amount
    return (DetailedFinancialTotals(policy.version, digest, totals[_INCOME], totals[_ASSET], totals[_LIABILITY]),
            tuple(components))


def calculate_detailed_need_candidate(*, profile, treatment, expected_treatment_sha256,
                                      school_id, academic_year_id, sources_distinct,
                                      region_code, adults, children, address_verified,
                                      tuition_cents, allowance_table, regional_policy):
    """Use the established need formula without deducting reported living costs twice."""
    totals = project_detailed_finances(
        profile=profile, policy=treatment, expected_policy_sha256=expected_treatment_sha256,
        school_id=school_id, academic_year_id=academic_year_id, sources_distinct=sources_distinct,
    )
    if "residential_zip5" in profile.get("housing", {}):
        _fail("regional_need_residential_policy_unavailable")
    need = calculate_fictional_regional_need(
        inputs=FictionalRegionalNeedInput(
            region_code, adults, children, address_verified,
            totals.income_cents, totals.assets_cents, totals.deductible_liabilities_cents, tuition_cents,
        ),
        table=allowance_table, policy=regional_policy,
    )
    return DetailedNeedCandidate(totals, need)
