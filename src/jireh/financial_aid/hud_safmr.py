"""Pinned HUD FY2027 ZIP-level gross rent data for fictional housing review."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import re

from .assessment_contract import _reject
from .regional_need import _valid_identifier


FY2027_DATASET_VERSION = "hud-fy2027-safmr"
FY2027_NORMALIZED_SCHEMA = "hud-fy2027-safmr-zip-area-cents-v1"
FY2027_WORKBOOK_URL = "https://www.huduser.gov/portal/datasets/fmr/fmr2027/FY27_safmrs.xlsx"
FY2027_WORKBOOK_SHA256 = "532d862a0a95ebb6ef7ff35a9a12924d2451a5fc985ca57a83fc334f229f0a8a"
FY2027_EFFECTIVE_FROM = date(2026, 10, 1)
FY2027_EFFECTIVE_UNTIL = date(2027, 10, 1)
_ZIP5 = re.compile(r"[0-9]{5}")


@dataclass(frozen=True, slots=True)
class SafmrRow:
    zip5: str
    hud_area: str
    hud_area_name: str
    monthly_cents: tuple[int, int, int, int, int]


# Bounded reference extract from the pinned original. Unsupported ZIPs in this
# extract do not imply lack of coverage in the full HUD release.
FY2027_DEMO_ROWS = (
    SafmrRow("15146", "METRO38300M38300", "Pittsburgh, PA HUD Metro FMR Area",
             (118_000, 125_000, 152_000, 194_000, 211_000)),
)
FY2027_DEMO_SHA256 = "15b242a812ae8d289bae2b93a83bfba66c8ad3911caaa838c26cdbf121e768f1"
FY2027_DEMO_AS_OF = date(2026, 12, 2)


def valid_zip5(value):
    return type(value) is str and _ZIP5.fullmatch(value) is not None


def normalized_rows(rows):
    """Canonical original SAFMR cells, excluding percentage payment standards."""
    if type(rows) is not tuple or not rows:
        _reject("safmr_dataset_unavailable")
    by_key = {}
    for row in rows:
        if (type(row) is not SafmrRow or not valid_zip5(row.zip5)
                or not _valid_identifier(row.hud_area)
                or type(row.hud_area_name) is not str or not row.hud_area_name
                or row.hud_area_name != row.hud_area_name.strip() or not row.hud_area_name.isprintable()
                or type(row.monthly_cents) is not tuple or len(row.monthly_cents) != 5
                or any(type(value) is not int or not 0 < value <= 10_000_000 for value in row.monthly_cents)):
            _reject("safmr_row_invalid")
        key = (row.zip5, row.hud_area)
        if key in by_key:
            _reject("safmr_duplicate_key")
        by_key[key] = [*key, row.hud_area_name, *row.monthly_cents]
    payload = [FY2027_NORMALIZED_SCHEMA, [by_key[key] for key in sorted(by_key)]]
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def resolve_fy2027(zip5, rows, expected_sha256, as_of, *, verified_hud_area=None):
    """Match published geography. A successful match does not verify residence."""
    if not valid_zip5(zip5):
        _reject("safmr_zip_invalid")
    if type(as_of) is not date or not FY2027_EFFECTIVE_FROM <= as_of < FY2027_EFFECTIVE_UNTIL:
        _reject("safmr_dataset_out_of_period")
    if sha256(normalized_rows(rows)).hexdigest() != expected_sha256:
        _reject("safmr_dataset_digest_mismatch")
    matches = [row for row in rows if row.zip5 == zip5]
    if not matches:
        _reject("safmr_zip_unsupported")
    if verified_hud_area is not None:
        matches = [row for row in matches if row.hud_area == verified_hud_area]
        if not matches:
            _reject("safmr_area_mismatch")
    if len(matches) != 1:
        _reject("safmr_zip_ambiguous")
    return matches[0]
