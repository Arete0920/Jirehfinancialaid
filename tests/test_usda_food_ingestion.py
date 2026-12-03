from unittest import TestCase

from scripts.normalize_usda_food_costs import monthly_rows


class UsdaFoodIngestionTests(TestCase):
    def test_thrifty_preserves_its_age_groups_and_excludes_the_reference_family_total(self):
        document = """
        U.S. Average, October 2026
        Child:
        6-8 years $48.30 $209.30
        Female:
        14-19 years $60.10 $260.50
        20-50 years $58.70 $254.20
        Male:
        20-50 years $73.70 $319.10
        Reference Family:4
        and Two Children, 6–8 and 9–11 years $236.50 $1,024.60
        """
        self.assertEqual(monthly_rows(document, thrifty=True), {
            "child": {"6-8 years": [20930]},
            "female": {"14-19 years": [26050], "20-50 years": [25420]},
            "male": {"20-50 years": [31910]},
        })
        with self.assertRaisesRegex(ValueError, "age band"):
            monthly_rows(document.replace("20-50 years", "19-50 years"), thrifty=True)

    def test_monthly_values_use_integer_cents_and_keep_published_groups(self):
        document = """
        U.S. Average, October 2026
        Child:
        1 year $1.01 $4.37 $2.01 $8.70 $3.01 $13.04
        Female:
        19-50 years $11.01 $47.71 $12.01 $52.04 $13.01 $56.37
        Male:
        19-50 years $21.01 $91.04 $22.01 $95.37 $23.01 $99.70
        """
        self.assertEqual(monthly_rows(document), {
            "child": {"1 year": [437, 870, 1304]},
            "female": {"19-50 years": [4771, 5204, 5637]},
            "male": {"19-50 years": [9104, 9537, 9970]},
        })

    def test_rejects_duplicate_or_malformed_published_amounts(self):
        start = "U.S. Average, October 2026\nChild:\n"
        row = "1 year $1.00 $4.33 $2.00 $8.67 $3.00 $13.00\n"
        for payload in (start + row + row, start + row.replace("$8.67", "$8.6"),
                        "U.S. Average, November 2026\nChild:\n" + row):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                monthly_rows(payload)
