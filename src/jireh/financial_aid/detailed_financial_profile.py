"""Versioned fictional detailed intake. No assessment or deduction rules."""
from datetime import date
from decimal import Decimal

from .hud_safmr import valid_zip5
from .questionnaire_validation import QuestionnaireValidationError

PROFILE_VERSION = "fictional-financial-detail-v1"
MAX_ROWS = 32
MAX_CENTS = 100_000_000
YES_NO = ("YES", "NO")
PROPERTY_FIELDS = {
    "property_type": ("choice", "Property type", ("RENTAL", "VACATION", "LAND", "OTHER")),
    "purchase_year": ("year", "Year purchased"),
    "purchase_price": ("money", "Purchase price (USD)"),
    "market_value": ("balance", "Current market value (USD)"),
    "mortgage_balance": ("balance", "Remaining mortgage principal (USD)"),
    "equity_loan_balance": ("balance", "Home equity loan balance (USD)"),
    "balance_date": ("date", "Date of property and loan balances"),
    "mortgage_monthly": ("money", "Monthly mortgage payment (USD)"),
    "mortgage_interest_annual": ("money", "Annual mortgage interest (USD)"),
    "property_tax_annual": ("money", "Annual property taxes (USD)"),
    "insurance_annual": ("money", "Annual property insurance (USD)"),
    "tax_in_mortgage": ("choice", "Are property taxes included in the mortgage?", YES_NO),
    "insurance_in_mortgage": ("choice", "Is insurance included in the mortgage?", YES_NO),
    "hoa_monthly": ("money", "Monthly HOA or association dues (USD)"),
    "refinanced": ("choice", "Has this property been refinanced?", YES_NO),
    "refinance_year": ("year", "Year refinanced"),
    "refinance_amount": ("money", "Refinanced amount (USD)"),
}
HOUSING_FIELDS = {
    "residential_zip5": ("zip5", "Residential ZIP code"),
    "tenure": ("choice", "Do you own or rent your home?", ("OWN", "RENT", "SHARED", "OTHER")),
    **{key: val for key, val in PROPERTY_FIELDS.items() if key != "property_type"},
    "rent_monthly": ("money", "Monthly rent (USD)"),
    "renters_insurance_annual": ("money", "Annual renters insurance (USD)"),
    "utilities_in_rent": ("choice", "Are utilities included in rent?", YES_NO),
    "housing_assistance_monthly": ("money", "Monthly housing assistance (USD)"),
}
OWNER_FIELDS = frozenset(PROPERTY_FIELDS) - {"property_type"}
RENTER_FIELDS = frozenset(("rent_monthly", "renters_insurance_annual", "utilities_in_rent"))
VEHICLE_FIELDS = {
    "ownership": ("choice", "How is this vehicle held?", ("OWNED", "FINANCED", "LEASED")),
    "make_model": ("text", "Make and model (fictional only)"),
    "model_year": ("year", "Model year"),
    "market_value": ("balance", "Estimated vehicle value (USD)"),
    "loan_balance": ("balance", "Remaining vehicle loan (USD)"),
    "balance_date": ("date", "Date of vehicle and loan balances"),
    "payment_monthly": ("money", "Monthly loan or lease payment (USD)"),
}


def annual_fields(labels):
    return {key: ("money", label + " (annual USD)") for key, label in labels.items()}


def balance_fields(labels):
    return {key: ("balance", label + " (USD)") for key, label in labels.items()}


