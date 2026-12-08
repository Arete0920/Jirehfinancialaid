"""Integrated filing-unit reconciliation against frozen encrypted documents."""
from dataclasses import replace
from uuid import UUID, uuid4

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TestCase, override_settings

from .models import SyntheticSubmittedAssessment, SyntheticStudentAidDecision, SyntheticTaxWageReview
from .synthetic_tax_income import (
    FictionalAmendmentLine, FictionalFilingUnit, FictionalIncomeReturn, FictionalReturnAmendment,
    FictionalTaxFilingException,
    FictionalSchedule1, FictionalTaxIncomePack, FictionalTaxPaymentReturn,
    payment_line_comparisons, payment_return_lines, valid_income_pack,
)
from .synthetic_tax_wage_documents import _forms, store_fictional_tax_wage_document
from .synthetic_tax_wage_receipts import (
    TaxReviewLineReference, read_current_tax_review_lines, read_current_tax_wage_review,
    record_submitted_tax_wage_review,
)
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

    def tax_units(self, units):
        return units

    def tax_exceptions(self, units):
        return ()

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
            self.draft.pk, 2025, self.tax_units(units), self.tax_exceptions(units))
        self.configure_tax_pack()
        self.tax_rows = [store_fictional_tax_wage_document(**self.scope, variant=form.variant)
                         for form in _forms(self.pack)]
        return SubmittedAidFixtureMixin.confirm(self)

    def configure_tax_pack(self):
        self.enterContext(self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=self.pack))

    def record_income(self):
        return record_submitted_tax_wage_review(**self.director_scope, source_version=1, action_id=uuid4(),
            expected_review_digest=self.read_case().review_digest, confirmed=True)

    def line_reference(self, form, line):
        source = form.source
        return TaxReviewLineReference(source.logical_form_id, source.document_id, source.document_revision,
                                      source.document_sha256, line)

    def read_lines(self, receipt, references, **changes):
        arguments = self.director_scope | {"source_version": 1, "receipt_id": receipt.receipt_id,
            "expected_policy_id": receipt.policy_id, "references": references}
        return read_current_tax_review_lines(**(arguments | changes))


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

    def test_income_only_review_cannot_supply_complete_tax_evidence(self):
        receipt = self.record_income()
        form = next(form for form in self.read_case().forms if form.source.field == "FORM_1040_LINE_1A")
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_incomplete$"):
            self.read_lines(receipt, (self.line_reference(form, "11a"),))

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

    def test_discrepant_review_cannot_supply_financial_evidence(self):
        receipt = self.record_income()
        form = next(form for form in self.read_case().forms if form.source.field == "FORM_1040_LINE_1A")
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_discrepancy$"):
            self.read_lines(receipt, (self.line_reference(form, "11a"),))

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

    def test_unamended_return_preserves_existing_download_label(self):
        from jireh.schools.workspace_tax_review import _document_groups

        case = self.read_case()
        returned = next(form for form in case.forms if form.source.field == "FORM_1040_LINE_1A")
        _, documents = _document_groups(case)[0]
        self.assertIn((returned.source.document_id, "Form 1040"), documents)

    def test_geographic_tax_evidence_rejects_non_geographic_policy(self):
        from .synthetic_tax_wage_receipts import read_current_geographic_tax_evidence

        receipt = self.record_income()
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_geographic_policy_required$"):
            read_current_geographic_tax_evidence(**self.director_scope, source_version=1,
                receipt_id=receipt.receipt_id, expected_policy_id=receipt.policy_id)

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

    def test_current_receipt_binds_exact_lines_without_conflating_tax_and_payment(self):
        receipt = self.record_income()
        case = self.read_case()
        returned = next(form for form in case.forms if form.source.field == "FORM_1040_LINE_1A")
        w2 = next(form for form in case.forms if form.source.field == "FORM_W2_BOX_1")
        references = tuple(self.line_reference(returned, line) for line in ("24", "25a", "35a", "37"))
        references += (self.line_reference(w2, "Box 2"),)
        binding = self.read_lines(receipt, references)
        self.assertEqual(binding.scope, case.scope)
        self.assertEqual(binding.receipt_id, receipt.receipt_id)
        self.assertEqual(binding.policy_id, receipt.policy_id)
        self.assertEqual(binding.review_digest, case.review_digest)
        self.assertEqual(tuple(line.reported_cents for line in binding.lines), (300000, 250100, 40100, 0, 200049))
        self.assertEqual(binding.lines[-1].amount_format, "EXACT_CENTS")
        self.assertEqual(binding.lines[0].source, returned.source)
        self.assertFalse(binding.authorizes_assessment)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_line_reference_rejects_substitution_duplicates_and_wrong_policy(self):
        receipt = self.record_income()
        form = next(form for form in self.read_case().forms if form.source.field == "FORM_1040_LINE_1A")
        reference = self.line_reference(form, "24")
        for references in ((), [reference], (reference, reference),
                (replace(reference, document_id=uuid4()),),
                (replace(reference, logical_form_id=uuid4()),),
                (replace(reference, document_revision=True),),
                (replace(reference, document_revision=reference.document_revision + 1),),
                (replace(reference, document_sha256="0" * 64),),
                (replace(reference, line="Box 2"),)):
            with self.subTest(references=references), self.assertRaisesRegex(TaxWageReconciliationError,
                    "^tax_review_line_reference_invalid$"):
                self.read_lines(receipt, references)
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_policy_mismatch$"):
            self.read_lines(receipt, (reference,), expected_policy_id=uuid4())

    def test_line_binding_requires_current_receipt_and_original_reviewer(self):
        receipt = self.record_income()
        form = next(form for form in self.read_case().forms if form.source.field == "FORM_1040_LINE_1A")
        reference = (self.line_reference(form, "24"),)
        with self.assertRaises(Http404):
            self.read_lines(receipt, reference, receipt_id=uuid4())
        for user in (self.fixture["parent"], self.fixture["director_b"]):
            with self.subTest(user=user.pk), self.assertRaises((PermissionDenied, Http404)):
                self.read_lines(receipt, reference, user=user)
        self.amend()
        with self.assertRaisesRegex(TaxWageReconciliationError, "source_changed"):
            self.read_lines(receipt, reference)
        self.assertTrue(SyntheticTaxWageReview.objects.filter(pk=receipt.receipt_id).exists())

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

    def test_separate_filing_line_binding_preserves_each_return_scope(self):
        receipt = self.record_income()
        first, second = tuple(form for form in self.read_case().forms if form.source.field == "FORM_1040_LINE_1A")
        binding = self.read_lines(receipt, (self.line_reference(first, "24"), self.line_reference(second, "24")))
        self.assertEqual(tuple(line.reported_cents for line in binding.lines), (300000, 20000))
        self.assertEqual(binding.lines[0].source.member_ids, self.pack.units[0].member_ids)
        self.assertEqual(binding.lines[1].source.member_ids, self.pack.units[1].member_ids)
        self.assertFalse(binding.authorizes_assessment)

    def test_separate_return_cannot_omit_only_one_payment_review(self):
        first, second = self.pack.units
        self.assertFalse(valid_income_pack(replace(self.pack, units=(first,
            replace(second, payment_return=None, w2_box2_cents=None)))))


