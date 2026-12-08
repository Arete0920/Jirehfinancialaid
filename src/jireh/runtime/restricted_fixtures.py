"""Bounded external fictional fixtures, frozen before Django model imports."""
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import re
import stat
from types import UnionType
from typing import get_args, get_origin
from uuid import UUID

from .config import RuntimeConfigurationError


MANIFEST_SCHEMA = "jireh-restricted-fixtures-v1"
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_FIXTURE_BYTES = 262144
MAX_FIXTURES = 100
# Acceptance-only ceiling, matching the existing scanner and storage defaults.
MAX_SUPPORTING_DOCUMENT_BYTES = 10 * 1024 * 1024
SUPPORTING_DOCUMENT_CATEGORY = "FICTIONAL_SUPPORTING"
_ERROR = "JIREH_RESTRICTED_FIXTURES_FILE requires a valid private scoped fictional fixture manifest"


def _invalid():
    raise RuntimeConfigurationError(_ERROR)


def _object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            _invalid()
        result[name] = value
    return result


def _constant(value):
    _invalid()


def _exact(value, names):
    if type(value) is not dict or set(value) != set(names):
        _invalid()


def _identifier(value):
    if type(value) is not str:
        _invalid()
    identifier = UUID(value)
    if not identifier.int or str(identifier) != value:
        _invalid()
    return identifier


def _scope(value, scopes):
    result = tuple(_identifier(value[name]) for name in ("school_id", "household_id", "academic_year_id"))
    if result not in scopes:
        _invalid()
    return result


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _saved_need(value, scopes):
    if value is None:
        return None
    _exact(value, ("school_id", "academic_year_id", "household_id", "grades", "enrollment_plan_id"))
    school, household, year = _scope(value, scopes)
    grades = value["grades"]
    if type(grades) is not list or not 1 <= len(grades) <= 2:
        _invalid()
    parsed = []
    for row in grades:
        if (type(row) is not list or len(row) != 2 or type(row[1]) is not str or not row[1].strip()):
            _invalid()
        parsed.append((_identifier(row[0]), row[1]))
    if len({row[0] for row in parsed}) != len(parsed):
        _invalid()
    plan = None if value["enrollment_plan_id"] is None else _identifier(value["enrollment_plan_id"])
    return school, year, household, tuple(parsed), plan


def _tax_value(value, annotation):
    """Decode only the trusted tax dataclass schema, without coercing inputs."""
    if annotation is UUID:
        return _identifier(value)
    if annotation in (int, str, bool):
        if type(value) is not annotation:
            _invalid()
        return value
    origin = get_origin(annotation)
    if origin is tuple:
        item, repeat = get_args(annotation)
        if repeat is not Ellipsis or type(value) is not list:
            _invalid()
        return tuple(_tax_value(row, item) for row in value)
    if origin is UnionType:
        item, absent = get_args(annotation)
        if absent is not type(None):
            _invalid()
        return None if value is None else _tax_value(value, item)
    if not is_dataclass(annotation):
        _invalid()
    members = fields(annotation)
    _exact(value, tuple(member.name for member in members))
    return annotation(**{member.name: _tax_value(value[member.name], member.type) for member in members})


def _tax_pack(row, scopes):
    if row is None:
        return None
    # The tax-income value module is model-free: validate before Django startup.
    from jireh.financial_aid.synthetic_tax_income import FictionalTaxIncomePack, valid_income_pack

    _exact(row, ("fixture", "sha256"))
    fixture = row["fixture"]
    if type(fixture) is not dict:
        _invalid()
    _scope(fixture, scopes)
    encoded = _canonical(fixture)
    digest = row["sha256"]
    if (len(encoded) > MAX_FIXTURE_BYTES or type(digest) is not str
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or not compare_digest(sha256(encoded).hexdigest(), digest)):
        _invalid()
    pack = _tax_value(fixture, FictionalTaxIncomePack)
    if not valid_income_pack(pack):
        _invalid()
    return pack


