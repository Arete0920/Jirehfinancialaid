"""Freeze applicant-reported geographic inputs alongside existing encrypted case evidence."""
from datetime import date
from hashlib import sha256

from .assessment_contract import CandidateAssessmentError
from .hud_safmr import (
    FY2027_DATASET_VERSION, FY2027_DEMO_AS_OF, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256,
    FY2027_NORMALIZED_SCHEMA, FY2027_WORKBOOK_SHA256, SafmrRow, normalized_rows, resolve_fy2027,
)
from .questionnaire_validation import QuestionnaireValidationError
from .regional_need import _SHA256, _valid_identifier


GEOGRAPHIC_CONTEXT = "geographic_context"
BASE_EVIDENCE_FIELDS = frozenset(("children", "documents", "school_questions"))


def _reported_context(answers, children, policy, questionnaire_revision, source_version, *, required=False):
    members = answers.get("household", {}).get("members", ())
    zip5 = answers.get("financial_profile", {}).get("housing", {}).get("residential_zip5")
    if policy is None or (not required and zip5 is None and not any(
        "employment" in member or "dependent_age_band" in member for member in members
    )):
        return None
    residents = [member for member in members if member["resides_in_household"]]
    adults = [member for member in residents if member["role"] == "ADULT"]
    dependents = [member for member in residents if member["role"] in ("STUDENT", "DEPENDENT")]
    return {
        "schema": "synthetic-geographic-source-v1",
        "source_version": source_version,
        "questionnaire_revision": questionnaire_revision,
        "policy": {
            "id": str(policy.pk), "revision": policy.revision, "version": policy.version,
            "sha256": policy.policy_sha256,
            "calculation_version": policy.policy_payload["calculation_version"],
        },
        "residence": {"zip5": zip5, "evidence_status": "missing" if zip5 is None else "applicant_reported"},
        "household": {
            "resident_adults": len(adults),
            "resident_dependents": len(dependents),
            "adult_employment": [member.get("employment") for member in adults],
            "dependent_age_bands": [member.get("dependent_age_band") for member in dependents],
        },
        "tuition_selection_ids": sorted(child["selection_id"] for child in children),
    }


def freeze_geographic_context(evidence, *, answers, policy, questionnaire_revision, source_version, required=False):
    context = _reported_context(answers, evidence["children"], policy, questionnaire_revision, source_version,
                                required=required)
    if context is None:
        return
    residence = context["residence"]
    zip5 = residence["zip5"]
    residence["hud_reference"] = None
    if zip5 is not None:
        try:
            row = resolve_fy2027(zip5, FY2027_DEMO_ROWS, FY2027_DEMO_SHA256, FY2027_DEMO_AS_OF)
        except CandidateAssessmentError as exc:
            # A ZIP outside the rehearsal extract still has usable reported evidence.
            if str(exc) != "safmr_zip_unsupported":
                raise
        else:
            residence["hud_reference"] = {
                "area": row.hud_area, "area_name": row.hud_area_name,
                "dataset_version": FY2027_DATASET_VERSION, "dataset_schema": FY2027_NORMALIZED_SCHEMA,
                "workbook_sha256": FY2027_WORKBOOK_SHA256, "extract_sha256": FY2027_DEMO_SHA256,
                "reference_date": FY2027_DEMO_AS_OF.isoformat(),
                "gross_monthly_cents_by_bedroom": list(row.monthly_cents),
            }
    evidence[GEOGRAPHIC_CONTEXT] = context


def validate_frozen_geographic_context(evidence, *, answers, policy, questionnaire_revision, source_version):
    """Check source binding without consulting current geography or policy selection."""
    if GEOGRAPHIC_CONTEXT not in evidence:
        # Historical encrypted manifests preceded this optional field.
        return
    expected = _reported_context(answers, evidence["children"], policy, questionnaire_revision, source_version,
                                 required=True)
    context = evidence[GEOGRAPHIC_CONTEXT]
    try:
        residence = dict(context["residence"])
        reference = residence.pop("hud_reference")
        if expected is None or {**context, "residence": residence} != expected:
            raise ValueError
        if reference is None:
            return
        if (residence["zip5"] is None or type(reference) is not dict
                or set(reference) != {"area", "area_name", "dataset_version", "dataset_schema",
                    "workbook_sha256", "extract_sha256", "reference_date", "gross_monthly_cents_by_bedroom"}
                or any(not _valid_identifier(reference[name]) for name in ("area", "dataset_version", "dataset_schema"))
                or any(not _SHA256.fullmatch(reference[name]) for name in ("workbook_sha256", "extract_sha256"))
                or type(reference["area_name"]) is not str or not reference["area_name"].strip()):
            raise ValueError
        rents = reference["gross_monthly_cents_by_bedroom"]
        if (reference["dataset_schema"] != FY2027_NORMALIZED_SCHEMA
                or date.fromisoformat(reference["reference_date"]).isoformat() != reference["reference_date"]
                or type(rents) is not list):
            raise ValueError
        row = SafmrRow(residence["zip5"], reference["area"], reference["area_name"], tuple(rents))
        if sha256(normalized_rows((row,))).hexdigest() != reference["extract_sha256"]:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise QuestionnaireValidationError("geographic_context_integrity_failed") from None
