#!/usr/bin/env python3
"""Validate the original HUD Excel file and write deterministic local JSON."""
import argparse
from collections import Counter
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZipFile

from jireh.financial_aid.hud_safmr import (
    FY2027_DEMO_ROWS, FY2027_WORKBOOK_SHA256, SafmrRow, normalized_rows,
)


_XML = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RENT_COLUMNS = ("D", "G", "J", "M", "P")
_HEADERS = {"A": "ZIP\nCode", "B": "HUD Area Code", "C": "HUD Fair Market Rent Area Name",
            **{column: f"SAFMR\n{bedrooms}BR" for bedrooms, column in enumerate(_RENT_COLUMNS)}}


def _read_cells(row, shared_strings):
    cells = {}
    for cell in row.findall(_XML + "c"):
        value = cell.findtext(_XML + "v")
        if value is None:
            continue
        column = re.fullmatch(r"([A-R])[0-9]+", cell.attrib["r"])[1]
        if column in _HEADERS:
            cells[column] = shared_strings[int(value)] if cell.get("t") == "s" else value
    return cells


def parse_workbook(path):
    original = path.read_bytes()
    if sha256(original).hexdigest() != FY2027_WORKBOOK_SHA256:
        raise ValueError("Unexpected original HUD workbook SHA-256")
    with ZipFile(BytesIO(original)) as workbook:
        shared_strings = ["".join(item.itertext()) for item in
                          ElementTree.fromstring(workbook.read("xl/sharedStrings.xml"))]
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
    header, *data = sheet.find(_XML + "sheetData")
    if _read_cells(header, shared_strings) != _HEADERS:
        raise ValueError("Unexpected FY2027 SAFMR workbook headers")
    rows = []
    for line in data:
        if not any(cell.find(_XML + "v") is not None for cell in line):
            continue
        cells = _read_cells(line, shared_strings)
        if cells.keys() != _HEADERS.keys() or any(
            re.fullmatch(r"[0-9]+", cells[column]) is None for column in _RENT_COLUMNS
        ):
            raise ValueError("Missing or malformed FY2027 SAFMR row")
        rows.append(SafmrRow(cells["A"], cells["B"], cells["C"],
                            tuple(int(cells[column]) * 100 for column in _RENT_COLUMNS)))
    return tuple(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows = parse_workbook(args.workbook)
    normalized = normalized_rows(rows)
    extracted = tuple(row for row in rows if row.zip5 == "15146")
    if extracted != FY2027_DEMO_ROWS:
        raise ValueError("ZIP 15146 reference extract differs from the workbook")
    zip_counts = Counter(row.zip5 for row in rows)
    with args.output.open("xb") as output:
        output.write(normalized)
    print(f"Rows: {len(rows)}")
    print(f"Distinct ZIPs: {len(zip_counts)}")
    print(f"ZIPs with multiple HUD areas: {sum(count > 1 for count in zip_counts.values())}")
    print(f"HUD areas: {len({row.hud_area for row in rows})}")
    print(f"Normalized SHA-256: {sha256(normalized).hexdigest()}")


if __name__ == "__main__":
    main()
