from dataclasses import replace
from datetime import date
from hashlib import sha256
import json
import traceback
from unittest import TestCase

from jireh.financial_aid.assessment_contract import CandidateAssessmentError
from jireh.financial_aid.geographic_need import (
    ApprovedDeduction, ExpenseCategory, GeographicAllowance, GeographicAllowanceBreakdown, GeographicNeedPolicy,
    allowance_breakdown_digest, calculate_geographic_need, geographic_policy_digest,
    geographic_policy_from_payload, geographic_policy_payload,
)
from jireh.financial_aid.regional_need import (
    FictionalGraduatedNeedPolicy, FictionalLivingAllowance, FictionalLivingAllowanceTable,
    FictionalRegionalNeedInput, IncomeContributionBracket,
)


class GeographicNeedTests(TestCase):
    def setUp(self):
        self.inputs = FictionalRegionalNeedInput("METRO38300M38300", 2, 2, True, 8_600_000, 370_000, 0, 2_500_000)
        self.table = FictionalLivingAllowanceTable("synthetic-allowance-v1", 2027, (
            FictionalLivingAllowance("METRO38300M38300", 2, 2, 3_600_000),
        ))
        table_bytes = b'["synthetic-allowance-v1",2027,[["METRO38300M38300",2,2,3600000]]]'
        regional = FictionalGraduatedNeedPolicy(
            "synthetic-allowance-v1", 2027, sha256(table_bytes).hexdigest(), 1000, "HALF_UP",
            "synthetic-slices-v1", (IncomeContributionBracket(0, 1_000_000, 1000),
                                     IncomeContributionBracket(1_000_000, None, 2000)),
        )
        self.allowances = (
            GeographicAllowance("hud-test-row", "a" * 64, 1_824_000,
                                (ExpenseCategory.SHELTER, ExpenseCategory.BASIC_UTILITIES)),
            GeographicAllowance("food-test-row", "b" * 64, 1_354_800, (ExpenseCategory.FOOD_AT_HOME,)),
            GeographicAllowance("transport-test-row", "c" * 64, 421_200, (ExpenseCategory.TRANSPORTATION,)),
        )
        self.breakdown = GeographicAllowanceBreakdown("METRO38300M38300", 2, 2, self.allowances)
        self.scope = {"school_id": "9e3897ec-cffa-41b8-b351-1fcb558ad3c7",
                      "academic_year_id": "54bb3d0e-3e5d-430b-b47c-ab30b2c607cd"}
        self.policy = GeographicNeedPolicy(
            **self.scope, version="synthetic-geographic-test-v1", effective_from=date(2026, 10, 1),
            effective_until=date(2027, 10, 1), regional=regional, asset_protection_cents=100_000,
            allowance_breakdown_sha256=allowance_breakdown_digest((self.breakdown,)),
            tax_categories=(ExpenseCategory.EMPLOYEE_PAYROLL_TAX,),
            additional_categories=(ExpenseCategory.MEDICAL_OUT_OF_POCKET, ExpenseCategory.BASIC_UTILITIES),
        )
        self.tax = ApprovedDeduction("wage-tax-item", ExpenseCategory.EMPLOYEE_PAYROLL_TAX, 965_000)
        self.extra = ApprovedDeduction("medical-item", ExpenseCategory.MEDICAL_OUT_OF_POCKET, 135_000)

    def calculate(self, **changes):
        return calculate_geographic_need(**(self.scope | {
            "inputs": self.inputs, "table": self.table, "policy": self.policy,
            "expected_policy_sha256": geographic_policy_digest(self.policy), "on": date(2026, 12, 2),
            "breakdowns": (self.breakdown,), "taxes": (self.tax,), "additional": (self.extra,),
        } | changes))

    def test_policy_payload_replays_only_with_pinned_digest_and_scope(self):
        expected = "985f8a5741f84428710aa2bccd8127144004bfb411980dada1add4006d3bb14a"
        stored = json.loads("""
            {
              "academic_year_id": "54bb3d0e-3e5d-430b-b47c-ab30b2c607cd",
              "additional_categories": ["basic_utilities", "medical_out_of_pocket"],
              "allowance_breakdown_sha256": "cd8a84b1ccd2ceda0eb65e2c3d9eb80933f008063a1cb81be005376360bb3cf3",
              "asset_protection_cents": 100000,
              "effective_from": "2026-10-01",
              "effective_until": "2027-10-01",
              "regional": {
                "asset_contribution_bps": 1000,
                "brackets": [
                  {"lower_cents": 0, "rate_bps": 1000, "upper_cents": 1000000},
                  {"lower_cents": 1000000, "rate_bps": 2000, "upper_cents": null}
                ],
                "dataset_sha256": "b15f17220163bb06aa40d262d58fd72f1aae5eaf2fdf4bd4e37f4325208034f9",
                "dataset_version": "synthetic-allowance-v1",
                "dataset_year": 2027,
                "rounding": "HALF_UP",
                "schedule_version": "synthetic-slices-v1"
              },
              "schema": "fictional-geographic-policy-v1",
              "school_id": "9e3897ec-cffa-41b8-b351-1fcb558ad3c7",
              "tax_categories": ["employee_payroll_tax"],
              "version": "synthetic-geographic-test-v1"
            }
        """)
        restored = geographic_policy_from_payload(stored, expected_sha256=expected, **self.scope)
        self.assertEqual(geographic_policy_payload(restored), stored)
        result = self.calculate(policy=restored, expected_policy_sha256=expected)
        self.assertEqual(result.unmet_tuition_cents, 1_793_000)
        for altered in (stored | {"asset_protection_cents": 0}, stored | {"effective_until": "2027-10-02"},
                        stored | {"schema": "unrecognized"}):
            with self.subTest(altered=altered), self.assertRaises(CandidateAssessmentError):
                geographic_policy_from_payload(altered, expected_sha256=expected, **self.scope)
        with self.assertRaisesRegex(CandidateAssessmentError, "geographic_need_policy_scope_mismatch"):
            geographic_policy_from_payload(stored, expected_sha256=expected,
                                           **(self.scope | {"school_id": self.scope["academic_year_id"]}))

    def test_caller_scope_cannot_override_canonical_identity_validation(self):
        class EqualToAnything:
            def __eq__(self, other):
                return True

        with self.assertRaisesRegex(CandidateAssessmentError, "geographic_need_policy_scope_mismatch"):
            self.calculate(school_id=EqualToAnything())

    def test_invalid_category_is_redacted_and_oversized_pins_raise_stable_errors(self):
        payload = geographic_policy_payload(self.policy)
        with self.assertRaisesRegex(CandidateAssessmentError, "^geographic_need_policy_invalid$") as raised:
            geographic_policy_from_payload(payload | {"tax_categories": ["private-probe-marker"]},
                                           expected_sha256=geographic_policy_digest(self.policy), **self.scope)
        self.assertNotIn("private-probe-marker", "".join(traceback.format_exception(raised.exception)))
        with self.assertRaisesRegex(CandidateAssessmentError, "^geographic_need_policy_invalid$"):
            geographic_policy_digest(replace(self.policy, asset_protection_cents=10**5000))
        too_large = 1 << 63
        with self.assertRaisesRegex(CandidateAssessmentError, "^geographic_need_policy_invalid$"):
            geographic_policy_digest(replace(self.policy, regional=replace(self.policy.regional, brackets=(
                IncomeContributionBracket(0, too_large, 1000), IncomeContributionBracket(too_large, None, 2000),
            ))))
        with self.assertRaisesRegex(CandidateAssessmentError, "^regional_need_tuition_invalid$"):
            self.calculate(inputs=replace(self.inputs, tuition_cents=too_large))
        enormous = replace(self.allowances[0], annual_cents=10**5000)
        with self.assertRaisesRegex(CandidateAssessmentError, "^geographic_need_allowance_invalid$"):
            allowance_breakdown_digest((replace(self.breakdown, allowances=(enormous,)),))

    def test_exact_breakdown_and_reconciled_contribution(self):
        result = self.calculate()
        self.assertEqual(result.calculation_version, "fictional-geographic-need-v1")
        self.assertEqual(result.gross_eligible_income_cents, 8_600_000)
        self.assertEqual(result.taxes_cents, 965_000)
        self.assertEqual(result.living_allowance_cents, 3_600_000)
        self.assertEqual(result.additional_cents, 135_000)
        self.assertEqual(result.available_income_cents, 3_900_000)
        self.assertEqual(result.net_assets_before_protection_cents, 370_000)
        self.assertEqual(result.asset_protection_applied_cents, 100_000)
        self.assertEqual(result.eligible_assets_cents, 270_000)
        self.assertEqual(result.income_contribution_cents, 680_000)
        self.assertEqual(result.asset_contribution_cents, 27_000)
        self.assertEqual(result.expected_contribution_cents, 707_000)
        self.assertEqual(result.net_tuition_cents, 2_500_000)
        self.assertEqual(result.unmet_tuition_cents, 1_793_000)

    def test_source_totals_scope_period_and_policy_changes_fail_closed(self):
        substituted = replace(self.allowances[0], dataset_sha256="f" * 64)
        for changes in (
            {"breakdowns": (replace(self.breakdown, allowances=(substituted, *self.allowances[1:])),)},
            {"policy": replace(self.policy, asset_protection_cents=0)},
            {"school_id": self.scope["academic_year_id"]},
            {"on": date(2027, 10, 1)},
            {"inputs": replace(self.inputs, address_verified=False)},
            {"inputs": replace(self.inputs, children=3)},
        ):
            with self.subTest(changes=changes.keys()), self.assertRaises(CandidateAssessmentError):
                self.calculate(**changes)

    def test_component_total_must_reconcile_to_the_pinned_aggregate_table(self):
        table = replace(self.table, allowances=(replace(self.table.allowances[0], annual_cents=3_600_001),))
        aggregate = b'["synthetic-allowance-v1",2027,[["METRO38300M38300",2,2,3600001]]]'
        policy = replace(self.policy, regional=replace(self.policy.regional, dataset_sha256=sha256(aggregate).hexdigest()))
        with self.assertRaisesRegex(CandidateAssessmentError, "geographic_need_allowance_total_mismatch"):
            self.calculate(table=table, policy=policy, expected_policy_sha256=geographic_policy_digest(policy))

    def test_overlap_and_duplicate_source_items_are_rejected(self):
        for additional, message in (
            ((replace(self.extra, category=ExpenseCategory.BASIC_UTILITIES),), "geographic_need_expense_overlap"),
            ((replace(self.extra, source_item_id=self.tax.source_item_id),), "geographic_need_duplicate_deduction"),
            ((replace(self.extra, category=ExpenseCategory.FOOD_AT_HOME),), "geographic_need_deduction_unapproved"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(CandidateAssessmentError, message):
                self.calculate(additional=additional)
        duplicate = replace(self.allowances[1], categories=(ExpenseCategory.SHELTER,))
        with self.assertRaisesRegex(CandidateAssessmentError, "geographic_need_expense_overlap"):
            allowance_breakdown_digest((replace(self.breakdown, allowances=(self.allowances[0], duplicate)),))

    def test_one_policy_serves_multiple_regions_and_household_sizes(self):
        alternate = GeographicAllowanceBreakdown(
            "second-area", 1, 0,
            (GeographicAllowance("alternate-housing", "d" * 64, 1_700_000, (ExpenseCategory.SHELTER,)),),
        )
        rows = (self.breakdown, alternate)
        self.assertEqual(allowance_breakdown_digest(rows), allowance_breakdown_digest(tuple(reversed(rows))))
        with self.assertRaisesRegex(CandidateAssessmentError, "geographic_need_duplicate_household_allowance"):
            allowance_breakdown_digest((self.breakdown, self.breakdown))
        table = replace(self.table, allowances=(*self.table.allowances,
                                               FictionalLivingAllowance("second-area", 1, 0, 1_700_000)))
        aggregate = b'["synthetic-allowance-v1",2027,[["METRO38300M38300",2,2,3600000],["second-area",1,0,1700000]]]'
        policy = replace(self.policy, regional=replace(self.policy.regional, dataset_sha256=sha256(aggregate).hexdigest()),
                         allowance_breakdown_sha256=allowance_breakdown_digest(rows))
        inputs = replace(self.inputs, region_code="second-area", adults=1, children=0)
        result = self.calculate(inputs=inputs, table=table, breakdowns=rows, policy=policy,
                                expected_policy_sha256=geographic_policy_digest(policy))
        self.assertEqual(result.living_allowance_cents, 1_700_000)
        self.assertEqual(result.available_income_cents, 5_800_000)
        self.assertEqual(result.unmet_tuition_cents, 1_413_000)

    def test_zero_floor_and_single_rounding_preserve_reconciliation(self):
        inputs = replace(self.inputs, eligible_income_cents=2, assets_cents=100_004, tuition_cents=0)
        result = self.calculate(inputs=inputs, additional=(), taxes=())
        self.assertEqual(result.available_income_cents, 0)
        self.assertEqual(result.unmet_tuition_cents, 0)
        self.assertEqual(result.expected_contribution_cents, 0)
        inputs = replace(inputs, eligible_income_cents=3_600_004)
        result = self.calculate(inputs=inputs, additional=(), taxes=())
        self.assertEqual((result.income_contribution_cents, result.asset_contribution_cents), (0, 1))
        self.assertEqual(result.expected_contribution_cents, 1)