def _contributor_grants(rows, scopes):
    if type(rows) is not list or len(rows) > MAX_FIXTURES:
        _invalid()
    names = ("grant_id", "user_id", "school_id", "household_id", "academic_year_id",
             "application_id", "member_id", "questionnaire_revision", "expires_at")
    grants = []
    for row in rows:
        _exact(row, names)
        school, household, year = _scope(row, scopes)
        user, revision = row["user_id"], row["questionnaire_revision"]
        expires = row["expires_at"]
        if (type(user) is not int or not 0 < user < 2**31 or type(revision) is not int
                or not 0 < revision < 2**31 or type(expires) is not str
                or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", expires) is None):
            _invalid()
        grants.append((_identifier(row["grant_id"]), user, school, household, year,
            _identifier(row["application_id"]), _identifier(row["member_id"]), revision,
            datetime.fromisoformat(expires).astimezone(timezone.utc)))
    if (len({grant[0] for grant in grants}) != len(grants)
            or len({(grant[5], grant[6]) for grant in grants}) != len(grants)
            or len({(grant[5], grant[1]) for grant in grants}) != len(grants)):
        _invalid()
    return tuple(grants)


def _supporting_documents(rows, scopes):
    """Private, application-bound exact byte authorizations; never client supplied."""
    if type(rows) is not list or len(rows) > MAX_FIXTURES:
        _invalid()
    parsed = []
    for row in rows:
        _exact(row, ("school_id", "household_id", "academic_year_id", "application_id", "sha256", "byte_count"))
        scope = _scope(row, scopes)
        digest, size = row["sha256"], row["byte_count"]
        if (type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or type(size) is not int or not 1 <= size <= MAX_SUPPORTING_DOCUMENT_BYTES):
            _invalid()
        parsed.append((*scope, _identifier(row["application_id"]), digest, size))
    if len({row[:5] for row in parsed}) != len(parsed):
        _invalid()
    return tuple(parsed)


@lru_cache(maxsize=4)
def _supporting_registry(raw, scopes):
    value, _, _, _ = _manifest(raw, scopes)
    return _supporting_documents(value.get("supporting_documents", []), scopes)


def supporting_document_authorizations(application):
    """Return exact digest/size pairs for an admitted restricted application only."""
    from django.conf import settings
    from .restricted_admission import restricted_profile_available, restricted_profile_requested
    from .restricted_config import RestrictedRuntimeConfig

    config = getattr(settings, "JIREH_RESTRICTED_CONFIG", None)
    if (not restricted_profile_requested() or type(config) is not RestrictedRuntimeConfig
            or config.surface != "customer" or not restricted_profile_available("customer")):
        return ()
    scope = (application.school_id, application.household_id,
             application.academic_year_id, application.pk)
    if config.durable_scope:
        from jireh.financial_aid.models import SyntheticSupportingDocumentAdmission
        from .customer_financial_policy import live_durable_scope_records

        if config.fixture_manifest is not None or config.fixture_scopes:
            return ()
        admissions = live_durable_scope_records().filter(
            school_id=scope[0], household_id=scope[1], academic_year_id=scope[2])
        records = tuple(SyntheticSupportingDocumentAdmission.objects.filter(
            application_id=scope[3], application__school_id=scope[0],
            application__household_id=scope[1], application__academic_year_id=scope[2],
            scope_id__in=admissions.values("pk"), revoked_at__isnull=True,
        ).order_by("sha256").values_list("sha256", "byte_count")[:MAX_FIXTURES + 1])
        return records if len(records) <= MAX_FIXTURES else ()
    if not config.fixture_manifest:
        return ()
    return tuple(row[4:] for row in _supporting_registry(config.fixture_manifest, config.fixture_scopes)
                 if row[:4] == scope)


def supporting_document_matches(data, authorizations):
    return (bool(authorizations) and type(data) is bytes
            and (sha256(data).hexdigest(), len(data)) in authorizations)


def _manifest(raw, scopes):
    try:
        if type(raw) is not bytes or not 0 < len(raw) <= MAX_MANIFEST_BYTES:
            _invalid()
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
        names = ("schema", "submitted_aid", "saved_need", "legacy_income_review")
        if type(value) is dict:
            names += tuple(name for name in ("tax_wage", "contributor_grants", "contributor_collection", "geographic_awards", "detailed_corrections", "supporting_documents") if name in value)
        _exact(value, names)
        if (value["schema"] != MANIFEST_SCHEMA or type(value["submitted_aid"]) is not list
                or len(value["submitted_aid"]) > MAX_FIXTURES
                or type(value["legacy_income_review"]) is not bool):
            _invalid()
        saved = _saved_need(value["saved_need"], scopes)
        if value["legacy_income_review"] and saved is None:
            _invalid()
        identifiers = set()
        for row in value["submitted_aid"]:
            _exact(row, ("fixture", "sha256"))
            fixture = row["fixture"]
            if type(fixture) is not dict:
                _invalid()
            _scope(fixture, scopes)
            identifier = _identifier(fixture["fixture_id"])
            if identifier in identifiers:
                _invalid()
            identifiers.add(identifier)
            encoded = _canonical(fixture)
            if (len(encoded) > MAX_FIXTURE_BYTES or type(row["sha256"]) is not str
                    or re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is None
                    or not compare_digest(sha256(encoded).hexdigest(), row["sha256"])):
                _invalid()
        _supporting_documents(value.get("supporting_documents", []), scopes)
        grants = _contributor_grants(value.get("contributor_grants", []), scopes)
        collection = value.get("contributor_collection", False)
        if type(collection) is not bool or (collection and not grants):
            _invalid()
        tax_pack = _tax_pack(value.get("tax_wage"), scopes)
        awards = value.get("geographic_awards", False)
        if type(awards) is not bool or (awards and (tax_pack is None or not value["submitted_aid"])):
            _invalid()
        if type(value.get("detailed_corrections", False)) is not bool:
            _invalid()
        return value, saved, tax_pack, grants
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, UnicodeError):
        raise RuntimeConfigurationError(_ERROR) from None


