"""Separate source-derived provisioning installer and pins; never live seeding."""
from hashlib import sha256
from importlib.resources import files
import json

from .. import definition, manifest as transition_manifest
from ...fixture_worker_config import role_identifier
from .challenge_guard import TRIGGER, routine as challenge_guard
from .operations import OPERATIONS


def manifest(*, provisioner_role):
    role_identifier(provisioner_role)
    captured = json.loads(files(__package__).joinpath("guard_sources.json").read_text(encoding="utf-8"))
    result = {}
    bindings = []
    for row in captured["guards"]:
        signature = "public." + row["name"] + "()"
        result[signature] = dict(source_sha256=sha256(row["body"].encode("utf-8")).hexdigest(),
            owner_role=row["owner_role"], search_path=row["search_path"], public_execute=row["public_execute"],
            runtime_execute=True, runtime_granted=False, language="plpgsql", security_definer=False,
            argument_names=[], result_type="trigger", volatility="v", set_returning=False,
            source_file=row["source_file"], source_file_sha256=row["source_file_sha256"])
        bindings.append(row["trigger"])
    # This one guard was already hardened by the reviewed HTTP installer. Reuse
    # its exact bundled source, without changing the HTTP manifest or guard.
    existing = transition_manifest()
    setup = "public.jireh_setup_intent_immutable()"
    result[setup] = existing["routines"][setup] | dict(owner_role="journal", public_execute=False,
        runtime_execute=False, runtime_granted=False)
    bindings.extend(row for row in existing["triggers"] if row["routine_signature"] == setup)
    for routine in OPERATIONS:
        result[routine.signature] = dict(source_sha256=sha256(routine.body.encode("utf-8")).hexdigest(),
            owner_role="journal", search_path=["pg_catalog", "public", "pg_temp"], public_execute=False,
            runtime_execute=True, runtime_granted=True, language="plpgsql", security_definer=True,
            argument_names=[name for name, _ in routine.arguments], result_type="uuid", volatility="v",
            set_returning=False, source_file="operations.py")
    guard = challenge_guard(provisioner_role=provisioner_role)
    result[guard.signature] = dict(source_sha256=sha256(guard.body.encode("utf-8")).hexdigest(),
        owner_role="journal", search_path=["pg_catalog", "public", "pg_temp"], public_execute=False,
        runtime_execute=False, runtime_granted=False, language="plpgsql", security_definer=True,
        argument_names=[], result_type="trigger", volatility="v", set_returning=False,
        source_file="challenge_guard.py", role_binding=provisioner_role)
    bindings.append(TRIGGER.copy())
    return dict(version="jireh-offline-provisioning-v1", routines=result, triggers=bindings,
                operation_signatures=[routine.signature for routine in OPERATIONS])


def installation_statements(*, provisioner_role, migration_role, journal_role, customer_role, operator_role, fixture_role):
    """Two operation functions and one guard; original immutable guards stay."""
    roles = (provisioner_role, migration_role, journal_role, customer_role, operator_role, fixture_role)
    for role in roles:
        role_identifier(role)
    if len(set(roles)) != 6:
        raise ValueError("Provisioning and existing roles must differ")
    statements = []
    recipients = ", ".join(("PUBLIC", *(f'"{role}"' for role in (provisioner_role, customer_role, operator_role, fixture_role))))
    for routine in OPERATIONS:
        statements.extend((definition(routine),
            f'ALTER FUNCTION {routine.signature} OWNER TO "{journal_role}";',
            f"REVOKE ALL PRIVILEGES ON FUNCTION {routine.signature} FROM {recipients};",
            f'GRANT EXECUTE ON FUNCTION {routine.signature} TO "{provisioner_role}";'))
    guard = challenge_guard(provisioner_role=provisioner_role)
    statements.extend((definition(guard),
        f'ALTER FUNCTION {guard.signature} OWNER TO "{journal_role}";',
        f"REVOKE ALL PRIVILEGES ON FUNCTION {guard.signature} FROM {recipients};",
        f'DROP TRIGGER IF EXISTS {TRIGGER["name"]} ON public.{TRIGGER["table"]};',
        f'CREATE TRIGGER {TRIGGER["name"]} BEFORE UPDATE ON public.{TRIGGER["table"]} '
        f'FOR EACH ROW EXECUTE FUNCTION {guard.signature};'))
    return tuple(statements)