class AmendedTaxFixture(TaxIncomeFixture):
    include_payment_review = True
    agi_change = 100000

    def tax_units(self, units):
        unit, = units
        prior = replace(unit.return_values, line1a_cents=3895100,
                        line9_cents=4795100, line11a_cents=4779000)
        payments = replace(unit.payment_return, line22_cents=230000, line24_cents=290000,
                           line25a_cents=240100, line25d_cents=240100, line33_cents=340100)
        amendment = FictionalReturnAmendment(prior, payments, (
            FictionalAmendmentLine("1", 4779000, self.agi_change, 4879000),
            FictionalAmendmentLine("11", 290000, 10000, 300000),
            FictionalAmendmentLine("12", 240100, 10000, 250100),
            FictionalAmendmentLine("13", 100000, 0, 100000),
        ))
        return (replace(unit, amendment=amendment),)


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticAmendedTaxTests(AmendedTaxFixture, TestCase):
    def test_amended_download_labels_distinguish_original_adjustment_and_current_return(self):
        from jireh.schools.workspace_tax_review import _document_groups

        case = self.read_case()
        forms = {form.source.field: form for form in case.forms}
        _, documents = _document_groups(case)[0]
        for field, label in (
            ("FORM_1040_SUPERSEDED", "Original Form 1040 (superseded)"),
            ("FORM_1040X", "Form 1040-X (amendment comparison)"),
            ("FORM_1040_LINE_1A", "Current Form 1040 (corrected)"),
        ):
            self.assertIn((forms[field].source.document_id, label), documents)

    def test_amendment_matches_and_only_current_return_lines_can_be_used(self):
        case = self.read_case()
        forms = {form.source.field: form for form in case.forms}
        original = forms["FORM_1040_SUPERSEDED"]
        corrected = forms["FORM_1040_LINE_1A"]
        amendment = forms["FORM_1040X"]
        self.assertNotEqual(original.source.logical_form_id, corrected.source.logical_form_id)
        self.assertNotEqual(original.source.document_sha256, corrected.source.document_sha256)
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "MATCH")
        unit, = receipt.comparison.filing_units
        self.assertEqual(len(unit.lines), 27)
        self.assertTrue(all(line.matches for line in unit.lines))
        self.assertEqual(self.read_lines(receipt, (self.line_reference(corrected, "11a"),)).lines[0].reported_cents,
                         4879000)
        for form, line in ((original, "11a"), (amendment, "1 C")):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_line_historical_or_adjustment$"):
                self.read_lines(receipt, (self.line_reference(form, line),))
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_pending_amendment_holds_new_reliance_without_erasing_receipt(self):
        receipt = self.record_income()
        unit, = self.pack.units
        pending = replace(self.pack, units=(replace(unit, amendment=None, amendment_pending=True),))
        self.assertTrue(valid_income_pack(pending))
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=pending):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_amendment_review_required$"):
                self.read_case()
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_amendment_review_required$"):
                read_current_tax_wage_review(**self.director_scope, source_version=1,
                                             receipt_id=receipt.receipt_id)
        self.assertTrue(SyntheticTaxWageReview.objects.filter(pk=receipt.receipt_id).exists())

    def test_amended_pack_requires_complete_explicit_columns_and_payments(self):
        unit, = self.pack.units
        amendment = unit.amendment
        for invalid in (replace(unit, amendment_pending=True),
                        replace(unit, amendment=replace(amendment, lines=amendment.lines[:-1])),
                        replace(unit, amendment=replace(amendment, lines=tuple(reversed(amendment.lines)))),
                        replace(unit, payment_return=None, w2_box2_cents=None)):
            self.assertFalse(valid_income_pack(replace(self.pack, units=(invalid,))))

    def test_removed_amendment_document_cannot_reuse_current_receipt(self):
        receipt = self.record_income()
        unit, = self.pack.units
        # A different server-owned inventory cannot reinterpret the frozen
        # original and corrected return as a single unamended return.
        changed = replace(self.pack, units=(replace(unit, amendment=None),))
        with self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=changed):
            with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_wage_inventory_unresolved$"):
                read_current_tax_wage_review(**self.director_scope, source_version=1,
                                             receipt_id=receipt.receipt_id)
        self.assertTrue(SyntheticTaxWageReview.objects.filter(pk=receipt.receipt_id).exists())


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticAmendedTaxDiscrepancyTests(AmendedTaxFixture, TestCase):
    agi_change = 99900

    def test_inconsistent_columns_block_current_evidence(self):
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "DISCREPANCY")
        unit, = receipt.comparison.filing_units
        self.assertEqual([line.label for line in unit.lines if not line.matches],
                         ["Form 1040-X line 1 net change"])
        returned = next(form for form in self.read_case().forms
                        if form.source.field == "FORM_1040_LINE_1A")
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_discrepancy$"):
            self.read_lines(receipt, (self.line_reference(returned, "11a"),))
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())


