"""Explicit in-memory/CI fixture scope; never a live financial-intake profile."""
import os
from uuid import UUID

from django.conf import settings
from django.db import connection
from django.db.models import Q

FINANCIAL_URLCONF = "jireh.runtime.customer_financial_portal_urls"
FINANCIAL_FLAGS = (
    "JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE",
    "JIREH_SYNTHETIC_DOCUMENTS_ONLY",
    "JIREH_SYNTHETIC_APPLICATION_REVIEW",
)
_TEST_SETTINGS = frozenset({"jireh.schools.test_settings", "jireh.schools.postgres_test_settings"})


def _disposable_database():
    database = connection.settings_dict
    name = str(database.get("NAME", ""))
    if connection.vendor == "sqlite":
        return name in (":memory:", "file:memorydb_default?mode=memory&cache=shared")
    return (
        connection.vendor == "postgresql"
        and os.environ.get("JIREH_POSTGRES_CI_ONLY") == "1"
        and database.get("HOST") == "127.0.0.1"
        and database.get("USER") == "jireh_ci"
        and name == "test_jireh_ci"
    )


def financial_profile_available():
    from .restricted_admission import restricted_profile_available, restricted_profile_requested

    if restricted_profile_requested():
        return restricted_profile_available("customer")
    startup = os.environ.get("DJANGO_SETTINGS_MODULE")
    scopes = getattr(settings, "JIREH_FINANCIAL_FIXTURE_SCOPES", ())
    key = getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None)
    return (
        startup in _TEST_SETTINGS
        and getattr(settings, "SETTINGS_MODULE", None) in (None, startup)
        and settings.ROOT_URLCONF == FINANCIAL_URLCONF
        and getattr(settings, "JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE", False) is True
        and getattr(settings, "JIREH_CUSTOMER_PORTAL_ACCEPTANCE", False) is True
        and getattr(settings, "JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE", False) is False
        and getattr(settings, "JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE", False) is False
        and getattr(settings, "JIREH_SYNTHETIC_SUBMISSION_ONLY", False) is False
        and all(getattr(settings, flag, False) is True for flag in FINANCIAL_FLAGS)
        and type(key) is bytes and len(key) == 32
        and type(scopes) is tuple and 0 < len(scopes) <= 100
        and all(type(scope) is tuple and len(scope) == 3
                and all(type(identifier) is UUID and identifier.int != 0 for identifier in scope)
                for scope in scopes)
        and _disposable_database()
    )


def _valid_identity(identifier):
    return type(identifier) is UUID and identifier.int != 0


def _active_scope_records(school_id, scopes):
    """Resolve admitted identities together, not independently across tenants.

    This is a read-only admission prerequisite, not an actor grant or an
    intake-window check. Callers still enforce active grants, signed sessions,
    consent and operation-specific authority. Historical years remain readable.
    """
    from jireh.schools.models import Household

    if not scopes:
        return False
    # The existing config contract bounds this disjunction to 100 triples.
    conditions = Q()
    for _, household_id, academic_year_id in scopes:
        conditions |= Q(pk=household_id, school__academic_years__pk=academic_year_id)
    return Household.objects.for_school(school_id).filter(
        conditions, is_active=True, school__is_active=True,
    ).exists()


def durable_financial_scope_allowed(school_id, household_id, academic_year_id):
    """Read the independent synthetic scope receipt without activating a profile.

    This prerequisite is not a session, actor, intake-window or payment grant.
    The existing fixture-only admission path deliberately does not call it.
    """
    from jireh.schools.models import SyntheticFinancialScopeAdmission

    if not all(_valid_identity(identifier) for identifier in (school_id, household_id, academic_year_id)):
        return False
    return SyntheticFinancialScopeAdmission.objects.filter(
        school_id=school_id, household_id=household_id, academic_year_id=academic_year_id,
        revoked_at__isnull=True, school__is_active=True, household__is_active=True,
        household__school_id=school_id, academic_year__school_id=school_id,
    ).exists()


def financial_scope_allowed(school_id, household_id, academic_year_id):
    scope = (school_id, household_id, academic_year_id)
    if not all(_valid_identity(identifier) for identifier in scope) or not financial_profile_available():
        return False
    # The fictional profile must still require explicit startup authorization.
    if scope not in settings.JIREH_FINANCIAL_FIXTURE_SCOPES:
        return False
    return _active_scope_records(school_id, (scope,))


def financial_school_allowed(school_id, academic_year_id=None):
    """School/year admission through the same durable identity boundary."""
    if (not _valid_identity(school_id)
            or (academic_year_id is not None and not _valid_identity(academic_year_id))
            or not financial_profile_available()):
        return False
    scopes = tuple(scope for scope in settings.JIREH_FINANCIAL_FIXTURE_SCOPES
                   if scope[0] == school_id and (academic_year_id is None or scope[2] == academic_year_id))
    return _active_scope_records(school_id, scopes)
