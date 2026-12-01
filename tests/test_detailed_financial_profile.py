"""Pure contract tests for versioned detailed intake."""
import unittest

from jireh.financial_aid.detailed_financial_profile import PROFILE_VERSION, validate_detailed_profile
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError


class DetailedProfileTests(unittest.TestCase):
    def profile(self, **groups):
        return {"version": PROFILE_VERSION, "reporting_year": 2026, **groups}

    def test_owned_home_vehicle_and_named_expenses(self):
        data = self.profile(
            housing={"tenure": "OWN", "market_value": 50000000, "balance_date": "2026-06-30",
                     "mortgage_balance": 20000000, "mortgage_monthly": 120000, "tax_in_mortgage": "YES"},
            vehicles=[{"ownership": "FINANCED", "make_model": "Sample Sedan", "model_year": 2020,
                       "market_value": 1200000, "loan_balance": 100000, "balance_date": "2026-06-30",
                       "payment_monthly": 20000}],
            expenses={"electricity": 100000, "auto_insurance": 0},
        )
        self.assertEqual(validate_detailed_profile(data, reporting_year=2026), data)

    def test_inapplicable_and_invalid_values_fail_closed(self):
        for groups in (
            {"housing": {"tenure": "RENT", "market_value": 100}},
            {"housing": {"tenure": "OWN", "rent_monthly": 0}},
            {"housing": {"tenure": "OWN", "refinance_year": 2022}},
            {"vehicles": [{"ownership": "LEASED", "make_model": "Sample", "model_year": 2022,
                           "market_value": 100, "balance_date": "2026-06-30"}]},
            {"vehicles": [{"ownership": "FINANCED", "make_model": "Sample", "model_year": 2022,
                           "loan_balance": 100}]},
            {"expenses": {"electricity": True}},
            {"expenses": {"electricity": -1}},
            {"income": {"unexpected": 0}},
            {"assets": {"checking": 100}},
        ):
            with self.subTest(groups=groups), self.assertRaises(QuestionnaireValidationError):
                validate_detailed_profile(self.profile(**groups))
        with self.assertRaises(QuestionnaireValidationError):
            validate_detailed_profile(self.profile(), reporting_year=2025)

    def test_education_and_explicit_no_conflicts(self):
        education = [{"dependent_label": "Sample dependent", "school_level": "K12",
                      "tuition": 400000, "scholarships": 50000, "third_party_tuition": 100000}]
        data = self.profile(education=education, circumstances={"has_education_costs": "YES"})
        self.assertEqual(validate_detailed_profile(data), data)
        for profile in (
            self.profile(education=education, circumstances={"has_education_costs": "NO"}),
            self.profile(education=[{**education[0], "scholarships": 500000}]),
            self.profile(circumstances={"income_changed": "NO", "expected_income": 0}),
        ):
            with self.assertRaises(QuestionnaireValidationError):
                validate_detailed_profile(profile)

    def test_readback_uses_reported_values(self):
        from jireh.financial_aid.detailed_financial_profile import detailed_profile_readback

        result = detailed_profile_readback(self.profile(
            housing={"tenure": "RENT", "rent_monthly": 175000},
            expenses={"medical": 0},
        ))
        housing = next(group for group in result if group["title"] == "Housing")
        self.assertIn({"label": "Monthly rent (USD)", "value": "$1,750.00"}, housing["records"][0])
        expenses = next(group for group in result if group["title"] == "Household expenses")
        self.assertEqual(expenses["records"][0],
                         [{"label": "Unreimbursed medical, dental and vision expenses (annual USD)", "value": "$0.00"}])

    def test_completion_is_explicit_and_does_not_supply_a_zero(self):
        data = self.profile(income={"complete": "YES"}, assets={"complete": "NO"})
        self.assertEqual(validate_detailed_profile(data), data)
        self.assertNotIn("wages", data["income"])

    def test_business_ownership_and_document_guidance(self):
        from jireh.financial_aid.detailed_financial_profile import illustrative_document_checklist

        record = {"reference": "Sample enterprise", "business_type": "PARTNERSHIP",
                  "ownership_percent": 2550, "income_annual": 100000, "net_equity": 200000,
                  "balance_date": "2026-06-30"}
        data = self.profile(circumstances={"has_businesses": "YES"}, businesses=[record],
                            housing={"tenure": "RENT", "rent_monthly": 175000})
        self.assertEqual(validate_detailed_profile(data), data)
        self.assertIn("Business tax return, profit and loss statement, ownership and balance sheet records",
                      illustrative_document_checklist(data))
        self.assertIn("Rental agreement and rental payment evidence", illustrative_document_checklist(data))
        self.assertNotIn("Property valuation, mortgage, property tax and insurance statements",
                         illustrative_document_checklist(data))
        for invalid in (
            self.profile(businesses=[record]),
            self.profile(circumstances={"has_businesses": "NO"}, businesses=[record]),
            self.profile(circumstances={"has_businesses": "NO"}, income={"business": 100}),
            self.profile(circumstances={"has_businesses": "YES"}, businesses=[{**record, "ownership_percent": 10001}]),
            self.profile(circumstances={"has_businesses": "YES"}, businesses=[{**record, "loss_annual": 100}]),
            self.profile(circumstances={"has_businesses": "YES"}, businesses=[record, record]),
        ):
            with self.assertRaises(QuestionnaireValidationError):
                validate_detailed_profile(invalid)

    def test_rental_and_zero_are_not_missing(self):
        data = self.profile(housing={"tenure": "RENT", "rent_monthly": 0, "utilities_in_rent": "YES"})
        self.assertEqual(validate_detailed_profile(data), data)