EXPENSE_FIELDS = annual_fields({
    "electricity": "Electricity", "heating": "Heating fuel or gas",
    "water_sewer": "Water and sewer", "trash": "Waste collection",
    "phone_internet": "Telephone and internet",
    "auto_insurance": "Automobile insurance", "fuel": "Vehicle fuel",
    "vehicle_maintenance": "Vehicle maintenance and registration",
    "public_transport": "Public transportation",
    "groceries": "Groceries and household necessities", "clothing": "Clothing",
    "life_insurance": "Life insurance", "health_insurance": "Health insurance paid by household",
    "medical": "Unreimbursed medical, dental and vision expenses",
    "childcare": "Childcare", "eldercare": "Eldercare",
    "dependent_support": "Support for other dependents",
    "child_support_paid": "Child support paid", "alimony_paid": "Alimony paid",
    "federal_taxes": "Federal income taxes", "state_local_taxes": "State and local income taxes",
    "retirement_contributions": "Retirement contributions",
    "charitable_giving": "Charity and church giving",
    "other_loan_payments": "Other loan payments", "other": "Other household expenses",
})
INCOME_FIELDS = annual_fields({
    "wages": "Gross wages and salaries", "business": "Business income total (only if not itemized below)",
    "interest_dividends": "Interest and dividends", "capital_gains": "Capital gains",
    "rental": "Rental income", "trust": "Trust and inheritance distributions",
    "retirement": "Retirement income", "social_security": "Social Security benefits",
    "disability": "Disability benefits", "unemployment": "Unemployment benefits",
    "child_support": "Child support received", "alimony": "Alimony received",
    "gifts": "Gifts and third-party support", "other": "Other income",
})
ASSET_FIELDS = {
    "balance_date": ("date", "Date of account balances"),
    **balance_fields({
        "checking": "Checking accounts", "savings": "Savings and money market accounts",
        "cds": "Certificates of deposit", "investments": "Stocks, bonds and securities",
        "trusts": "Trusts and inheritance assets", "retirement": "Retirement accounts",
        "business": "Reported business equity total (only if not itemized separately)",
        "other": "Other assets (exclude real estate and vehicles)",
    }),
}
DEBT_FIELDS = {
    "balance_date": ("date", "Date of debt balances"),
    **balance_fields({
        "credit_cards": "Credit card balances", "personal_loans": "Personal loans",
        "student_loans": "Education loans",
        "other": "Other debt (exclude mortgages, vehicle loans and business liabilities included in equity)",
    }),
}
EDUCATION_FIELDS = {
    "dependent_label": ("text", "Fictional dependent reference"),
    "school_level": ("choice", "Education level", ("PRESCHOOL", "K12", "COLLEGE", "OTHER")),
    "tuition": ("money", "Annual tuition and required fees (USD)"),
    "scholarships": ("money", "Annual scholarships and grants (USD)"),
    "third_party_tuition": ("money", "Annual third-party tuition contributions (USD)"),
    "education_savings": ("balance", "Education savings including 529 accounts (USD)"),
    "trust_balance": ("balance", "Student trust balance (USD)"),
    "balance_date": ("date", "Date of education savings and trust balances"),
    "student_income": ("money", "Annual student income or benefits (USD)"),
}
BUSINESS_FIELDS = {
    "reference": ("text", "Fictional business reference"),
    "business_type": ("choice", "Business type", ("SOLE_PROPRIETOR", "PARTNERSHIP", "S_CORPORATION", "C_CORPORATION", "OTHER")),
    "ownership_percent": ("percentage", "Household ownership percentage"),
    "income_annual": ("money", "Household share of annual business income (USD)"),
    "loss_annual": ("money", "Household share of annual business loss, if any (USD)"),
    "gross_assets": ("balance", "Household share of business assets (USD)"),
    "liabilities": ("balance", "Household share of business liabilities (USD)"),
    "net_equity": ("balance", "Household share of reported nonnegative business equity (USD)"),
    "balance_date": ("date", "Date of business asset and debt balances"),
}
PRESENCE_FIELDS = {
    "properties": "has_properties",
    "vehicles": "has_vehicles",
    "education": "has_education_costs",
    "businesses": "has_businesses",
}
CIRCUMSTANCE_FIELDS = {
    "has_businesses": ("choice", "Does anyone in the household own a business or have self-employment income?", YES_NO),
    "has_properties": ("choice", "Do you own other real estate?", YES_NO),
    "has_vehicles": ("choice", "Do you own or lease any vehicles?", YES_NO),
    "has_education_costs": ("choice", "Do any dependents have education costs, savings, trusts or income?", YES_NO),
    "sources_distinct": ("choice", "Have you reported each income source, asset and debt only once?", YES_NO),
    "income_changed": ("choice", "Has household income changed significantly?", YES_NO),
    "income_change": ("choice", "Type of income change", ("JOB_LOSS", "REDUCED_HOURS", "NEW_JOB", "BUSINESS_CHANGE", "OTHER")),
    "expected_income": ("money", "Expected annual household income (USD)"),
    "extraordinary_expenses": ("money", "Annual extraordinary expenses (USD; not counted elsewhere)"),
    "family_change": ("choice", "Significant household change?", YES_NO),
    "tuition_contribution": ("money", "Annual amount family expects to contribute to tuition (USD)"),
}
# An explicit Yes permits a reviewed treatment policy to distinguish a
# confirmed non-applicable blank from an unfinished answer. It does not
# verify the answers or make a financial policy decision.
COVERAGE_GROUPS = frozenset(("income", "assets", "debts", "expenses"))
for _fields, _label in ((INCOME_FIELDS, "income sources"), (ASSET_FIELDS, "financial assets"),
                        (DEBT_FIELDS, "other debts"), (EXPENSE_FIELDS, "household expenses")):
    _fields["complete"] = ("choice", f"Have you listed all applicable {_label}? Select Yes only if blanks do not apply.", YES_NO)

