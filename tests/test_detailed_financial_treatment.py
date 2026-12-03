"""Detailed intake treatment uses explicit scope, policy and complete evidence."""
from dataclasses import replace
from datetime import date
import json
from unittest import TestCase

from jireh.financial_aid.assessment_contract import CandidateAssessmentError
from jireh.financial_aid.detailed_financial_profile import PROFILE_VERSION
from jireh.financial_aid.detailed_financial_treatment import (
    DetailedFieldTreatment, DetailedFinancialTreatmentPolicy, calculate_detailed_need_candidate,
    detailed_treatment_digest, detailed_treatment_from_payload, detailed_treatment_paths,
    detailed_treatment_payload, project_detailed_finances, project_detailed_finances_with_components,
)
from jireh.financial_aid.regional_need import (
    FictionalLivingAllowance, FictionalLivingAllowanceTable, FictionalRegionalNeedPolicy,
)


_SCHOOL = "11111111-1111-4111-8111-111111111111"
_YEAR = "22222222-2222-4222-8222-222222222222"
_BALANCE = date(2026, 6, 30)
_SELECTED = {
    "income.wages": "INCOME",
    "income.interest_dividends": "INCOME",
    "assets.checking": "ASSET",
    "housing.market_value": "ASSET",
    "housing.mortgage_balance": "LIABILITY",
    "housing.equity_loan_balance": "LIABILITY",
    "vehicles.market_value": "ASSET",
    "vehicles.loan_balance": "LIABILITY",
    "properties.market_value": "ASSET",
    "properties.mortgage_balance": "LIABILITY",
    "debts.credit_cards": "LIABILITY",
}


def treatment(**overrides):
    selected = _SELECTED | overrides
    return DetailedFinancialTreatmentPolicy(
        _SCHOOL, _YEAR, "fictional-detailed-test-v1", 2026, _BALANCE, "CAP_AT_ASSET_VALUE",
        "EXPLICIT_VALUES_ONLY",
        tuple(DetailedFieldTreatment(path, selected.get(path, "INFORMATIONAL"))
              for path, _ in detailed_treatment_paths()),
    )


def profile():
    balance_date = _BALANCE.isoformat()
    return {
        "version": PROFILE_VERSION, "reporting_year": 2026,
        "circumstances": {"has_properties": "NO", "has_vehicles": "YES", "income_changed": "NO",
                          "tuition_contribution": 30000},
        "income": {"wages": 100000, "interest_dividends": 0},
        "assets": {"checking": 20000, "retirement": 9000000, "balance_date": balance_date},
        "debts": {"credit_cards": 4000, "balance_date": balance_date},
        "housing": {"tenure": "OWN", "market_value": 100000, "mortgage_balance": 90000,
                    "equity_loan_balance": 30000, "mortgage_monthly": 2000,
                    "property_tax_annual": 1000, "tax_in_mortgage": "YES",
                    "balance_date": balance_date},
        "vehicles": [
            {"ownership": "FINANCED", "make_model": "Sample sedan", "model_year": 2022,
             "market_value": 10000, "loan_balance": 10000, "payment_monthly": 1000,
             "balance_date": balance_date},
            {"ownership": "LEASED", "make_model": "Sample wagon", "model_year": 2024,
             "payment_monthly": 2000},
        ],
        "expenses": {"medical": 10000, "electricity": 4000, "federal_taxes": 1000},
    }


