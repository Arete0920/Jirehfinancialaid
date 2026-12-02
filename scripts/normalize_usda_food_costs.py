#!/usr/bin/env python3
"""Normalize the pinned USDA October 2026 monthly food cost report offline."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess


SOURCE_URL = "https://www.fns.usda.gov/sites/default/files/resource-files/CostofFoodOct2026LowModLib.pdf"
SOURCE_SHA256 = "3953ce67c9a1f47adc5d7fe18cf18fff04534cb3f00ba348b0cc08a4b804aff9"
_PLAN_ORDER = ("low_cost", "moderate_cost", "liberal")
_GROUPS = {
    "child": {"1 year", "2-3 years", "4-5 years", "6-8 years", "9-11 years"},
    "female": {"12-13 years", "14-18 years", "19-50 years", "51-70 years", "71+ years"},
    "male": {"12-13 years", "14-18 years", "19-50 years", "51-70 years", "71+ years"},
}
_SECTION = {"Child:": "child", "Female:": "female", "Male:": "male"}
_AMOUNT = r"\$([0-9]+)\.([0-9]{2})"
_ROW = re.compile(r"([0-9+-]+ years?)" + (r"\s+" + _AMOUNT) * 6)
_SIZE_ADJUSTMENT_BPS = {"1": 2000, "2": 1000, "3": 500, "4": 0, "5": -500, "6": -500, "7+": -1000}


def monthly_rows(document):
    if "U.S. Average, October 2026" not in document:
        raise ValueError("Unexpected USDA report period or geographic basis")
    rows = {group: {} for group in _GROUPS}
    group = None
    for line in document.splitlines():
        label = line.strip()
        if label in _SECTION:
            group = _SECTION[label]
        elif group is not None and "$" in label:
            match = _ROW.fullmatch(label)
            if match is None:
                raise ValueError("Malformed USDA food cost row")
            age, *amounts = match.groups()
            if age not in _GROUPS[group] or age in rows[group]:
                raise ValueError("Unexpected or duplicate USDA age band")
            # Columns are weekly and monthly pairs for each plan.
            costs = [int(amounts[index]) * 100 + int(amounts[index + 1]) for index in (2, 6, 10)]
            if not 0 < costs[0] <= costs[1] <= costs[2]:
                raise ValueError("Unexpected USDA monthly plan values")
            rows[group][age] = costs
    return rows


def normalize(path):
    original = path.read_bytes()
    if sha256(original).hexdigest() != SOURCE_SHA256:
        raise ValueError("Unexpected original USDA report SHA-256")
    transcript = subprocess.run(
        ["pdftotext", "-layout", "-", "-"], input=original, check=True, capture_output=True,
    ).stdout.decode("utf-8")
    rows = monthly_rows(transcript)
    if any(set(rows[group]) != expected for group, expected in _GROUPS.items()):
        raise ValueError("Incomplete USDA age and sex groups")
    dataset = {
        "schema": "usda-food-cost-monthly-cents-v1",
        "dataset_version": "usda-home-food-2026-10-low-moderate-liberal",
        "publisher": "USDA",
        "source_url": SOURCE_URL,
        "original_sha256": SOURCE_SHA256,
        "published_month": "2026-11",
        "reference_month": "2026-10",
        "geography": "U.S. average as published",
        "units": "USD cents per person per month before household-size adjustment",
        "base_household_size": 4,
        "household_size_adjustment_bps": _SIZE_ADJUSTMENT_BPS,
        "covered_expenses": ["food_prepared_at_home"],
        "excluded_expenses": ["food_away_from_home", "household_supplies"],
        "overlap_exclusions": ["other_food_at_home_allowances"],
        "missing_row_treatment": "unavailable",
        "data_use_disposition": "local source validation; distribution approval pending",
        "plan_order": _PLAN_ORDER,
        "rows": rows,
    }
    return json.dumps(dataset, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    payload = normalize(args.report)
    with args.output.open("xb") as output:
        output.write(payload)
    print(f"Validated 15 source groups and 45 values. Normalized SHA-256: {sha256(payload).hexdigest()}")


if __name__ == "__main__":
    main()