class FilingExceptionFixture(TaxIncomeFixture):
    filing_status = "SEPARATE"
    include_payment_review = True

    def tax_units(self, units):
        return units[:1]

    def tax_exceptions(self, units):
        return (FictionalTaxFilingException(units[1].member_ids[0],
                                          "NONFILING_NO_PROCESSED_RETURN"),)


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticNonfilingEvidenceTests(FilingExceptionFixture, TestCase):
    def test_mixed_filing_and_nonfiling_holds_without_zero_income_or_line_authority(self):
        case = self.read_case()
        exception, = case.exceptions
        form, = tuple(form for form in case.forms if form.source.field == exception.kind)
        self.assertEqual(form.source.member_ids, (exception.member_id,))
        self.assertIsNone(form.amount_cents)
        self.assertEqual(form.lines, ())
        self.assertEqual(form.amount_format, "NON_MONETARY")
        from jireh.schools.workspace_tax_review import _document_groups

        groups = _document_groups(case)
        self.assertEqual(groups[-1], ("Filing evidence exception", [
            (form.source.document_id, "No processed return - fictional non-filing evidence")]))
        self.assertTrue(any(label == "Form 1040" for _, docs in groups[:-1] for _, label in docs))
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "HELD")
        self.assertEqual(receipt.comparison.filing_units, ())
        self.assertFalse(receipt.comparison.authorizes_assessment)
        returned = next(form for form in case.forms if form.source.field == "FORM_1040_LINE_1A")
        with self.assertRaisesRegex(TaxWageReconciliationError, "^tax_review_filing_exception_held$"):
            self.read_lines(receipt, (self.line_reference(returned, "11a"),))
        self.assertEqual(read_current_tax_wage_review(**self.director_scope, source_version=1,
            receipt_id=receipt.receipt_id), receipt)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_contradictory_duplicate_and_unrecognized_exception_fail_closed(self):
        exception, = self.pack.exceptions
        filer = self.pack.filing_member_ids[0]
        for exceptions in ((replace(exception, member_id=filer),),
                           (exception, exception),
                           (replace(exception, kind="ASSUME_ZERO_INCOME"),),
                           (replace(exception, member_id=UUID(int=0)),)):
            invalid = replace(self.pack, exceptions=exceptions)
            self.assertFalse(valid_income_pack(invalid))
            with self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=invalid), self.assertRaises(Http404):
                self.read_case()

    def test_changed_exception_membership_or_kind_invalidates_receipt(self):
        receipt = self.record_income()
        exception, = self.pack.exceptions
        for changed in (replace(self.pack, exceptions=()),
                        replace(self.pack, exceptions=(replace(exception, kind="TRANSCRIPT_UNAVAILABLE"),))):
            with self.settings(JIREH_SYNTHETIC_TAX_WAGE_PACK=changed):
                with self.assertRaises(TaxWageReconciliationError):
                    read_current_tax_wage_review(**self.director_scope, source_version=1,
                                                 receipt_id=receipt.receipt_id)
        self.assertTrue(SyntheticTaxWageReview.objects.filter(pk=receipt.receipt_id).exists())


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticUnavailableTranscriptTests(TaxIncomeFixture, TestCase):
    include_payment_review = True

    def tax_exceptions(self, units):
        return (FictionalTaxFilingException(units[0].member_ids[0], "TRANSCRIPT_UNAVAILABLE"),)

    def test_return_with_unavailable_transcript_is_not_nonfiling_or_a_match(self):
        case = self.read_case()
        self.assertEqual(case.exceptions[0].kind, "TRANSCRIPT_UNAVAILABLE")
        self.assertTrue(case.scope.filing_member_ids)
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "HELD")
        self.assertFalse(receipt.comparison.authorizes_assessment)
        self.assertFalse(receipt.comparison.filing_units)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())


@override_settings(**TAX_INCOME_SETTINGS)
class SyntheticAllNonfilingTests(FilingExceptionFixture, TestCase):
    def tax_units(self, units):
        return ()

    def tax_exceptions(self, units):
        return tuple(FictionalTaxFilingException(unit.member_ids[0],
                                                "NONFILING_NO_PROCESSED_RETURN") for unit in units)

    def test_all_nonfilers_have_explicit_evidence_and_no_fabricated_return(self):
        case = self.read_case()
        self.assertFalse(case.scope.filing_member_ids)
        self.assertEqual(len(case.exceptions), 2)
        self.assertEqual(len(case.forms), 2)
        self.assertTrue(all(form.amount_cents is None and not form.lines for form in case.forms))
        receipt = self.record_income()
        self.assertEqual(receipt.comparison.status, "HELD")
        self.assertEqual(receipt.comparison.filing_units, ())
        self.assertEqual(read_current_tax_wage_review(**self.director_scope, source_version=1,
            receipt_id=receipt.receipt_id), receipt)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
