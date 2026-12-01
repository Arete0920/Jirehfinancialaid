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

    def test_rental_and_zero_are_not_missing(self):
        data = self.profile(housing={"tenure": "RENT", "rent_monthly": 0, "utilities_in_rent": "YES"})
        self.assertEqual(validate_detailed_profile(data), data)
