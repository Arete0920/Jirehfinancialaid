"""Integrated filing-unit reconciliation against frozen encrypted documents."""
from dataclasses import replace
from uuid import UUID, uuid4

from django.http import Http404
from django.test import TestCase, override_settings

from .models import SyntheticSubmittedAssessment, SyntheticStudentAidDecision, SyntheticTaxWageReview
from .synthetic_tax_income import (
    FictionalFilingUnit, FictionalIncomeReturn, FictionalSchedule1, FictionalTaxIncomePack, valid_income_pack,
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
