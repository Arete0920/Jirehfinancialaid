#!/usr/bin/env python3
"""Normalize selected expenditure benchmarks from four pinned BLS workbooks."""
import argparse
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZipFile


@dataclass(frozen=True, slots=True)
class Workbook:
    table: int
    dimension: str
    title: str
    original_sha256: str
    last_header_row: int
    last_column: str


_WORKBOOKS = {
    'cu-composition-2025.xlsx': Workbook(1502, 'consumer_unit_composition', 'Composition of consumer unit',
        'e4f09fa5778596435643182c12783d1f0db01f95b2a14146878133abad32125b', 5, 'K'),
    'cu-income-before-taxes-2025.xlsx': Workbook(1203, 'before_tax_income', 'Income before taxes',
        '31e4bab8b4edc87763d55edcc3d5303d961bfbfcb168b2df04b6decd942e1c94', 3, 'K'),
    'cu-region-1-year-average-2025.xlsx': Workbook(1800, 'census_region', 'Region of residence',
        'eeb656ae3c1d4b55be518c4896f4e02d763091703c752b1bf48eadff96441766', 3, 'F'),
    'cu-size-2025.xlsx': Workbook(1400, 'consumer_unit_size', 'Size of consumer unit',
        '0680c2eae573523746d51b66cb6b961a2d6725e793e7855ddb1a72acf7939626', 4, 'H'),
}
_ITEMS = (
    'Food at home', 'Housekeeping supplies', 'Apparel and services', 'Gasoline and other fuels',
    'Maintenance and repairs', 'Vehicle insurance', 'Public and other transportation',
    'Health insurance', 'Medical services',
)
_STATISTICS = {1: 'mean_cents', 3: 'standard_error_cents', 4: 'relative_standard_error_bps'}
_TABLES_URL = 'https://www.bls.gov/cex/tables.htm'
_WORKBOOK_DIRECTORY = 'https://www.bls.gov/cex/tables/calendar-year/mean-item-share-average-standard-error/'
_XML = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
_HUNDREDTHS = re.compile(r'([0-9]+)(?:\.([0-9]{1,2}))?')
_SUPPRESSED = frozenset(('b/', 'c/'))


def _published_group_paths(rows, merged_ranges, source):
    headers = {number: dict(rows[number]) for number in range(3, source.last_header_row + 1)}
    for merged_range in merged_ranges:
        first, start, last, end = re.fullmatch(r'([A-Z])(\d+):([A-Z])(\d+)', merged_range).groups()
        start, end = int(start), int(end)
        if start < 3 or end > source.last_header_row:
            continue
        label = headers[start][first]
        for number in range(start, end + 1):
            for position in range(ord(first), ord(last) + 1):
                headers[number][chr(position)] = label
    groups = {}
    for position in range(ord('B'), ord(source.last_column) + 1):
        column = chr(position)
        path = dict.fromkeys(' '.join(header[column].split()) for header in headers.values() if column in header)
        groups[column] = list(path)
        if not groups[column]:
            raise ValueError('Missing BLS consumer-unit group header')
    return groups


def _observation(statistic_rows, column):
    result, markers = {}, {}
    for source_row, metric in zip(statistic_rows, _STATISTICS.values(), strict=True):
        value = source_row.get(column)
        if value is None or value in _SUPPRESSED:
            result[metric] = None
            if value is not None:
                markers[metric] = value
            continue
        match = _HUNDREDTHS.fullmatch(value)
        if match is None:
            raise ValueError('Invalid BLS benchmark value or precision')
        integer, fraction = match.groups()
        result[metric] = 100 * int(integer) + int((fraction or '').ljust(2, '0'))
    if markers:
        result['source_markers'] = markers
    return result


def extract_benchmarks(rows, merged_ranges, source, items=_ITEMS):
    title = (f'Table {source.table}. {source.title}: Annual expenditure means, shares, '
             'standard errors, and relative standard errors, Consumer Expenditure Surveys, 2025')
    if rows[1].get('A') != title or rows[3].get('A') != 'Item':
        raise ValueError('Unexpected BLS worksheet title or header')
    groups = _published_group_paths(rows, merged_ranges, source)
    extracted = {}
    for item in items:
        matches = [number for number, cells in rows.items() if cells.get('A') == item]
        if len(matches) != 1:
            raise ValueError('Missing or duplicate BLS expenditure item')
        number = matches[0]
        if [rows.get(number + offset, {}).get('A') for offset in (1, 2, 3, 4)] != ['Mean', 'Share', 'SE', 'RSE']:
            raise ValueError('Unexpected BLS expenditure statistic rows')
        statistics = [rows[number + offset] for offset in _STATISTICS]
        extracted[item] = {'source_row': number, 'observations': {
            column: _observation(statistics, column) for column in groups
        }}
    return {'groups': groups, 'items': extracted}


def parse_workbook(path, source):
    original = path.read_bytes()
    if sha256(original).hexdigest() != source.original_sha256:
        raise ValueError('Unexpected original BLS workbook SHA-256')
    with ZipFile(BytesIO(original)) as workbook:
        shared_strings = [''.join(item.itertext()) for item in
                          ElementTree.fromstring(workbook.read('xl/sharedStrings.xml'))]
        sheet = ElementTree.fromstring(workbook.read('xl/worksheets/sheet1.xml'))
    rows = {}
    for row in sheet.find(_XML + 'sheetData'):
        cells = {}
        for cell in row.findall(_XML + 'c'):
            value = cell.findtext(_XML + 'v')
            if value is not None:
                column = cell.attrib['r'].rstrip('0123456789')
                cells[column] = shared_strings[int(value)] if cell.get('t') == 's' else value
        rows[int(row.attrib['r'])] = cells
    merged_ranges = tuple(cell.attrib['ref'] for cell in sheet.findall(f'{_XML}mergeCells/{_XML}mergeCell'))
    return extract_benchmarks(rows, merged_ranges, source)


def normalize(directory):
    tables = {}
    for filename, source in _WORKBOOKS.items():
        tables[source.dimension] = {
            'source_url': _WORKBOOK_DIRECTORY + filename, 'original_sha256': source.original_sha256,
            'table': source.table, **parse_workbook(directory / filename, source),
        }
    dataset = {
        'schema': 'bls-ce-expenditure-benchmarks-v1',
        'dataset_version': 'bls-ce-2025-annual-means-selected-benchmarks',
        'publisher': 'U.S. Bureau of Labor Statistics', 'source_index_url': _TABLES_URL,
        'publication_date': '2026-10-29', 'reference_period': '2025',
        'reference_release_url': 'https://www.bls.gov/cex/notices/2026/annual-data-release-2025.htm',
        'geography': 'Published Census regions and separately tabulated national consumer-unit groups',
        'units': 'Annual USD cents for mean and standard error; basis points for relative standard error',
        'relative_standard_error_caution_bps': 2500,
        'data_use_disposition': 'BLS public-domain tabular data with attribution; benchmark evaluation only',
        'data_use_url': 'https://www.bls.gov/opub/copyright-information.htm',
        'missing_data': 'Blank and suppressed statistics stay null; original suppression markers are retained',
        'tables': tables,
    }
    return json.dumps(dataset, sort_keys=True, separators=(',', ':')).encode('ascii')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbook_directory', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    payload = normalize(args.workbook_directory)
    with args.output.open('xb') as output:
        output.write(payload)
    print(f'Validated {len(_WORKBOOKS)} original BLS tables. Normalized SHA-256: {sha256(payload).hexdigest()}')


if __name__ == '__main__':
    main()
