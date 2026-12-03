from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.normalize_bls_ce_benchmarks import (
    Workbook, extract_benchmarks, parse_workbook,
)


class BlsConsumerExpenditureIngestionTests(TestCase):
    def setUp(self):
        self.source = Workbook(1400, 'consumer_unit_size', 'Size of consumer unit', '0' * 64, 4, 'C')
        self.rows = {
            1: {'A': 'Table 1400. Size of consumer unit: Annual expenditure means, shares, '
                     'standard errors, and relative standard errors, Consumer Expenditure Surveys, 2025'},
            3: {'A': 'Item', 'B': 'Two or more people'},
            4: {'B': 'Two\npeople', 'C': 'Three people'},
            10: {'A': 'Housekeeping supplies'},
            11: {'A': 'Mean', 'B': '0.0', 'C': '923.45'},
            12: {'A': 'Share'},
            13: {'A': 'SE', 'C': '237.56'},
            14: {'A': 'RSE', 'C': '25.72'},
        }

    def test_preserves_group_hierarchy_amount_and_measurement_uncertainty(self):
        table = extract_benchmarks(self.rows, ('B3:C3',), self.source, ('Housekeeping supplies',))
        self.assertEqual(table['groups'], {'B': ['Two or more people', 'Two people'],
                                           'C': ['Two or more people', 'Three people']})
        item = table['items']['Housekeeping supplies']
        self.assertEqual(item['source_row'], 10)
        self.assertEqual(item['observations'], {
            'B': {'mean_cents': 0, 'standard_error_cents': None, 'relative_standard_error_bps': None},
            'C': {'mean_cents': 92345, 'standard_error_cents': 23756, 'relative_standard_error_bps': 2572},
        })

    def test_rejects_wrong_statistic_and_precision_without_silent_rounding(self):
        for row, col, replacement in ((14, 'A', 'SE'), (11, 'C', '923.451'), (11, 'C', '-5')):
            with self.subTest(row=row, replacement=replacement):
                edited = {**self.rows, row: {**self.rows[row], col: replacement}}
                with self.assertRaises(ValueError):
                    extract_benchmarks(edited, ('B3:C3',), self.source, ('Housekeeping supplies',))

    def test_retains_published_suppression_marker_and_does_not_impute_zero(self):
        edited = {**self.rows, 11: {'A': 'Mean', 'C': 'b/'}}
        table = extract_benchmarks(edited, ('B3:C3',), self.source, ('Housekeeping supplies',))
        item = table['items']['Housekeeping supplies']['observations']['C']
        self.assertIsNone(item['mean_cents'])
        self.assertEqual(item['source_markers'], {'mean_cents': 'b/'})

    def test_rejects_workbook_that_does_not_match_pinned_original(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'source.xlsx'
            path.write_bytes(b'an unrecognized workbook')
            with self.assertRaisesRegex(ValueError, 'original BLS workbook SHA-256'):
                parse_workbook(path, self.source)
