from dataclasses import replace
from datetime import date
from hashlib import sha256
from unittest import TestCase

from jireh.financial_aid.assessment_contract import CandidateAssessmentError
from jireh.financial_aid.hud_safmr import (
    FY2027_DEMO_ROWS, FY2027_DEMO_SHA256, SafmrRow, normalized_rows, resolve_fy2027,
)


class HudSafmrTests(TestCase):
    def test_monroeville_uses_published_gross_rents_in_integer_cents(self):
        row = resolve_fy2027("15146", FY2027_DEMO_ROWS, FY2027_DEMO_SHA256, date(2026, 12, 2))
        self.assertEqual(row.hud_area, "METRO38300M38300")
        self.assertEqual(row.monthly_cents, (118000, 125000, 152000, 194000, 211000))

    def test_preserves_zip_strings_and_requires_independent_area_to_disambiguate(self):
        first, second = (SafmrRow("01001", area, "Synthetic area", (100, 200, 300, 400, 500))
                         for area in ("synthetic-A", "synthetic-B"))
        rows = (second, first)
        digest = sha256(normalized_rows(rows)).hexdigest()
        self.assertEqual(normalized_rows(rows), normalized_rows(tuple(reversed(rows))))
        args = rows, digest, date(2026, 10, 1)
        for zipcode, area, error in (
            ("01001", None, "safmr_zip_ambiguous"), ("01001", "other", "safmr_area_mismatch"),
            ("00001", None, "safmr_zip_unsupported"), ("1001", None, "safmr_zip_invalid"),
            ("01001-1234", None, "safmr_zip_invalid"), (None, None, "safmr_zip_invalid"),
        ):
            with self.subTest(zipcode=zipcode, area=area), self.assertRaisesRegex(CandidateAssessmentError, error):
                resolve_fy2027(zipcode, *args, verified_hud_area=area)
        self.assertEqual(resolve_fy2027("01001", *args, verified_hud_area="synthetic-B"), second)
        with self.assertRaisesRegex(CandidateAssessmentError, "safmr_duplicate_key"):
            normalized_rows((first, replace(first, monthly_cents=second.monthly_cents)))

    def test_exact_pin_missing_dataset_and_effective_period(self):
        row = FY2027_DEMO_ROWS[0]
        for rows, as_of, error in (
            ((), date(2026, 10, 1), "safmr_dataset_unavailable"),
            ((replace(row, monthly_cents=(100, 200, 300, 400, 500)),),
             date(2026, 10, 1), "safmr_dataset_digest_mismatch"),
            (FY2027_DEMO_ROWS, date(2026, 9, 30), "safmr_dataset_out_of_period"),
            (FY2027_DEMO_ROWS, date(2027, 10, 1), "safmr_dataset_out_of_period"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(CandidateAssessmentError, error):
                resolve_fy2027("15146", rows, FY2027_DEMO_SHA256, as_of)