GROUPS = {
    "circumstances": ("Household circumstances", CIRCUMSTANCE_FIELDS, False),
    "income": ("Income", INCOME_FIELDS, False),
    "businesses": ("Business and self-employment", BUSINESS_FIELDS, True),
    "housing": ("Housing", HOUSING_FIELDS, False),
    "properties": ("Other real estate", PROPERTY_FIELDS, True),
    "vehicles": ("Vehicles", VEHICLE_FIELDS, True),
    "expenses": ("Household expenses", EXPENSE_FIELDS, False),
    "assets": ("Savings and investments", ASSET_FIELDS, False),
    "debts": ("Other debts", DEBT_FIELDS, False),
    "education": ("Dependent education costs", EDUCATION_FIELDS, True),
}


def _invalid():
    raise QuestionnaireValidationError("detailed_profile_invalid")


def _validate_row(row, fields, year):
    if type(row) is not dict or not row or set(row) - set(fields):
        _invalid()
    for key, value in row.items():
        kind = fields[key][0]
        if kind in ("money", "balance"):
            if type(value) is not int or not 0 <= value <= MAX_CENTS:
                _invalid()
        elif kind == "choice":
            if type(value) is not str or value not in fields[key][2]:
                _invalid()
        elif kind == "percentage":
            if type(value) is not int or not 1 <= value <= 10000:
                _invalid()
        elif kind == "year":
            if type(value) is not int or not 1900 <= value <= year + 1:
                _invalid()
        elif kind == "zip5":
            if not valid_zip5(value):
                _invalid()
        elif kind == "text":
            if type(value) is not str or not 1 <= len(value) <= 80 or value != value.strip() or not value.isprintable():
                _invalid()
        elif kind == "date":
            try:
                if type(value) is not str or date.fromisoformat(value).isoformat() != value:
                    _invalid()
            except (TypeError, ValueError):
                _invalid()
        else:
            _invalid()
    if any(fields[key][0] == "balance" for key in row) and "balance_date" not in row:
        _invalid()


def _property_rules(row):
    if row.get("refinanced") != "YES" and {"refinance_year", "refinance_amount"} & row.keys():
        _invalid()
    if "purchase_year" in row and row.get("refinance_year", row["purchase_year"]) < row["purchase_year"]:
        _invalid()


