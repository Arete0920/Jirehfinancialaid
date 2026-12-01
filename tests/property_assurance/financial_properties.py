"""Property-based tests for fictional financial arithmetic; never use customer data."""
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
import json
import math
import unittest

from hypothesis import given, settings, strategies as st

from jireh.financial_aid.assessment_contract import (
    BucketCalculationRule, CandidateAssessmentError, CandidateAssessmentPolicy,
    calculate_candidate_assessment,
)
from jireh.financial_aid.buckets import AidBucket
from jireh.financial_aid.regional_need import (
    FictionalLivingAllowance, FictionalLivingAllowanceTable,
    FictionalRegionalNeedInput, FictionalRegionalNeedPolicy,
    calculate_fictional_regional_need,
)

SCHOOL = "00000000-0000-4000-8000-000000000001"
YEAR = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
CENT = st.integers(min_value=0, max_value=2**63 - 1)
MODE = st.sampled_from(("FLOOR", "HALF_UP", "CEILING"))
RATE = st.integers(min_value=0, max_value=10000)
CHECK = settings(max_examples=400, derandomize=True, database=None, deadline=None)


def rounded(amount, mode):
    """Independent rational-number reference; no production arithmetic helpers."""
    if mode == "FLOOR":
        return math.floor(amount)
    if mode == "CEILING":
        return math.ceil(amount)
    return math.floor(amount + Fraction(1, 2))


@st.composite
def assessment_inputs(draw):
    rules, amounts = [], {}
    for bucket in AidBucket:
        basis = draw(CENT)
        denominator = draw(st.integers(min_value=1, max_value=1000000))
        numerator = draw(st.integers(min_value=0, max_value=denominator))
        cap = draw(CENT)
        rules.append(BucketCalculationRule(bucket, numerator, denominator, draw(MODE), basis, cap))
        amounts[bucket] = basis
    policy = CandidateAssessmentPolicy(SCHOOL, YEAR, "fictional-property-v1", tuple(rules),
                                       sum(rule.maximum_recommendation_cents for rule in rules))
    return policy, amounts


def assess(policy, amounts, school=SCHOOL, year=YEAR):
    return calculate_candidate_assessment(policy=policy, school_id=school, academic_year_id=year,
                                          basis_cents_by_bucket=amounts)


def need(inputs, table, policy, *, zero=True):
    return calculate_fictional_regional_need(inputs=inputs, table=table, policy=policy,
                                             allow_zero_tuition=zero)


@st.composite
def regional_inputs(draw):
    income, assets, liabilities, tuition, allowance = (draw(CENT) for _ in range(5))
    adults = draw(st.integers(min_value=1, max_value=6))
    children = draw(st.integers(min_value=0, max_value=12))
    version, year, region = "fictional-property-v1", 2027, "fixture-region"
    table = FictionalLivingAllowanceTable(
        version, year, (FictionalLivingAllowance(region, adults, children, allowance),))
    payload = json.dumps([version, year, [[region, adults, children, allowance]]], separators=(",", ":"))
    policy = FictionalRegionalNeedPolicy(version, year, sha256(payload.encode("ascii")).hexdigest(),
                                         draw(RATE), draw(RATE), draw(MODE))
    inputs = FictionalRegionalNeedInput(region, adults, children, True, income, assets, liabilities, tuition)
    return inputs, table, policy


