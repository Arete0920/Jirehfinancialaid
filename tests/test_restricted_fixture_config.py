"""Private manifest/startup tests; no database connection or readiness assertion."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_restricted_acceptance_config as base
from jireh.runtime.config import RuntimeConfigurationError
from jireh.runtime.restricted_fixtures import MAX_FIXTURE_BYTES, MAX_MANIFEST_BYTES


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sample_fixture(scope):
    """Explicit unresolved test evidence; no saved policy or assessment is created."""
    return {
        "fixture_id": "44444444-4444-4444-8444-444444444444", "fixture_revision": 1,
        "school_id": scope[0], "household_id": scope[1], "academic_year_id": scope[2],
        "application_id": "55555555-5555-4555-8555-555555555555",
        "submission_id": "66666666-6666-4666-8666-666666666666", "source_version": 2,
        "policy_id": "77777777-7777-4777-8777-777777777777",
        "plan_id": "88888888-8888-4888-8888-888888888888",
        "context_source_id": "99999999-9999-4999-8999-999999999999", "context_source_revision": 1,
        "context_observed_at": "2026-11-29T00:00:00+00:00", "context_verified_at": "2026-11-29T00:00:00+00:00",
        "context_verified_by_user_id": 101,
        "authorized_member_ids": ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"], "adults": 2, "children": 1,
        "geography": {"county_fips": "42003", "address_verified": True, "hud_geography_code": "4200399999"},
        "crosswalk": {"hud_fiscal_year": 2026, "rows": [{"geography_code": "4200399999", "area_code": "FIXTURE_AREA"}]},
        "allowance_table": {"dataset_version": "explicit-unresolved-fixture-v1", "dataset_year": 2026,
            "allowances": [{"region_code": "FIXTURE_AREA", "adults": 2, "children": 1, "annual_cents": 0}]},
        "students": [{"selection_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "grade_band_code": "elementary",
            "allocated_sibling_discount_cents": 0, "allocated_need_cents": 0,
            "buckets": [{"bucket": bucket, "criterion_version": "explicit-" + bucket + "-v1", "state": "missing",
                "source_id": None, "source_revision": None, "source_sha256": None, "bound_submission_version": None,
                "observed_at": None, "verified_at": None, "verified_by_user_id": None, "document_ids": [],
                "basis_cents": None} for bucket in ("need", "mission", "marketing", "merit", "hardship")]}],
    }


class RestrictedFixtureConfigTests(unittest.TestCase):
    def setUp(self):
        self.fixture = base.RestrictedAcceptanceConfigTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.project = Path(__file__).resolve().parents[1]

    def manifest(self, *, fixture=None, saved=True, income=False):
        scope = self.fixture.scope
        return {"schema": "jireh-restricted-fixtures-v1",
            "submitted_aid": [] if fixture is None else [{"fixture": fixture, "sha256": sha256(canonical(fixture)).hexdigest()}],
            "saved_need": {"school_id": scope[0], "household_id": scope[1], "academic_year_id": scope[2],
                "grades": [["cccccccc-cccc-4ccc-8ccc-cccccccccccc", "elementary"]],
                "enrollment_plan_id": "88888888-8888-4888-8888-888888888888"} if saved else None,
            "legacy_income_review": income}

    def write(self, value):
        self.fixture.manifest.write_bytes(canonical(value))
        self.fixture.manifest.chmod(0o600)

    def startup(self, assertions, *, surface="customer"):
        env = {name: value for name, value in os.environ.items()
               if not name.startswith("JIREH_") and name != "DJANGO_SETTINGS_MODULE"}
        env.update(self.fixture.env)
        env["DJANGO_SETTINGS_MODULE"] = ("jireh.runtime.restricted_settings" if surface == "customer"
                                         else "jireh.runtime.restricted_operator_settings")
        if surface == "operator":
            env["JIREH_ALLOWED_HOSTS"] = "operations.example.invalid"
        env["PYTHONPATH"] = str(self.project / "src")
        script = '''
import importlib, os, sys
importlib.import_module(os.environ["DJANGO_SETTINGS_MODULE"])
assert "jireh.financial_aid.models" not in sys.modules
assert "django.contrib.auth.models" not in sys.modules
from django.db.backends.base.base import BaseDatabaseWrapper
def forbidden_database(*args, **kwargs):
    raise AssertionError("Fixture startup must not connect to a database")
BaseDatabaseWrapper.ensure_connection = forbidden_database
import django
django.setup()
from django.conf import settings
from jireh.runtime.restricted_admission import restricted_profile_configured
''' + assertions
        return subprocess.run([sys.executable, "-c", script], env=env, cwd=self.project,
                              capture_output=True, text=True, timeout=30)

    def assert_startup(self, assertions, *, surface="customer"):
        result = self.startup(assertions, surface=surface)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_empty_manifest_is_explicit_and_flags_preserve_forbidden_profiles(self):
        config = self.fixture.read()
        self.assertEqual(config.fixture_manifest, self.fixture.manifest.read_bytes())
        self.assertNotIn("submitted_aid", repr(config))
        self.assert_startup('''
assert restricted_profile_configured("customer")
assert settings.JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES == {}
assert settings.JIREH_SAVED_NEED_FIXTURE is None
assert settings.JIREH_RESTRICTED_LEGACY_INCOME_REVIEW is False
assert settings.JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE is True
assert settings.JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE is True
assert settings.JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE is False
assert settings.JIREH_SYNTHETIC_SUBMISSION_ONLY is False
''')

    def test_private_bounded_file_and_duplicate_json_keys_are_required(self):
        valid = self.fixture.manifest.read_bytes()
        self.fixture.manifest.chmod(0o644)
        with self.assertRaises(RuntimeConfigurationError):
            self.fixture.read()
        self.fixture.manifest.chmod(0o600)
        alias = self.fixture.manifest.with_name("alias.json")
        alias.symlink_to(self.fixture.manifest)
        for value in (b"", b" " * (MAX_MANIFEST_BYTES + 1), b'{"schema":"x","schema":"x"}', b'{"x":NaN}'):
            self.fixture.manifest.write_bytes(value)
            with self.subTest(size=len(value)), self.assertRaises(RuntimeConfigurationError):
                self.fixture.read()
        self.fixture.manifest.write_bytes(valid)
        for value in (str(alias), str(self.fixture.manifest.parent), "relative.json"):
            with self.subTest(path=value), self.assertRaises(RuntimeConfigurationError):
                self.fixture.read(changes={"JIREH_RESTRICTED_FIXTURES_FILE": value})

    def test_scope_digest_duplicates_counts_and_explicit_income_opt_in_fail_closed(self):
        row = sample_fixture(self.fixture.scope)
        valid = self.manifest(fixture=row)
        cases = [valid | {"unexpected": True}, valid | {"legacy_income_review": "false"},
                 self.manifest(saved=False, income=True), valid | {"submitted_aid": valid["submitted_aid"] * 101},
                 valid | {"submitted_aid": valid["submitted_aid"] * 2}]
        bad = deepcopy(valid)
        bad["submitted_aid"][0]["sha256"] = "0" * 64
        cases.append(bad)
        bad = deepcopy(row)
        bad["household_id"] = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        cases.append(self.manifest(fixture=bad))
        bad = deepcopy(row)
        bad["students"][0]["grade_band_code"] = "X" * MAX_FIXTURE_BYTES
        cases.append(self.manifest(fixture=bad))
        bad = deepcopy(valid)
        bad["saved_need"]["grades"] *= 2
        cases.append(bad)
        bad = deepcopy(valid)
        bad["saved_need"]["school_id"] = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        cases.append(bad)
        for value in cases:
            self.write(value)
            with self.subTest(fields=tuple(value)), self.assertRaises(RuntimeConfigurationError) as error:
                self.fixture.read()
            self.assertNotIn(row["household_id"], str(error.exception))

    def test_startup_constructs_exact_typed_values_without_a_database(self):
        self.write(self.manifest(fixture=sample_fixture(self.fixture.scope), income=True))
        self.assert_startup('''
from uuid import UUID
from jireh.financial_aid.submitted_aid_policy import SubmittedAidFixture, fixture_digest
from jireh.schools.saved_need_workspace import SavedNeedFixture
assert restricted_profile_configured("customer")
registry = settings.JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES
assert len(registry) == 1
fixture = registry[UUID("44444444-4444-4444-8444-444444444444")]
assert type(fixture) is SubmittedAidFixture
assert fixture.source_version == 2
assert all(row.state == "missing" for row in fixture.students[0].buckets)
assert len(fixture_digest(fixture)) == 64
assert type(settings.JIREH_SAVED_NEED_FIXTURE) is SavedNeedFixture
assert settings.JIREH_SAVED_NEED_FIXTURE.grades == ((UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"), "elementary"),)
assert settings.JIREH_RESTRICTED_LEGACY_INCOME_REVIEW is True
''')

    def test_nested_fixture_structure_is_validated_after_model_loading(self):
        original = sample_fixture(self.fixture.scope)
        cases = []
        bad = deepcopy(original)
        bad["fixture_revision"] = True
        cases.append(bad)
        bad = deepcopy(original)
        bad["students"] *= 2
        cases.append(bad)
        bad = deepcopy(original)
        bad["students"][0]["buckets"][1]["bucket"] = "need"
        cases.append(bad)
        bad = deepcopy(original)
        bad["authorized_member_ids"] *= 2
        cases.append(bad)
        bad = deepcopy(original)
        bad["crosswalk"]["rows"] *= 2
        cases.append(bad)
        bad = deepcopy(original)
        bad["context_observed_at"] = "2026-11-29T00:00:00Z"
        cases.append(bad)
        for value in cases:
            self.write(self.manifest(fixture=value))
            # The envelope and its exact digest are valid; typed conversion must deny startup.
            self.fixture.read()
            result = self.startup("raise AssertionError('Invalid fixture reached startup')")
            with self.subTest(fields=tuple(value)):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("RuntimeConfigurationError", result.stderr)
                self.assertNotIn("Invalid fixture reached startup", result.stderr)

    def test_three_students_are_admitted_only_within_the_declared_household(self):
        row = sample_fixture(self.fixture.scope)
        row["children"] = 3
        row["allowance_table"]["allowances"][0]["children"] = 3
        row["students"] = [deepcopy(row["students"][0]) for _ in range(3)]
        for index, student in enumerate(row["students"]):
            student["selection_id"] = f"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb{index}"
        self.write(self.manifest(fixture=row))
        self.assert_startup('''
fixture, = settings.JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES.values()
assert fixture.children == 3
assert len(fixture.students) == 3
assert len({student.selection_id for student in fixture.students}) == 3
assert all(bucket.state == "missing" for student in fixture.students for bucket in student.buckets)
''')
        for invalid in (row | {"children": 2}, row | {"students": []}):
            self.write(self.manifest(fixture=invalid))
            result = self.startup("raise AssertionError('Invalid count reached startup')")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("RuntimeConfigurationError", result.stderr)
            self.assertNotIn("Invalid count reached startup", result.stderr)

    def test_manifest_is_frozen_until_restart_and_live_registry_tampering_is_detected(self):
        self.write(self.manifest(fixture=sample_fixture(self.fixture.scope)))
        config = self.fixture.read()
        captured = config.fixture_manifest
        self.fixture.manifest.write_text("invalid replacement")
        self.assertEqual(config.fixture_manifest, captured)
        with self.assertRaises(RuntimeConfigurationError):
            self.fixture.read()
        self.fixture.manifest.write_bytes(captured)
        self.assert_startup('''
from dataclasses import replace
from pathlib import Path
from uuid import UUID
from jireh.runtime.restricted_fixtures import fixture_settings
config = settings.JIREH_RESTRICTED_CONFIG
Path(os.environ["JIREH_RESTRICTED_FIXTURES_FILE"]).write_text("invalid replacement")
assert restricted_profile_configured("customer")
settings.JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES.clear()
assert not restricted_profile_configured("customer")
for name, value in fixture_settings(config).items():
    setattr(settings, name, value)
assert restricted_profile_configured("customer")
settings.JIREH_SAVED_NEED_FIXTURE = replace(settings.JIREH_SAVED_NEED_FIXTURE,
    household_id=UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"))
assert not restricted_profile_configured("customer")
''')

    def test_income_opt_out_and_invalid_runtime_never_fall_back_to_legacy_flags(self):
        self.write(self.manifest())
        self.assert_startup('''
from uuid import UUID
from jireh.schools.fictional_need_decisions import fixture_matches
from jireh.schools.fictional_income_reviews import income_fixture_matches
scope = settings.JIREH_FINANCIAL_FIXTURE_SCOPES[0]
assert restricted_profile_configured("customer")
assert not income_fixture_matches(scope[0], scope[2], scope[1])
assert not fixture_matches(scope[0], UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"), scope[1])
settings.JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE = True
settings.JIREH_SYNTHETIC_SUBMISSION_ONLY = True
settings.JIREH_RESTRICTED_LEGACY_INCOME_REVIEW = True
assert not restricted_profile_configured("customer")
assert not fixture_matches(scope[0], scope[2], scope[1])
assert not income_fixture_matches(scope[0], scope[2], scope[1])
''')

    def test_operator_startup_does_not_read_financial_manifest_or_enable_p2_p3(self):
        self.fixture.manifest.unlink()
        self.fixture.questionnaire.unlink()
        self.fixture.document.unlink()
        self.assert_startup('''
assert restricted_profile_configured("operator")
assert settings.JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE is False
assert settings.JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE is False
assert getattr(settings, "JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES", None) is None
''', surface="operator")


    def test_tax_pack_admission_is_scoped_digest_bound_and_customer_only(self):
        scope = self.fixture.scope
        fixture = {"school_id": scope[0], "household_id": scope[1], "academic_year_id": scope[2],
            "application_id": "55555555-5555-4555-8555-555555555555", "tax_year": 2025,
            "units": [{"status": "SINGLE", "member_ids": ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"],
                "w2_box1_cents": [[4567890]], "return_values": {"line1a_cents": 4567900,
                    "line8_cents": 0, "line9_cents": 4567900, "line10_cents": 0, "line11a_cents": 4567900},
                "schedule1": {"line3_cents": 0, "line5_cents": 0, "line10_cents": 0, "line26_cents": 0},
                "schedule_c_net_cents": 0, "schedule_e_pass_through_cents": 0,
                "payment_return": None, "w2_box2_cents": None, "amendment": None, "amendment_pending": False}],
            "exceptions": []}

        def envelope(value):
            return self.manifest() | {"tax_wage": {"fixture": value, "sha256": sha256(canonical(value)).hexdigest()}}

        self.write(envelope(fixture))
        self.fixture.read()
        self.assert_startup('''
from dataclasses import replace
from uuid import UUID
from jireh.financial_aid.synthetic_tax_income import FictionalTaxIncomePack, valid_income_pack
pack = settings.JIREH_SYNTHETIC_TAX_WAGE_PACK
assert type(pack) is FictionalTaxIncomePack and valid_income_pack(pack)
assert pack.tax_year == 2025 and pack.units[0].w2_box1_cents == ((4567890,),)
assert pack.application_id == UUID("55555555-5555-4555-8555-555555555555")
assert restricted_profile_configured("customer")
assert settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE is True
settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE = False
assert not restricted_profile_configured("customer")
settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE = True
settings.JIREH_SYNTHETIC_TAX_WAGE_PACK = replace(pack, tax_year=2024)
assert not restricted_profile_configured("customer")
''')
        self.assert_startup('''
assert restricted_profile_configured("operator")
assert settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE is False
assert settings.JIREH_SYNTHETIC_TAX_WAGE_PACK is None
''', surface="operator")
        cases = [envelope(fixture | {"unexpected": True}), envelope(fixture | {"tax_year": 2024}),
                 envelope(fixture | {"tax_year": True}), envelope(fixture | {"units": "invalid"}),
                 envelope(fixture | {"school_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd"}),
                 envelope(fixture | {"household_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd"}),
                 envelope(fixture | {"academic_year_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd"}),
                 envelope(fixture | {"application_id": "00000000-0000-0000-0000-000000000000"}),
                 envelope(fixture | {"units": []}), envelope(fixture | {"exceptions": [{}]}),
                 envelope(fixture | {"units": fixture["units"] * 2}), envelope(fixture | {"units": [None]})]
        for field, invalid in (("status", "UNKNOWN"), ("member_ids", []), ("w2_box1_cents", [[True]]),
                               ("w2_box1_cents", [[-1]]), ("w2_box1_cents", [[2**63]]),
                               ("amendment_pending", 1), ("return_values", {}),
                               ("schedule1", None), ("payment_return", {}), ("amendment", {})):
            cases.append(envelope(fixture | {"units": [fixture["units"][0] | {field: invalid}]}))
        bad = envelope(fixture)
        bad["tax_wage"]["sha256"] = "0" * 64
        cases.append(bad)
        for index, value in enumerate(cases):
            self.write(value)
            with self.subTest(index=index), self.assertRaises(RuntimeConfigurationError) as error:
                self.fixture.read()
            self.assertNotIn(scope[1], str(error.exception))
        for value in (self.manifest(), self.manifest() | {"tax_wage": None}):
            self.write(value)
            self.assert_startup('''
assert restricted_profile_configured("customer")
assert settings.JIREH_SYNTHETIC_TAX_WAGE_PACK is None
assert settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE is False
''')

    def test_private_contributor_review_registry_requires_exact_fictional_scopes(self):
        school, household, year = self.fixture.scope
        grant = {"grant_id": "55555555-5555-4555-8555-555555555555", "user_id": 101,
            "school_id": school, "household_id": household, "academic_year_id": year,
            "application_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "member_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "questionnaire_revision": 2,
            "expires_at": "2027-01-01T00:00:00Z"}
        self.write(self.manifest() | {"contributor_grants": [grant]})
        self.assert_startup('''
assert restricted_profile_configured("customer")
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE is True
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE is False
grant, = settings.JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS
assert grant.user_id == 101 and grant.questionnaire_revision == 2
assert grant.expires_at.isoformat() == "2027-01-01T00:00:00+00:00"
settings.JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS = ()
assert not restricted_profile_configured("customer")
''')
        self.assert_startup('''
assert restricted_profile_configured("operator")
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE is False
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE is False
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS == ()
''', surface="operator")
        self.write(self.manifest() | {"contributor_grants": [grant], "contributor_collection": True})
        self.assert_startup('''
assert restricted_profile_configured("customer")
assert settings.JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE is True
settings.JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE = False
assert not restricted_profile_configured("customer")
''')
        for invalid in ({"contributor_collection": True},
                        {"contributor_grants": [grant], "contributor_collection": 1}):
            self.write(self.manifest() | invalid)
            with self.assertRaises(RuntimeConfigurationError):
                self.fixture.read()
        for rows in ([grant, grant], [grant | {"user_id": True}], [grant | {"questionnaire_revision": 0}],
                     [grant | {"household_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"}],
                     [grant | {"expires_at": "2027-01-01T00:00:00"}]):
            self.write(self.manifest() | {"contributor_grants": rows})
            with self.assertRaises(RuntimeConfigurationError):
                self.fixture.read()


if __name__ == "__main__":
    unittest.main()