def validate_detailed_profile(profile, *, reporting_year=None):
    if type(profile) is not dict or set(profile) - {"version", "reporting_year", *GROUPS}:
        _invalid()
    year = profile.get("reporting_year")
    if (profile.get("version") != PROFILE_VERSION or type(year) is not int
            or not 1900 <= year <= 9998 or (reporting_year is not None and year != reporting_year)):
        _invalid()
    for key, (_, fields, repeat) in GROUPS.items():
        if key not in profile:
            continue
        value = profile[key]
        if repeat:
            if type(value) is not list or not 1 <= len(value) <= MAX_ROWS:
                _invalid()
            rows = value
        else:
            rows = [value]
        for row in rows:
            _validate_row(row, fields, year)
            if key == "housing":
                tenure = row.get("tenure")
                if ((tenure is None and row.keys() - {"residential_zip5"})
                        or tenure != "OWN" and row.keys() & OWNER_FIELDS
                        or tenure != "RENT" and row.keys() & RENTER_FIELDS):
                    _invalid()
                _property_rules(row)
            elif key == "properties":
                if "property_type" not in row:
                    _invalid()
                _property_rules(row)
            elif key == "vehicles":
                if not {"ownership", "make_model", "model_year"} <= row.keys():
                    _invalid()
                if row["ownership"] in ("OWNED", "LEASED") and row.get("loan_balance", 0) != 0:
                    _invalid()
                if row["ownership"] == "LEASED" and "market_value" in row:
                    _invalid()
                if row["ownership"] == "OWNED" and row.get("payment_monthly", 0) != 0:
                    _invalid()
            elif key == "education":
                if not {"dependent_label", "school_level"} <= row.keys():
                    _invalid()
                if ("tuition" in row and
                        row.get("scholarships", 0) + row.get("third_party_tuition", 0) > row["tuition"]):
                    _invalid()
            elif key == "businesses":
                if not {"reference", "business_type", "ownership_percent"} <= row.keys():
                    _invalid()
                if row.get("income_annual", 0) > 0 and row.get("loss_annual", 0) > 0:
                    _invalid()
    circumstances = profile.get("circumstances", {})
    for group, flag in PRESENCE_FIELDS.items():
        if circumstances.get(flag) == "NO" and group in profile:
            _invalid()
    businesses = profile.get("businesses", [])
    if businesses:
        if circumstances.get("has_businesses") != "YES":
            _invalid()
        references = [row["reference"].casefold() for row in businesses]
        if len(set(references)) != len(references):
            _invalid()
    if circumstances.get("has_businesses") == "NO" and (
            profile.get("income", {}).get("business", 0) or profile.get("assets", {}).get("business", 0)):
        _invalid()
    if circumstances.get("income_changed") != "YES" and {"income_change", "expected_income"} & circumstances.keys():
        _invalid()
    return profile


def detailed_profile_readback(profile):
    """Render reported values only; no inferred zero, annualization or aid calculation."""
    validate_detailed_profile(profile)
    result = []
    for key, (title, fields, repeat) in GROUPS.items():
        if key not in profile:
            continue
        records = profile[key] if repeat else [profile[key]]
        result.append({"title": title, "records": [
            [{"label": spec[1], "value": (
                "$" + format(Decimal(row[field]) / 100, ",.2f") if spec[0] in ("money", "balance") else
                format(Decimal(row[field]) / 100, ".2f") + "%" if spec[0] == "percentage" else
                row[field].replace("_", " ").title() if spec[0] == "choice" else str(row[field])
            )} for field, spec in fields.items() if field in row] for row in records
        ]})
    return result


def illustrative_document_checklist(profile):
    """Fictional preparation guidance, not school-mandated evidence or verification."""
    validate_detailed_profile(profile)
    checklist = ["Tax return or other evidence of annual household income"]
    income = profile.get("income", {})
    circumstances = profile.get("circumstances", {})
    housing = profile.get("housing", {}).get("tenure")
    if income.get("wages", 0) > 0:
        checklist.append("Wage statements and recent earnings records")
    if profile.get("businesses") or income.get("business", 0) > 0 or circumstances.get("has_businesses") == "YES":
        checklist.append("Business tax return, profit and loss statement, ownership and balance sheet records")
    if housing == "OWN":
        checklist.append("Property valuation, mortgage, property tax and insurance statements")
    elif housing == "RENT":
        checklist.append("Rental agreement and rental payment evidence")
    if profile.get("properties"):
        checklist.append("Additional property valuation, mortgage and rental income records")
    if profile.get("vehicles"):
        checklist.append("Vehicle valuation and applicable loan or lease statements")
    if profile.get("assets"):
        checklist.append("Account and investment balance statements")
    if profile.get("debts"):
        checklist.append("Outstanding debt balance statements")
    if profile.get("education"):
        checklist.append("Dependent tuition, scholarship and education account statements")
    if circumstances.get("income_changed") == "YES" or circumstances.get("extraordinary_expenses", 0) > 0:
        checklist.append("Evidence of changed income or extraordinary household costs")
    return checklist
