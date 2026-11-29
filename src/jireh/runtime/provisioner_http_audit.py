"""Mandatory HTTP check of the separately installed offline proof boundary."""
from django.db import DatabaseError

from .fixture_worker_config import role_identifier
from .provisioner_audit import (
    ProvisionerBoundary, _PRIVATE_SQL, private_acl_reasons, source_reasons,
)
from .restricted_sql.provisioning import manifest
from .restricted_sql.provisioning.challenge_guard import SIGNATURE as CHALLENGE_GUARD
from .restricted_sql.provisioning.grants import inventory
from .restricted_transition_audit import _ROUTINE_SQL, _TRIGGER_SQL, _json_rows


def audit_http_provisioner_boundary(connection, *, config, provisioner_role):
    """No absent-role mode. The caller also runs the general HTTP role audit."""
    if connection.vendor != "postgresql" or connection.alias != "default":
        return ProvisionerBoundary(("provisioner_http_default_postgresql_required",))
    try:
        role_identifier(provisioner_role)
        roles = (provisioner_role, config.runtime.db_user, config.migration_role, config.journal_role)
        if config.surface not in ("customer", "operator") or len(set(roles)) != 4:
            raise ValueError()
        for role in roles:
            role_identifier(role)
        source = manifest(provisioner_role=provisioner_role)
        pins = {signature: pin.copy() for signature, pin in source["routines"].items()}
        for signature in source["operation_signatures"]:
            pins[signature].update(runtime_execute=False, runtime_granted=False)
        bindings = source["triggers"]
        tables = sorted(inventory())
        with connection.cursor() as cursor:
            cursor.execute(_ROUTINE_SQL, (list(pins),))
            found = _json_rows(cursor.fetchall(), "signature")
            cursor.execute(_TRIGGER_SQL, (tables,))
            triggers = _json_rows(cursor.fetchall(), ("table", "name"))
            cursor.execute(_PRIVATE_SQL, ([*source["operation_signatures"], CHALLENGE_GUARD],))
            private = _json_rows(cursor.fetchall(), "signature")
        reasons = source_reasons(found, triggers, pins=pins, bindings=bindings, config=config)
        reasons.extend(private_acl_reasons(private, source=source, provisioner_role=provisioner_role,
                                          journal_role=config.journal_role))
        return ProvisionerBoundary(tuple(dict.fromkeys(reasons)))
    except DatabaseError:
        return ProvisionerBoundary(("provisioner_http_catalog_query_failed",))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return ProvisionerBoundary(("provisioner_http_manifest_or_catalog_invalid",))
