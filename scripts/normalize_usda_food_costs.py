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
THRIFTY_SOURCE_URL = "https://www.fns.usda.gov/sites/default/files/resource-files/CostofFoodOct2026Thrifty.pdf"
THRIFTY_SOURCE_SHA256 = "b4c20d33aae988b6aadfff441e1f0f4e26d5ab4f6a850305a334c98affcfd02d"
_PLAN_ORDER = ("low_cost", "moderate_cost", "liberal")
_GROUPS = {
    "child": {"1 year", "2-3 years", "4-5 years", "6-8 years", "9-11 years"},
    "female": {"12-13 years", "14-18 years", "19-50 years", "51-70 years", "71+ years"},
    "male": {"12-13 years", "14-18 years", "19-50 years", "51-70 years", "71+ years"},
}
_THRIFTY_ADULT_GROUPS = {"12-13 years", "14-19 years", "20-50 years", "51-70 years", "71+ years"}
_THRIFTY_GROUPS = {"child": _GROUPS["child"], "female": _THRIFTY_ADULT_GROUPS, "male": _THRIFTY_ADULT_GROUPS}
_SECTION = {"Child:": "child", "Female:": "female", "Male:": "male"}
_AMOUNT = r"\$([0-9]+)\.([0-9]{2})"
_ROW = re.compile(r"([0-9+-]+ years?)" + (r"\s+" + _AMOUNT) * 6)
_THRIFTY_ROW = re.compile(r"([0-9+-]+ years?)" + (r"\s+" + _AMOUNT) * 2)
_SIZE_ADJUSTMENT_BPS = {"1": 2000, "2": 1000, "3": 500, "4": 0, "5": -500, "6": -500, "7+": -1000}


def monthly_rows(document, *, thrifty=False):
    if "U.S. Average, October 2026" not in document:
        raise ValueError("Unexpected USDA report period or geographic basis")
    groups = _THRIFTY_GROUPS if thrifty else _GROUPS
    row_pattern = _THRIFTY_ROW if thrifty else _ROW
    rows = {group: {} for group in groups}
    group = None
    for line in document.splitlines():
        label = line.strip()
        if thrifty and label == "Reference Family:4":
            break
        if label in _SECTION:
            group = _SECTION[label]
        elif group is not None and "$" in label:
            match = row_pattern.fullmatch(label)
            if match is None:
                raise ValueError("Malformed USDA food cost row")
            age, *amounts = match.groups()
            if age not in groups[group] or age in rows[group]:
                raise ValueError("Unexpected or duplicate USDA age band")
            # Columns are weekly and monthly pairs for each plan.
            costs = [int(amounts[index]) * 100 + int(amounts[index + 1]) for index in range(2, len(amounts), 4)]
            if costs[0] <= 0 or costs != sorted(costs):
                raise ValueError("Unexpected USDA monthly plan values")
            rows[group][age] = costs
    return rows


def normalize(path):
    original = path.read_bytes()
    original_sha256 = sha256(original).hexdigest()
    if original_sha256 not in (SOURCE_SHA256, THRIFTY_SOURCE_SHA256):
        raise ValueError("Unexpected original USDA report SHA-256")
    thrifty = original_sha256 == THRIFTY_SOURCE_SHA256
    groups = _THRIFTY_GROUPS if thrifty else _GROUPS
    transcript = subprocess.run(
        ["pdftotext", "-layout", "-", "-"], input=original, check=True, capture_output=True,
    ).stdout.decode("utf-8")
    rows = monthly_rows(transcript, thrifty=thrifty)
    if any(set(rows[group]) != expected for group, expected in groups.items()):
        raise ValueError("Incomplete USDA age and sex groups")
    dataset = {
        "schema": "usda-food-cost-monthly-cents-v1",
        "dataset_version": "usda-home-food-2026-10-thrifty" if thrifty else "usda-home-food-2026-10-low-moderate-liberal",
        "publisher": "USDA",
        "source_url": THRIFTY_SOURCE_URL if thrifty else SOURCE_URL,
        "original_sha256": original_sha256,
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
        "plan_order": ("thrifty",) if thrifty else _PLAN_ORDER,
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
    print(f"Validated pinned USDA source groups. Normalized SHA-256: {sha256(payload).hexdigest()}")


if __name__ == "__main__":
    main()
