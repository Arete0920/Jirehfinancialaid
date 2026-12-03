"""Admit versioned geographic inputs from a published fictional policy and frozen case."""

from datetime import date
from hmac import compare_digest

from .assessment_contract import CandidateAssessmentError
from .geographic_need import (
    ExpenseCategory, GeographicAllowance, GeographicAllowanceBreakdown,
    _breakdown_index, geographic_policy_from_payload,
)
from .hud_safmr import (
    FY2027_DATASET_VERSION, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256,
    FY2027_EFFECTIVE_FROM, FY2027_EFFECTIVE_UNTIL, FY2027_NORMALIZED_SCHEMA, FY2027_WORKBOOK_SHA256,
)
from .regional_need import FictionalLivingAllowance, FictionalLivingAllowanceTable, _living_allowance_index
from .submitted_aid_policy import SubmittedAidError, exact, fail, integer


_HUD_PIN = {
    "dataset_version": FY2027_DATASET_VERSION,
    "dataset_schema": FY2027_NORMALIZED_SCHEMA,
    "workbook_sha256": FY2027_WORKBOOK_SHA256,
    "extract_sha256": FY2027_DEMO_SHA256,
}
_HOUSING_CATEGORIES = sorted((ExpenseCategory.SHELTER, ExpenseCategory.BASIC_UTILITIES))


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