class FinancialProperties(unittest.TestCase):
    @CHECK
    @given(assessment_inputs())
    def test_five_bucket_exact_rounding_caps_and_order_independence(self, case):
        policy, amounts = case
        actual = assess(policy, amounts)
        by_bucket = {rule.bucket: rule for rule in policy.bucket_rules}
        self.assertEqual(tuple(line.bucket for line in actual.lines), tuple(AidBucket))
        total = 0
        for line in actual.lines:
            rule = by_bucket[line.bucket]
            basis = amounts[line.bucket]
            uncapped = rounded(Fraction(basis * rule.numerator, rule.denominator), rule.rounding)
            expected = min(uncapped, rule.maximum_recommendation_cents)
            self.assertEqual(line.basis_cents, basis)
            self.assertEqual(line.uncapped_cents, uncapped)
            self.assertEqual(line.recommendation_cents, expected)
            self.assertEqual(line.cap_applied, expected < uncapped)
            self.assertLessEqual(expected, basis)
            total += expected
        self.assertEqual(actual.total_recommendation_cents, total)
        self.assertLessEqual(total, policy.total_review_ceiling_cents)
        self.assertTrue(actual.requires_school_authorization)
        reordered = replace(policy, bucket_rules=tuple(reversed(policy.bucket_rules)))
        self.assertEqual(actual, assess(reordered, dict(reversed(tuple(amounts.items())))))

    @CHECK
    @given(assessment_inputs(), st.sampled_from(tuple(AidBucket)), CENT)
    def test_basis_reduction_cannot_increase_recommendation(self, case, bucket, amount):
        policy, amounts = case
        baseline = assess(policy, amounts)
        changed = dict(amounts)
        changed[bucket] = min(changed[bucket], amount)
        revised = assess(policy, changed)
        self.assertLessEqual(revised.total_recommendation_cents, baseline.total_recommendation_cents)
        for old, new in zip(baseline.lines, revised.lines, strict=True):
            if old.bucket != bucket:
                self.assertEqual(old, new)
            else:
                self.assertLessEqual(new.recommendation_cents, old.recommendation_cents)

    @CHECK
    @given(assessment_inputs(), st.sampled_from(tuple(AidBucket)))
    def test_assessment_denies_excess_basis_and_incorrect_scope(self, case, bucket):
        policy, amounts = case
        changed = dict(amounts)
        changed[bucket] += 1
        with self.assertRaisesRegex(CandidateAssessmentError, "^candidate_basis_exceeds_ceiling$"):
            assess(policy, changed)
        with self.assertRaisesRegex(CandidateAssessmentError, "^candidate_policy_scope_mismatch$"):
            assess(policy, amounts, school=OTHER)
        with self.assertRaisesRegex(CandidateAssessmentError, "^candidate_policy_scope_mismatch$"):
            assess(policy, amounts, year=OTHER)
        total = assess(policy, amounts).total_recommendation_cents
        if total:
            with self.assertRaisesRegex(CandidateAssessmentError, "^candidate_total_exceeds_review_ceiling$"):
                assess(replace(policy, total_review_ceiling_cents=total - 1), amounts)

    @CHECK
    @given(regional_inputs())
    def test_regional_need_matches_independent_rational_reference(self, case):
        inputs, table, policy = case
        actual = need(inputs, table, policy)
        income = max(inputs.eligible_income_cents - table.allowances[0].annual_cents, 0)
        assets = max(inputs.assets_cents - inputs.deductible_liabilities_cents, 0)
        contribution = rounded(Fraction(income * policy.income_contribution_bps
                                        + assets * policy.asset_contribution_bps, 10000), policy.rounding)
        self.assertEqual(actual.available_income_cents, income)
        self.assertEqual(actual.net_assets_cents, assets)
        self.assertEqual(actual.expected_contribution_cents, contribution)
        self.assertEqual(actual.unmet_tuition_cents, max(inputs.tuition_cents - contribution, 0))
        self.assertTrue(0 <= actual.unmet_tuition_cents <= inputs.tuition_cents)

    @CHECK
    @given(regional_inputs(), CENT)
    def test_regional_need_monotonicity_and_zero_tuition(self, case, delta):
        inputs, table, policy = case
        original = need(inputs, table, policy)
        richer = replace(inputs, eligible_income_cents=inputs.eligible_income_cents + delta)
        more_assets = replace(inputs, assets_cents=inputs.assets_cents + delta)
        more_debt = replace(inputs, deductible_liabilities_cents=inputs.deductible_liabilities_cents + delta)
        self.assertLessEqual(need(richer, table, policy).unmet_tuition_cents, original.unmet_tuition_cents)
        self.assertLessEqual(need(more_assets, table, policy).unmet_tuition_cents, original.unmet_tuition_cents)
        self.assertGreaterEqual(need(more_debt, table, policy).unmet_tuition_cents, original.unmet_tuition_cents)
        zero = replace(inputs, tuition_cents=0)
        self.assertEqual(need(zero, table, policy).unmet_tuition_cents, 0)
        with self.assertRaisesRegex(CandidateAssessmentError, "^regional_need_tuition_invalid$"):
            need(zero, table, policy, zero=False)

    @CHECK
    @given(regional_inputs())
    def test_regional_need_denies_unverified_location_and_changed_dataset(self, case):
        inputs, table, policy = case
        with self.assertRaisesRegex(CandidateAssessmentError, "^regional_need_location_unverified$"):
            need(replace(inputs, address_verified=False), table, policy)
        changed = replace(table.allowances[0], annual_cents=table.allowances[0].annual_cents + 1)
        with self.assertRaisesRegex(CandidateAssessmentError, "^regional_need_dataset_digest_mismatch$"):
            need(inputs, replace(table, allowances=(changed,)), policy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
