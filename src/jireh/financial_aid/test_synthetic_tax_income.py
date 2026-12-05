"""Integrated filing-unit reconciliation against frozen encrypted documents."""
from dataclasses import replace
from uuid import UUID, uuid4

from django.http import Http404
from django.test import TestCase, override_settings

from .models import SyntheticSubmittedAssessment, SyntheticStudentAidDecision, SyntheticTaxWageReview
from .synthetic_tax_income import (
    FictionalFilingUnit, FictionalIncomeReturn, FictionalSchedule1, FictionalTaxIncomePack,
    FictionalTaxPaymentReturn, payment_line_comparisons, payment_return_lines, valid_income_pack,
)
from .synthetic_tax_wage_documents import _forms, store_fictional_tax_wage_document
from .synthetic_tax_wage_receipts import read_current_tax_wage_review, record_submitted_tax_wage_review
from .tax_wage_reconciliation import TaxWageReconciliationError
from .test_synthetic_tax_wage_documents import TaxWageDocumentFixture, _SETTINGS
from .test_submitted_aid import SubmittedAidFixtureMixin


TAX_INCOME_SETTINGS = _SETTINGS | {"JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True}


class TaxIncomeFixture(TaxWageDocumentFixture):
    filing_status = "JOINT"
    reported_agi = 4879000
    include_payment_review = False

    def save_answers(self, revision):
        if revision == 0:
            self.policy = replace(self.policy, member_ids=(*self.policy.member_ids, str(uuid4())))
        member_ids = self.policy.member_ids[:2]
        self.answers["household"] = {"members": [
            {"member_id": member, "role": "ADULT",
             "relationship": "PARENT_GUARDIAN" if index == 0 else "SPOUSE_PARTNER",
             "resides_in_household": True, "financial_contributor": True, "student_link_id": None}
            for index, member in enumerate(member_ids)]}
        return SubmittedAidFixtureMixin.save_answers(self, revision)

    def confirm(self):
        member_ids = tuple(UUID(member) for member in self.policy.member_ids[:2])
        unit = FictionalFilingUnit(self.filing_status, member_ids, ((3025049, 970049), ()),
            FictionalIncomeReturn(3995100, 900000, 4895100, 16100, self.reported_agi),
            FictionalSchedule1(1000000, -100000, 900000, 16100), 1000000, -100000)
        units = (unit,)
        if self.filing_status == "SEPARATE":
            first = replace(unit, member_ids=member_ids[:1], w2_box1_cents=unit.w2_box1_cents[:1])
            second = FictionalFilingUnit("SEPARATE", member_ids[1:], ((),),
                FictionalIncomeReturn(0, -100000, -100000, 0, -100000),
                FictionalSchedule1(0, -100000, -100000, 0), 0, -100000)
            units = (first, second)
        if self.include_payment_review:
            first = replace(units[0], payment_return=FictionalTaxPaymentReturn(
                240000, 60000, 300000, 250100, 0, 0, 250100, 100000, 0,
                350100, 50100, 40100, 10000, 0),
                w2_box2_cents=((200049, 50049), ()) if self.filing_status == "JOINT" else ((200049, 50049),))
            units = (first,)
            if self.filing_status == "SEPARATE":
                units += (replace(second, payment_return=FictionalTaxPaymentReturn(
                    0, 20000, 20000, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 20000),
                    w2_box2_cents=((),)),)
        self.pack = FictionalTaxIncomePack(
            self.scope["school_id"], self.scope["household_id"], self.scope["academic_year_id"],
            self.draft.pk, 2025, units)
        self.enterContext(self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=self.pack))
        self.tax_rows = [store_fictional_tax_wage_document(**self.scope, variant=form.variant)
                         for form in _forms(self.pack)]
        return SubmittedAidFixtureMixin.confirm(self)

    def record_income(self):
        return record_submitted_tax_wage_review(**self.director_scope, source_version=1, action_id=uuid4(),
            expected_review_digest=self.read_case().review_digest, confirmed=True)


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticTaxIncomeTests(TaxIncomeFixture, TestCase):
    def test_joint_wages_round_once_and_agi_reconciles_without_counting_wages_twice(self):
        first = self.record_income()
        self.assertEqual(first.comparison.status, "MATCH")
        unit, = first.comparison.filing_units
        self.assertEqual(unit.filing_status, "JOINT")
        self.assertEqual(unit.w2_box1_total_cents, 3995098)
        self.assertEqual(unit.lines[0].evidence_cents, 3995100)
        self.assertEqual(unit.lines[2].reported_cents, -100000)
        self.assertEqual(unit.lines[-1].reported_cents, self.reported_agi)
        self.assertEqual(read_current_tax_wage_review(**self.director_scope, source_version=1,
            receipt_id=first.receipt_id), first)
        self.assertFalse(first.comparison.authorizes_assessment)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_wrong_year_and_duplicate_filing_members_fail_closed(self):
        unit, = self.pack.units
        for pack in (replace(self.pack, tax_year=2024),
                     replace(self.pack, units=(replace(unit, member_ids=(unit.member_ids[0],) * 2),))):
            with self.subTest(pack=pack), self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=pack):
                self.assertFalse(valid_income_pack(pack))
                with self.assertRaises(Http404):
                    self.read_case()

    def test_correction_invalidates_current_readback_and_retains_receipt(self):
        receipt = self.record_income()
        self.amend()
        with self.assertRaisesRegex(TaxWageReconciliationError, "source_changed"):
            read_current_tax_wage_review(**self.director_scope, source_version=1, receipt_id=receipt.receipt_id)
        self.assertTrue(SyntheticTaxWageReview.objects.filter(pk=receipt.receipt_id).exists())


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticSeparateTaxIncomeTests(TaxIncomeFixture, TestCase):
    filing_status = "SEPARATE"
    reported_agi = 4849000

    def test_separate_returns_keep_zero_wages_and_discrepancies_with_the_correct_filer(self):
        receipt = self.record_income()
        result = receipt.comparison
        first, second = result.filing_units
        self.assertEqual(result.status, "DISCREPANCY")
        self.assertEqual(first.filing_status, "SEPARATE")
        self.assertEqual([line.label for line in first.lines if not line.matches],
                         ["Form 1040 adjusted gross income, line 11a"])
        self.assertEqual(second.lines[0].reported_cents, 0)
        self.assertEqual(second.lines[-1].reported_cents, -100000)
        self.assertTrue(all(line.matches for line in second.lines))
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticTaxPaymentTests(TaxIncomeFixture, TestCase):
    include_payment_review = True

    def test_joint_payment_review_rounds_withholding_once_and_reads_authenticated_receipt(self):
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "MATCH")
        unit, = receipt.comparison.filing_units
        self.assertEqual(len(unit.lines), 15)
        self.assertEqual(unit.lines[9].evidence_cents, 250100)
        self.assertEqual(unit.lines[-3].reported_cents, 50100)
        self.assertEqual(unit.lines[-2].reported_cents, 50100)
        self.assertEqual(unit.lines[-1].reported_cents, 0)
        self.assertEqual(read_current_tax_wage_review(**self.director_scope, source_version=1,
            receipt_id=receipt.receipt_id), receipt)
        self.assertFalse(receipt.comparison.authorizes_assessment)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_payment_pack_rejects_missing_or_invalid_withholding_and_return_values(self):
        unit, = self.pack.units
        for invalid in (replace(unit, w2_box2_cents=None),
                        replace(unit, payment_return=None),
                        replace(unit, w2_box2_cents=((250098,), ())),
                        replace(unit, w2_box2_cents=((True, 50049), ())),
                        replace(unit, w2_box2_cents=((200049, -1), ())),
                        replace(unit, payment_return=replace(unit.payment_return, line24_cents=300001))):
            with self.subTest(invalid=invalid):
                self.assertFalse(valid_income_pack(replace(self.pack, units=(invalid,))))

    def test_payment_comparison_reports_each_inconsistent_return_total(self):
        unit, = self.pack.units
        returned = dict(payment_return_lines(unit.payment_return))
        returned.update({"24": 300100, "25a": 250000, "25d": 250200,
                         "33": 350300, "34": 50000, "35a": 39900, "37": 100})
        comparisons = payment_line_comparisons(250098, returned)
        self.assertEqual(len(comparisons), 7)
        self.assertTrue(all(not line.matches for line in comparisons))


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticSeparateTaxPaymentTests(TaxIncomeFixture, TestCase):
    filing_status = "SEPARATE"
    include_payment_review = True

    def test_separate_filer_without_w2_preserves_its_own_tax_due(self):
        receipt = self.record_income()
        first, second = receipt.comparison.filing_units
        self.assertEqual(receipt.comparison.status, "MATCH")
        self.assertEqual(first.lines[-3].reported_cents, 50100)
        self.assertEqual(second.lines[9].reported_cents, 0)
        self.assertEqual(second.lines[-1].reported_cents, 20000)
        self.assertTrue(all(line.matches for unit in (first, second) for line in unit.lines))
        self.assertFalse(receipt.comparison.authorizes_assessment)

    def test_separate_return_cannot_omit_only_one_payment_review(self):
        first, second = self.pack.units
        self.assertFalse(valid_income_pack(replace(self.pack, units=(first,
            replace(second, payment_return=None, w2_box2_cents=None)))))
