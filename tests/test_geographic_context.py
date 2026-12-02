from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from jireh.financial_aid.geographic_context import freeze_geographic_context, validate_frozen_geographic_context
from jireh.financial_aid.questionnaire_validation import QuestionnaireValidationError


class GeographicContextTests(TestCase):
    def setUp(self):
        self.policy = SimpleNamespace(
            pk=UUID("4fb432a1-c774-48f2-a56e-959773c7e41e"), revision=2,
            policy_sha256="a" * 64, version="fixture-policy-v2",
            policy_payload={"calculation_version": "synthetic-arithmetic-v3"},
        )
        self.answers = {
            "financial_profile": {"housing": {"residential_zip5": "15146"}},
            "household": {"members": [
                {"role": "ADULT", "resides_in_household": True, "employment": "FULL_TIME"},
                {"role": "ADULT", "resides_in_household": True, "employment": "PART_TIME"},
                {"role": "STUDENT", "resides_in_household": True, "dependent_age_band": "AGE_6_11"},
                {"role": "DEPENDENT", "resides_in_household": True, "dependent_age_band": "AGE_12_17"},
                {"role": "CONTRIBUTOR", "resides_in_household": False},
            ]},
        }
        self.evidence = {"children": [{"selection_id": str(UUID("8044abb2-67ee-41fa-a2cf-36e6759057d9"))}]}
        self.binding = {"answers": self.answers, "policy": self.policy, "questionnaire_revision": 7, "source_version": 1}

    def test_frozen_housing_reference_and_household_composition_replay_without_lookup(self):
        freeze_geographic_context(self.evidence, **self.binding)
        context = self.evidence["geographic_context"]
        self.assertEqual(context["household"], {"resident_adults": 2, "resident_dependents": 2,
            "adult_employment": ["FULL_TIME", "PART_TIME"], "dependent_age_bands": ["AGE_6_11", "AGE_12_17"]})
        self.assertEqual(len(context["tuition_selection_ids"]), 1)
        self.assertEqual(context["residence"]["evidence_status"], "applicant_reported")
        self.assertEqual(context["residence"]["hud_reference"]["area"], "METRO38300M38300")
        self.assertEqual(context["residence"]["hud_reference"]["workbook_sha256"],
                         "532d862a0a95ebb6ef7ff35a9a12924d2451a5fc985ca57a83fc334f229f0a8a")
        self.assertEqual(context["residence"]["hud_reference"]["extract_sha256"],
                         "15b242a812ae8d289bae2b93a83bfba66c8ad3911caaa838c26cdbf121e768f1")
        self.assertEqual(context["residence"]["hud_reference"]["gross_monthly_cents_by_bedroom"][2], 152000)
        with patch("jireh.financial_aid.geographic_context.resolve_fy2027", side_effect=AssertionError):
            validate_frozen_geographic_context(self.evidence, **self.binding)

    def test_reported_leading_zero_zip_survives_when_reference_extract_has_no_matching_row(self):
        self.answers["financial_profile"]["housing"]["residential_zip5"] = "01001"
        freeze_geographic_context(self.evidence, **self.binding)
        self.assertEqual(self.evidence["geographic_context"]["residence"],
                         {"zip5": "01001", "evidence_status": "applicant_reported", "hud_reference": None})
        validate_frozen_geographic_context(self.evidence, **self.binding)

    def test_residence_roster_revision_and_policy_changes_do_not_reuse_prior_context(self):
        freeze_geographic_context(self.evidence, **self.binding)
        changed = deepcopy(self.answers)
        changed["household"]["members"][0]["employment"] = "RETIRED"
        other_zip = deepcopy(self.answers)
        other_zip["financial_profile"]["housing"]["residential_zip5"] = "01001"
        other_policy = SimpleNamespace(**(vars(self.policy) | {"revision": 3}))
        for update in ({"answers": changed}, {"answers": other_zip}, {"questionnaire_revision": 8},
                       {"source_version": 2}, {"policy": other_policy}):
            with self.subTest(update=update.keys()), self.assertRaises(QuestionnaireValidationError):
                validate_frozen_geographic_context(self.evidence, **(self.binding | update))

    def test_a_modified_historical_hud_row_fails_integrity_validation(self):
        freeze_geographic_context(self.evidence, **self.binding)
        rent = self.evidence["geographic_context"]["residence"]["hud_reference"]
        rent["gross_monthly_cents_by_bedroom"][2] += 1
        with self.assertRaises(QuestionnaireValidationError):
            validate_frozen_geographic_context(self.evidence, **self.binding)

    def test_clearing_new_inputs_does_not_restore_a_legacy_basis(self):
        self.answers["financial_profile"]["housing"].clear()
        self.answers["household"]["members"].clear()
        freeze_geographic_context(self.evidence, **self.binding)
        self.assertNotIn("geographic_context", self.evidence)
        freeze_geographic_context(self.evidence, **self.binding, required=True)
        self.assertEqual(self.evidence["geographic_context"]["residence"]["evidence_status"], "missing")
        validate_frozen_geographic_context(self.evidence, **self.binding)
