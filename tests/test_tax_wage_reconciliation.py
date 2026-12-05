"""Fictional tax-wage arithmetic and evidence admission regression."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from unittest import TestCase
from uuid import UUID, uuid4

from jireh.financial_aid.tax_wage_reconciliation import (
    ReviewedTaxWage, TaxWageReconciliationError, TaxWageScope, TaxWageSource,
    reconcile_tax_wages,
)


class TaxWageReconciliationTests(TestCase):
    def setUp(self):
        self.members = (uuid4(), uuid4())
        self.scope = TaxWageScope(uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), 1,
                                  "a" * 64, "b" * 64, 2025, self.members)
        self.at = datetime(2026, 12, 5, tzinfo=timezone.utc)
        self.grant = uuid4()
        self.return_source = self.source("FORM_1040_LINE_1A", self.members)
        self.wage1 = self.source("FORM_W2_BOX_1", (self.members[0],))
        self.wage2 = self.source("FORM_W2_BOX_1", (self.members[1],))
        self.sources = (self.return_source, self.wage1, self.wage2)
        self.reviews = (self.review(self.return_source, 9000000), self.review(self.wage1, 5500000),
                        self.review(self.wage2, 3500000))

    def source(self, field, members):
        document_id = uuid4()
        return TaxWageSource(self.scope, uuid4(), document_id, 1,
                             sha256(document_id.bytes).hexdigest(), field, members)

    def review(self, source, amount, amount_format="EXACT_CENTS"):
        return ReviewedTaxWage(source, amount, amount_format, 1, self.grant, self.at, "DOCUMENT_REVIEWED")

    def compare(self, **changes):
        inputs = dict(scope=self.scope, expected_sources=self.sources, reviews=self.reviews,
                      inventory_complete=True, ordinary_line1a_applicable=True,
                      reviewed_no_w2_member_ids=(), current_reviewers=((1, self.grant),),
                      earliest_review_at=self.at - timedelta(days=1), at=self.at)
        return reconcile_tax_wages(**(inputs | changes))

    def reject(self, code, **changes):
        with self.assertRaisesRegex(TaxWageReconciliationError, "^" + code + "$"):
            self.compare(**changes)

    def test_joint_return_matches_without_adding_the_return_to_w2_total(self):
        result = self.compare()
        self.assertEqual((result.status, result.w2_box1_total_cents, result.return_line1a_cents),
                         ("MATCH", 9000000, 9000000))
        self.assertFalse(result.authorizes_assessment)
        self.assertNotIn("9000000", repr(result))
        self.assertEqual(self.compare(reviews=tuple(reversed(self.reviews))), result)

    def test_discrepancy_is_not_a_recommendation_or_a_verified_amount(self):
        result = self.compare(reviews=(replace(self.reviews[0], amount_cents=9000001), *self.reviews[1:]))
        self.assertEqual(result.status, "DISCREPANCY")
        self.assertFalse(result.authorizes_assessment)

    def test_multiple_employers_and_whole_dollar_rounding_once(self):
        extra = self.source("FORM_W2_BOX_1", (self.members[0],))
        reviews = (self.review(self.return_source, 100, "WHOLE_DOLLARS"),
                   self.review(self.wage1, 49), self.review(self.wage2, 49), self.review(extra, 49))
        result = self.compare(expected_sources=(*self.sources, extra), reviews=reviews)
        self.assertEqual((result.status, result.w2_box1_total_cents, result.comparable_w2_cents),
                         ("MATCH", 147, 100))
        reviews = (self.review(self.return_source, 200, "WHOLE_DOLLARS"),
                   self.review(self.wage1, 50), self.review(self.wage2, 50), self.review(extra, 50))
        self.assertEqual(self.compare(expected_sources=(*self.sources, extra), reviews=reviews).status, "MATCH")

    def test_explicit_no_w2_and_zero_are_distinct_from_omission(self):
        sources = (self.return_source, self.wage1)
        reviews = (self.review(self.return_source, 5500000), self.reviews[1])
        self.reject("tax_wage_inventory_unresolved", expected_sources=sources, reviews=reviews)
        self.assertEqual(self.compare(expected_sources=sources, reviews=reviews,
                                      reviewed_no_w2_member_ids=(self.members[1],)).status, "MATCH")
        self.assertEqual(self.compare(expected_sources=(self.return_source,),
                                      reviews=(self.review(self.return_source, 0),),
                                      reviewed_no_w2_member_ids=self.members).status, "MATCH")
        self.reject("tax_wage_inventory_unresolved", expected_sources=(), reviews=(),
                    reviewed_no_w2_member_ids=self.members)
        self.reject("tax_wage_inventory_unresolved", reviewed_no_w2_member_ids=(self.members[0],))

    def test_single_filer_must_have_its_own_scope_and_return(self):
        scope = replace(self.scope, filing_member_ids=(self.members[0],))
        return_source = replace(self.return_source, scope=scope, member_ids=scope.filing_member_ids)
        wage = replace(self.wage1, scope=scope)
        result = self.compare(scope=scope, expected_sources=(return_source, wage),
                              reviews=(self.review(return_source, 5500000), self.review(wage, 5500000)))
        self.assertEqual(result.status, "MATCH")
        self.reject("tax_wage_source_invalid", scope=scope)

    def test_missing_nonfiler_unresolved_amendment_and_exception_do_not_match(self):
        self.reject("tax_wage_inventory_unresolved", inventory_complete=False)
        self.reject("tax_wage_inventory_unresolved", ordinary_line1a_applicable=False)
        self.reject("tax_wage_inventory_unresolved", expected_sources=(self.wage1, self.wage2),
                    reviews=self.reviews[1:])
        self.reject("tax_wage_inventory_unresolved", reviews=self.reviews[:-1])
        self.reject("tax_wage_review_invalid",
                    reviews=(replace(self.reviews[0], outcome="NEEDS_CORRECTION"), *self.reviews[1:]))

    def test_wrong_school_household_year_application_submission_policy_or_version_rejected(self):
        for name in ("school_id", "household_id", "academic_year_id", "application_id", "submission_id"):
            with self.subTest(name=name):
                self.reject("tax_wage_source_invalid", scope=replace(self.scope, **{name: uuid4()}))
        for name, value in (("source_version", 2), ("policy_sha256", "c" * 64),
                            ("submission_sha256", "d" * 64), ("filing_member_ids", (uuid4(),))):
            with self.subTest(name=name):
                self.reject("tax_wage_source_invalid", scope=replace(self.scope, **{name: value}))
        self.reject("tax_wage_scope_invalid", scope=replace(self.scope, tax_year=2026))
        self.reject("tax_wage_scope_invalid", scope=replace(self.scope, school_id=UUID(int=0)))

    def test_duplicate_forms_and_review_replay_rejected(self):
        for name in ("logical_form_id", "document_id", "document_sha256"):
            duplicate = replace(self.wage2, **{name: getattr(self.wage1, name)})
            self.reject("tax_wage_duplicate_source", expected_sources=(self.return_source, self.wage1, duplicate))
        self.reject("tax_wage_review_source_mismatch", reviews=(self.reviews[0], self.reviews[1], self.reviews[1]))

    def test_changed_document_revision_or_digest_requires_new_review(self):
        for name, value in (("document_revision", 2), ("document_sha256", "c" * 64)):
            changed = replace(self.wage1, **{name: value})
            self.reject("tax_wage_review_source_mismatch",
                        expected_sources=(self.return_source, changed, self.wage2))
        wrong_member = replace(self.wage1, member_ids=(uuid4(),))
        self.reject("tax_wage_source_invalid", expected_sources=(self.return_source, wrong_member, self.wage2))

    def test_invalid_amount_stale_future_and_revoked_review_rejected(self):
        for value in (None, True, -1, 1.0, "1", 2**63):
            self.reject("tax_wage_review_invalid",
                        reviews=(self.reviews[0], replace(self.reviews[1], amount_cents=value), self.reviews[2]))
        for value in (self.at + timedelta(seconds=1), self.at - timedelta(days=2), self.at.replace(tzinfo=None)):
            self.reject("tax_wage_review_invalid",
                        reviews=(self.reviews[0], replace(self.reviews[1], reviewed_at=value), self.reviews[2]))
        self.reject("tax_wage_review_invalid", current_reviewers=((1, uuid4()),))
        self.reject("tax_wage_reviewer_invalid", current_reviewers=())

    def test_rounding_mode_and_overflow_rejected(self):
        self.reject("tax_wage_amount_format_invalid",
                    reviews=(self.reviews[0], replace(self.reviews[1], amount_format="WHOLE_DOLLARS"), self.reviews[2]))
        self.reject("tax_wage_amount_format_invalid",
                    reviews=(self.review(self.return_source, 1, "WHOLE_DOLLARS"), *self.reviews[1:]))
        self.reject("tax_wage_amount_overflow",
                    reviews=(self.reviews[0], self.review(self.wage1, 2**63 - 1), self.reviews[2]))