def read_fixture_manifest(path: Path, *, scopes):
    """Read once; later file replacement cannot change a running process."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600)
                    or not 0 < metadata.st_size <= MAX_MANIFEST_BYTES):
                _invalid()
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        _manifest(raw, scopes)
        return raw
    except OSError:
        raise RuntimeConfigurationError(_ERROR) from None


def _validate_fixture(fixture):
    """Validate structure only; saved policy, evidence and authority stay service-owned."""
    from jireh.financial_aid.submitted_aid_policy import BUCKETS, digest_value, instant, integer, uuid_string, version

    for name in ("fixture_revision", "source_version", "context_source_revision", "context_verified_by_user_id", "adults"):
        integer(getattr(fixture, name), 1)
    integer(fixture.children)
    if (not fixture.authorized_member_ids
            or len(set(fixture.authorized_member_ids)) != len(fixture.authorized_member_ids)):
        _invalid()
    for member in fixture.authorized_member_ids:
        uuid_string(member)
    if instant(fixture.context_observed_at) > instant(fixture.context_verified_at):
        _invalid()
    if (not 1 <= len(fixture.students) <= fixture.children
            or len({row.selection_id for row in fixture.students}) != len(fixture.students)):
        _invalid()
    for student in fixture.students:
        if type(student.grade_band_code) is not str or not student.grade_band_code.strip():
            _invalid()
        integer(student.allocated_sibling_discount_cents)
        integer(student.allocated_need_cents)
        if len(student.buckets) != len(BUCKETS) or {row.bucket for row in student.buckets} != set(BUCKETS):
            _invalid()
        for row in student.buckets:
            version(row.criterion_version)
            if row.state not in ("ready", "missing", "unverified", "ineligible") or len(set(row.document_ids)) != len(row.document_ids):
                _invalid()
            if row.state == "missing":
                if row.document_ids or any(getattr(row, name) is not None for name in (
                        "source_id", "source_revision", "source_sha256", "bound_submission_version", "observed_at",
                        "verified_at", "verified_by_user_id", "basis_cents")):
                    _invalid()
                continue
            if row.source_id is None:
                _invalid()
            integer(row.source_revision, 1)
            digest_value(row.source_sha256)
            integer(row.bound_submission_version, 1, fixture.source_version)
            observed = instant(row.observed_at)
            if row.state == "unverified":
                if any(item is not None for item in (row.verified_at, row.verified_by_user_id, row.basis_cents)):
                    _invalid()
            else:
                if observed > instant(row.verified_at):
                    _invalid()
                integer(row.verified_by_user_id, 1)
                if row.state == "ineligible" or row.bucket == "need":
                    if row.basis_cents is not None:
                        _invalid()
                else:
                    integer(row.basis_cents)
    geography = fixture.geography
    if (type(geography.county_fips) is not str or re.fullmatch(r"[0-9]{5}", geography.county_fips) is None
            or type(geography.address_verified) is not bool):
        _invalid()
    if geography.hud_geography_code is not None and (type(geography.hud_geography_code) is not str
            or re.fullmatch(r"[0-9]{10}", geography.hud_geography_code) is None
            or not geography.hud_geography_code.startswith(geography.county_fips)):
        _invalid()
    integer(fixture.crosswalk.hud_fiscal_year, 1, 9999)
    if not fixture.crosswalk.rows or len({row.geography_code for row in fixture.crosswalk.rows}) != len(fixture.crosswalk.rows):
        _invalid()
    for row in fixture.crosswalk.rows:
        if type(row.geography_code) is not str or re.fullmatch(r"[0-9]{10}", row.geography_code) is None:
            _invalid()
        version(row.area_code)
    table = fixture.allowance_table
    version(table.dataset_version)
    integer(table.dataset_year, 1, 9999)
    if not table.allowances or len({(row.region_code, row.adults, row.children) for row in table.allowances}) != len(table.allowances):
        _invalid()
    for row in table.allowances:
        version(row.region_code)
        integer(row.adults, 1)
        integer(row.children)
        integer(row.annual_cents)


@dataclass(frozen=True, slots=True)
class _LoadedFixtures:
    submitted_aid: tuple
    saved_need: object
    legacy_income_review: bool
    tax_wage_pack: object
    contributor_grants: tuple
    contributor_collection: bool
    geographic_awards: bool
    detailed_corrections: bool


@lru_cache(maxsize=4)
def _typed_manifest(raw, scopes):
    # This function is called only after Django has imported every model.
    from jireh.financial_aid.submitted_aid_policy import fixture_digest, fixture_from_json
    from jireh.schools.saved_need_workspace import SavedNeedFixture
    from .customer_contributor_sessions import ContributorFixtureGrant

    value, saved, tax_pack, contributor_grants = _manifest(raw, scopes)
    try:
        fixtures = []
        for row in value["submitted_aid"]:
            fixture = fixture_from_json(row["fixture"])
            _validate_fixture(fixture)
            if not compare_digest(fixture_digest(fixture), row["sha256"]):
                _invalid()
            fixtures.append(fixture)
        return _LoadedFixtures(tuple(fixtures), None if saved is None else SavedNeedFixture(*saved),
                               value["legacy_income_review"], tax_pack,
                               tuple(ContributorFixtureGrant(*grant) for grant in contributor_grants),
                               value.get("contributor_collection", False), value.get("geographic_awards", False),
                               value.get("detailed_corrections", False))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, UnicodeError):
        raise RuntimeConfigurationError(_ERROR) from None


def fixture_settings(config):
    from django.apps import apps

    if not apps.models_ready:
        raise RuntimeConfigurationError("Restricted typed fixtures require loaded Django models")
    if config.durable_scope:
        if config.fixture_scopes or config.fixture_manifest is not None:
            raise RuntimeConfigurationError("Durable customer mode cannot load startup fixtures")
        loaded = _LoadedFixtures((), None, False, None, (), False, False, False)
    else:
        loaded = _typed_manifest(config.fixture_manifest, config.fixture_scopes)
    # Always return a fresh registry: mutating live settings cannot alter the
    # immutable expected profile retained by the configuration guard.
    return {
        "JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES": {fixture.fixture_id: fixture for fixture in loaded.submitted_aid},
        "JIREH_SAVED_NEED_FIXTURE": loaded.saved_need,
        "JIREH_RESTRICTED_LEGACY_INCOME_REVIEW": loaded.legacy_income_review,
        "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": loaded.tax_wage_pack is not None,
        "JIREH_SYNTHETIC_TAX_WAGE_PACK": loaded.tax_wage_pack,
        "JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE": bool(loaded.contributor_grants),
        "JIREH_SYNTHETIC_CONTRIBUTOR_GRANTS": loaded.contributor_grants,
        "JIREH_SYNTHETIC_CONTRIBUTOR_COLLECTION_ACCEPTANCE": loaded.contributor_collection,
        "JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE": loaded.geographic_awards,
        "JIREH_SYNTHETIC_DETAILED_CORRECTION_ACCEPTANCE": loaded.detailed_corrections,
    }


def install_restricted_fixtures():
    from django.conf import settings
    from .restricted_config import RestrictedRuntimeConfig

    config = getattr(settings, "JIREH_RESTRICTED_CONFIG", None)
    if type(config) is RestrictedRuntimeConfig and config.surface == "customer":
        for name, value in fixture_settings(config).items():
            setattr(settings, name, value)
