"""One fail-closed admission boundary for both persistent fictional profiles.

Configuration alone never grants access. Each admission checks the actual
default database login against the source-pinned transition and ACL contract.
There is no environment switch or pluggable success callback.
"""
from dataclasses import dataclass
import os

from django.conf import settings
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers

from .restricted_config import DURABLE_CUSTOMER_MODE, FIXTURE_MODE, RestrictedRuntimeConfig, SETTINGS_MODULES
from .restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX
from .restricted_profiles import profile_settings


@dataclass(frozen=True, slots=True)
class RestrictedReadiness:
    blocking_reasons: tuple[str, ...]

    @property
    def ready(self):
        return not self.blocking_reasons


def restricted_profile_requested():
    """Prevent adapters from falling back to disposable stores on bad config."""
    return (bool(os.environ.get("JIREH_RESTRICTED_ACCEPTANCE"))
            or os.environ.get("DJANGO_SETTINGS_MODULE") in SETTINGS_MODULES.values()
            or getattr(settings, "SETTINGS_MODULE", None) in SETTINGS_MODULES.values())


def restricted_profile_configured(surface):
    """Validate the exact loaded profile, not just a flag or claimed database name."""
    config = getattr(settings, "JIREH_RESTRICTED_CONFIG", None)
    module = SETTINGS_MODULES.get(surface)
    if (type(config) is not RestrictedRuntimeConfig or config.surface != surface
            or module is None or os.environ.get("DJANGO_SETTINGS_MODULE") != module
            or settings.SETTINGS_MODULE != module
            or os.environ.get("JIREH_ENABLE_RUNTIME") != "1"
            or type(config.durable_scope) is not bool
            or (config.durable_scope and (surface != "customer" or config.fixture_scopes
                or config.fixture_manifest is not None
                or any(name in os.environ for name in (
                    "JIREH_RESTRICTED_FIXTURE_SCOPES", "JIREH_RESTRICTED_FIXTURES_FILE"))))
            or config.durable_scope != config.runtime.db_user.startswith(DURABLE_CUSTOMER_ROLE_PREFIX)
            or os.environ.get("JIREH_RESTRICTED_ACCEPTANCE") != (
                DURABLE_CUSTOMER_MODE if config.durable_scope else FIXTURE_MODE)
            or any(os.environ.get(name) for name in (
                "JIREH_POSTGRES_CI_ONLY", "JIREH_POSTGRES_CI_PASSWORD",
                "JIREH_LOCAL_DEMO_ONLY", "JIREH_LOCAL_DEMO_DB"))):
        return False
    if (settings.DEBUG is not False or settings.ALLOWED_HOSTS != [config.rp_id]
            or settings.SECRET_KEY != config.runtime.secret_key or settings.SECRET_KEY_FALLBACKS
            or any(getattr(settings, name, False) is not True for name in (
                "SESSION_COOKIE_SECURE", "SESSION_COOKIE_HTTPONLY", "SESSION_EXPIRE_AT_BROWSER_CLOSE",
                "CSRF_COOKIE_SECURE", "CSRF_COOKIE_HTTPONLY", "SECURE_SSL_REDIRECT"))
            or settings.SESSION_COOKIE_SAMESITE != "Lax" or settings.CSRF_COOKIE_SAMESITE != "Lax"
            or any(getattr(settings, name, None) != value for name, value in profile_settings(config).items())):
        return False
    if tuple(settings.DATABASES) != ("default",):
        return False
    database = settings.DATABASES["default"]
    required = {
        "ENGINE": "django.db.backends.postgresql", "NAME": config.runtime.db_name,
        "USER": config.runtime.db_user, "PASSWORD": config.runtime.db_password,
        "HOST": config.runtime.db_host, "PORT": str(config.runtime.db_port),
        "CONN_MAX_AGE": 0,
        "OPTIONS": {"sslmode": "verify-full", "sslrootcert": config.runtime.db_sslrootcert},
    }
    return all(database.get(name) == value for name, value in required.items())


def protected_transition_readiness(*, config):
    """Read the current connection's catalog against the bundled source pins."""
    from django.db import connection
    from . import restricted_sql
    from .restricted_transition_audit import audit_restricted_transition_boundary
    from .provisioner_http_audit import audit_http_provisioner_boundary

    try:
        result = audit_restricted_transition_boundary(
            connection, config=config, expected_routines=restricted_sql.routine_pins(),
            expected_operations=restricted_sql.expected_operations(),
            expected_guards=restricted_sql.expected_guards(),
            expected_triggers=restricted_sql.expected_triggers(),
        )
        if not result.blocking_reasons:
            result = audit_http_provisioner_boundary(connection, config=config,
                provisioner_role=getattr(config, "provisioner_role", None))
    except (OSError, ValueError, KeyError, TypeError):
        return RestrictedReadiness(("reviewed_transition_manifest_missing_or_invalid",))
    return RestrictedReadiness(result.blocking_reasons)


def _access_readiness(surface):
    if not restricted_profile_configured(surface):
        return RestrictedReadiness(("restricted_configuration_invalid",))
    return protected_transition_readiness(config=settings.JIREH_RESTRICTED_CONFIG)


def restricted_profile_available(surface):
    return _access_readiness(surface).ready


def restricted_readiness(surface):
    access = _access_readiness(surface)
    if not access.ready or surface != "customer":
        return access
    from django.db import DatabaseError
    from .restricted_storage import check_customer_dependencies

    try:
        check_customer_dependencies(settings.JIREH_RESTRICTED_CONFIG)
    except (DatabaseError, OSError, ValueError):
        return RestrictedReadiness(("customer_dependencies_unavailable",))
    return access


def unavailable_response():
    response = JsonResponse({"status": "unavailable"}, status=503)
    add_never_cache_headers(response)
    return response


class RestrictedAdmissionMiddleware:
    """Run before session/authentication middleware or any financial handler."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        config = getattr(settings, "JIREH_RESTRICTED_CONFIG", None)
        if type(config) is not RestrictedRuntimeConfig or not restricted_profile_configured(config.surface):
            return unavailable_response()
        if (not request.is_secure() or request.get_host() != config.rp_id
                or getattr(request, "urlconf", settings.ROOT_URLCONF) != settings.ROOT_URLCONF):
            return JsonResponse({"status": "unavailable"}, status=400)
        origin = request.headers.get("Origin")
        if origin is not None and origin != config.origin:
            return JsonResponse({"status": "unavailable"}, status=403)
        if request.path not in ("/healthz/", "/readyz/") and not restricted_profile_available(config.surface):
            return unavailable_response()
        return self.get_response(request)