class DetailedFinancialTreatmentTests(TestCase):
    def project(self, data=None, rules=None, **overrides):
        rules = rules or treatment()
        params = dict(profile=profile() if data is None else data, policy=rules,
                      expected_policy_sha256=detailed_treatment_digest(rules),
                      school_id=_SCHOOL, academic_year_id=_YEAR, sources_distinct=True)
        return project_detailed_finances(**(params | overrides))

    def test_policy_payload_roundtrip_and_binding(self):
        policy = treatment()
        payload = json.loads(json.dumps(detailed_treatment_payload(policy)))
        binding = dict(expected_sha256=detailed_treatment_digest(policy),
                       school_id=_SCHOOL, academic_year_id=_YEAR)
        self.assertEqual(detailed_treatment_from_payload(payload, **binding), policy)
        for changed in (
            {**binding, "expected_sha256": "0" * 64},
            {**binding, "school_id": _YEAR},
            {**binding, "academic_year_id": _SCHOOL},
        ):
            with self.assertRaises(CandidateAssessmentError):
                detailed_treatment_from_payload(payload, **changed)
        for altered in (
            {**payload, "reporting_year": True},
            {**payload, "balance_date": "20260630"},
            {**payload, "expense_treatment": "DEDUCT_EVERY_EXPENSE"},
            {**payload, "fields": list(reversed(payload["fields"]))},
            {**payload, "fields": payload["fields"][:-1]},
            {**payload, "fields": [payload["fields"][0]] + payload["fields"][:-1]},
            {**payload, "unexpected": "value"},
            {**payload, "secured_debt_mode": "FULL_BALANCE"},
        ):
            with self.subTest(altered=tuple(altered.keys())), self.assertRaises(CandidateAssessmentError):
                detailed_treatment_from_payload(altered, **binding)

    def test_explicit_policy_and_paired_debt_cap(self):
        result = self.project()
        self.assertEqual((result.income_cents, result.assets_cents, result.deductible_liabilities_cents),
                         (100000, 130000, 114000))
        full = self.project(rules=replace(treatment(), secured_debt_mode="FULL_BALANCE"))
        self.assertEqual(full.deductible_liabilities_cents, 134000)
        # No rent/mortgage payment, tax, tuition, or medical expense changes
        # the income basis. Neither lease nor excluded retirement adds assets.
        data = profile()
        data["expenses"]["medical"] = 9999999
        self.assertEqual(self.project(data), result)

    def test_components_preserve_exact_values_absence_and_secured_debt_cap(self):
        rules = treatment()
        data = profile()
        params = dict(profile=data, policy=rules, expected_policy_sha256=detailed_treatment_digest(rules),
                      school_id=_SCHOOL, academic_year_id=_YEAR, sources_distinct=True)
        totals, components = project_detailed_finances_with_components(**params)
        self.assertEqual(totals, self.project())
        self.assertEqual(sum(row.income_cents for row in components), totals.income_cents)
        self.assertEqual(sum(row.assets_cents for row in components), totals.assets_cents)
        self.assertEqual(sum(row.deductible_liabilities_cents for row in components),
                         totals.deductible_liabilities_cents)
        rows = {(row.group, row.row_index): row for row in components}
        self.assertIn(("interest_dividends", "VALUE", 0), rows["income", 0].fields)
        self.assertEqual(rows["housing", 0].deductible_liabilities_cents, 100000)
        self.assertIn(("mortgage_balance", "VALUE", 90000), rows["housing", 0].fields)
        self.assertIn(("equity_loan_balance", "VALUE", 30000), rows["housing", 0].fields)
        self.assertEqual(rows["properties", None].fields,
                         (("market_value", "DECLARED_ABSENT", None),
                          ("mortgage_balance", "DECLARED_ABSENT", None)))
        self.assertEqual(rows["vehicles", 1].fields,
                         (("loan_balance", "NOT_APPLICABLE", None), ("market_value", "NOT_APPLICABLE", None)))
        omitted = profile()
        del omitted["income"]["interest_dividends"]
        omitted["income"]["complete"] = "YES"
        attested = replace(rules, missing_value_mode="ATTESTED_NOT_APPLICABLE")
        _, omitted_components = project_detailed_finances_with_components(**(params | {
            "profile": omitted, "policy": attested, "expected_policy_sha256": detailed_treatment_digest(attested)}))
        income = next(row for row in omitted_components if row.group == "income")
        self.assertIn(("interest_dividends", "ATTESTED_NOT_APPLICABLE", None), income.fields)

    def test_exact_need_formula_applies_regional_allowance_once(self):
        rules = treatment()
        table = FictionalLivingAllowanceTable("fictional-budget-v1", 2026, (
            FictionalLivingAllowance("fictional-region-a", 1, 2, 10000),
            FictionalLivingAllowance("fictional-region-b", 1, 2, 40000),
            FictionalLivingAllowance("fictional-region-a", 2, 1, 20000),
        ))
        regional = FictionalRegionalNeedPolicy(
            "fictional-budget-v1", 2026,
            "7e9815cf60beacc4f2bf815fa5835eaaf1a2fbfae621687a14186e9d0b267ae2",
            5000, 2500, "HALF_UP",
        )
        result = calculate_detailed_need_candidate(
            profile=profile(), treatment=rules, expected_treatment_sha256=detailed_treatment_digest(rules),
            school_id=_SCHOOL, academic_year_id=_YEAR, sources_distinct=True, region_code="fictional-region-a",
            adults=1, children=2, address_verified=True, tuition_cents=85000,
            allowance_table=table, regional_policy=regional,
        )
        self.assertEqual(result.regional_need.available_income_cents, 90000)
        self.assertEqual(result.regional_need.net_assets_cents, 16000)
        self.assertEqual(result.regional_need.expected_contribution_cents, 49000)
        self.assertEqual(result.regional_need.unmet_tuition_cents, 36000)
        self.assertTrue(result.requires_school_authorization)
        self.assertFalse(result.financial_verification_established)

    def test_missing_not_zero_and_explicit_presence(self):
        data = profile()
        del data["income"]["interest_dividends"]
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_required_value_missing$"):
            self.project(data)
        data = profile()
        del data["circumstances"]["has_properties"]
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_presence_unresolved$"):
            self.project(data)
        data = profile()
        data["circumstances"]["has_properties"] = "YES"
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_presence_unresolved$"):
            self.project(data)
        data["properties"] = [{"property_type": "RENTAL", "market_value": 50000, "mortgage_balance": 0,
                               "balance_date": _BALANCE.isoformat()}]
        self.assertEqual(self.project(data).assets_cents, 180000)

    def test_attested_nonapplicable_fields_require_explicit_policy_and_answer(self):
        data = profile()
        del data["income"]["interest_dividends"]
        rules = replace(treatment(), missing_value_mode="ATTESTED_NOT_APPLICABLE")
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_required_value_missing$"):
            self.project(data, rules)
        data["income"]["complete"] = "YES"
        self.assertEqual(self.project(data, rules).income_cents, 100000)
        with self.assertRaises(CandidateAssessmentError):
            self.project(data)
        data["income"]["complete"] = "NO"
        with self.assertRaises(CandidateAssessmentError):
            self.project(data, rules)

    def test_business_detail_reconciles_summary_without_double_counting(self):
        data = profile()
        data["circumstances"]["has_businesses"] = "YES"
        data["businesses"] = [
            {"reference": "Sample firm", "business_type": "PARTNERSHIP", "ownership_percent": 5000,
             "income_annual": 20000, "net_equity": 30000, "gross_assets": 50000, "liabilities": 20000,
             "balance_date": _BALANCE.isoformat()},
        ]
        rules = treatment(**{"income.business": "INCOME", "assets.business": "ASSET"})
        result = self.project(data, rules)
        self.assertEqual((result.income_cents, result.assets_cents, result.deductible_liabilities_cents),
                         (120000, 160000, 114000))
        data["income"]["business"] = 20000
        data["assets"]["business"] = 30000
        self.assertEqual(self.project(data, rules), result)
        data["income"]["business"] = 20001
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_business_summary_mismatch$"):
            self.project(data, rules)
        del data["income"]["business"]
        data["businesses"][0]["income_annual"] = 0
        data["businesses"][0]["loss_annual"] = 1000
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_business_loss_review_required$"):
            self.project(data, rules)

    def test_renter_and_explicit_no_vehicles_do_not_need_owner_balances(self):
        data = profile()
        data["housing"] = {"tenure": "RENT", "rent_monthly": 1000}
        data["circumstances"]["has_vehicles"] = "NO"
        del data["vehicles"]
        result = self.project(data)
        self.assertEqual((result.assets_cents, result.deductible_liabilities_cents), (20000, 4000))

    def test_policy_drift_wrong_scope_unresolved_evidence(self):
        for overrides in (
            {"expected_policy_sha256": "0" * 64}, {"school_id": _YEAR},
            {"academic_year_id": _SCHOOL}, {"sources_distinct": False}, {"sources_distinct": 1},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(CandidateAssessmentError):
                self.project(**overrides)
        data = profile()
        data["assets"]["balance_date"] = "2026-07-01"
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_balance_date_mismatch$"):
            self.project(data)
        data = profile()
        data["circumstances"]["income_changed"] = "YES"
        with self.assertRaisesRegex(CandidateAssessmentError, "^detailed_treatment_income_review_required$"):
            self.project(data)

    def test_rule_inventory_and_no_unpaired_debt_or_automatic_expense_deduction(self):
        rules = treatment()
        for invalid in (
            replace(rules, fields=rules.fields[:-1]),
            replace(rules, fields=(*rules.fields, rules.fields[0])),
            treatment(**{"expenses.medical": "LIABILITY"}),
            treatment(**{"housing.market_value": "INFORMATIONAL"}),
        ):
            with self.assertRaises(CandidateAssessmentError):
                detailed_treatment_digest(invalid)
        self.assertEqual(detailed_treatment_digest(rules),
                         detailed_treatment_digest(replace(rules, fields=tuple(reversed(rules.fields)))))
