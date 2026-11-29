"""Transaction-local permission for the existing trusted payment writer only."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from uuid import UUID

from django.conf import settings
from django.db import connections, transaction

from .fixture_worker_config import FixtureWorkerConfig, SETTINGS_MODULE
from .restricted_profiles import _CUSTOMER, _FORBIDDEN, _OPERATOR


class FixtureWorkerUnavailable(ValueError):
    def __init__(self):
        super().__init__("fictional_fixture_worker_unavailable")


@dataclass(frozen=True, slots=True)
class _PaymentPermit:
    scope: tuple[UUID, UUID, UUID]
    connection: object
    root_transaction: object


_payment_permit = ContextVar("jireh_offline_fixture_payment_permit", default=None)


def worker_requested():
    return (getattr(settings, "SETTINGS_MODULE", None) == SETTINGS_MODULE
        or bool(getattr(settings, "JIREH_FIXTURE_WORKER", False))
        or bool(os.environ.get("JIREH_FIXTURE_WORKER")))


def worker_configuration():
    config = getattr(settings, "JIREH_FIXTURE_WORKER_CONFIG", None)
    if (type(config) is not FixtureWorkerConfig
            or getattr(settings, "SETTINGS_MODULE", None) != SETTINGS_MODULE
            or getattr(settings, "JIREH_FIXTURE_WORKER", False) is not True
            or getattr(settings, "JIREH_RESTRICTED_CONFIG", None) is not None
            or getattr(settings, "ROOT_URLCONF", None) != SETTINGS_MODULE
            or getattr(settings, "WSGI_APPLICATION", None) is not None
            or getattr(settings, "ASGI_APPLICATION", None) is not None
            or getattr(settings, "MIDDLEWARE", None) != []
            or getattr(settings, "DATABASE_ROUTERS", None) != []
            or getattr(settings, "JIREH_FINANCIAL_FIXTURE_SCOPES", None) != ()
            or getattr(settings, "JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", None) is not None
            or getattr(settings, "JIREH_OPERATOR_PREPARATION_ACCEPTANCE", False) is not False
            or any(getattr(settings, name, False) is not False for name in (*_CUSTOMER, *_OPERATOR, *_FORBIDDEN))):
        raise FixtureWorkerUnavailable()
    return config


def _scope(value):
    return (type(value) is tuple and len(value) == 3
        and all(type(item) is UUID and item.int for item in value))


@contextmanager
def worker_transaction(scope, *, operation):
    """Audit the real login, then bind one explicit operation to this transaction."""
    from .fixture_worker_audit import audit_fixture_worker

    config = worker_configuration()
    if operation not in ("intake", "payment") or not _scope(scope) or scope not in config.scopes:
        raise FixtureWorkerUnavailable()
    connection = connections["default"]
    if (connection.vendor != "postgresql" or connection.alias != "default"
            or connection.in_atomic_block or _payment_permit.get() is not None):
        raise FixtureWorkerUnavailable()
    with transaction.atomic(using="default"):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL search_path = pg_catalog, public, pg_temp")
        result = audit_fixture_worker(connection, config=config)
        if not result.worker_boundary_pass:
            raise FixtureWorkerUnavailable()
        permit = _PaymentPermit(scope, connection, connection.atomic_blocks[0]) if operation == "payment" else None
        token = _payment_permit.set(permit)
        try:
            yield
        finally:
            _payment_permit.reset(token)


def payment_event_scope_allowed(school_id, household_id, academic_year_id):
    """Permit only the writer/model hook; ordinary financial admission is unchanged."""
    if not worker_requested():
        from .customer_financial_policy import financial_scope_allowed

        return (getattr(settings, "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE", False) is True
            and financial_scope_allowed(school_id, household_id, academic_year_id))
    try:
        config = worker_configuration()
        scope = (school_id, household_id, academic_year_id)
        permit = _payment_permit.get()
        connection = connections["default"]
        return (type(permit) is _PaymentPermit and _scope(scope) and scope in config.scopes
            and permit.scope == scope and permit.connection is connection
            and connection.vendor == "postgresql" and connection.alias == "default"
            and connection.in_atomic_block is True and bool(connection.atomic_blocks)
            and permit.root_transaction is connection.atomic_blocks[0])
    except (FixtureWorkerUnavailable, AttributeError, TypeError):
        return False
