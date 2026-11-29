"""Exact separate provisioner ACLs and additive private-owner capabilities."""
from dataclasses import asdict, dataclass

from ...fixture_worker_config import role_identifier
from ..role_grants import _quote, _schema


@dataclass(frozen=True, slots=True)
class Grant:
    select: tuple[str, ...]
    insert: tuple[str, ...] = ()
    update: tuple[str, ...] = ()


def _grant(read, *, insert=False, update=""):
    columns = tuple(read.split())
    return Grant(columns, columns if insert else (), tuple(update.split()))


PROVISIONER = {
    "auth_user": _grant("id password last_login is_superuser username first_name last_name email is_staff is_active date_joined",
        update="last_login"),  # Existing _operator_locked requires a row-lock column; no authority mutation.
    "schools_school": _grant("id created_at updated_at code name timezone is_active"),
    "schools_schoolsetupintent": _grant("id created_at updated_at proposed_by_id idempotency_key candidate_digest", update="id"),
    "schools_schoolpreparationevent": _grant("id created_at updated_at intent_id actor_id request_key sequence attempt action reason"),
    "schools_operatorwebauthncredential": _grant(
        "id created_at updated_at operator_id credential_id_digest credential_data rp_id origin enrollment_verified_at sign_count revoked_at",
        update="sign_count updated_at"),
    "schools_operatorwebauthnchallenge": _grant(
        "id created_at updated_at operator_id rp_id origin credential_id_digest challenge expires_at closed_at verified_at",
        insert=True, update="closed_at verified_at updated_at"),
    "schools_operatorwebauthnactionintent": _grant(
        "id created_at updated_at operator_id challenge_id action payload_digest expires_at consumed_at", update="updated_at"),
    "schools_syntheticschoolprovisioningreceipt": _grant(
        "id created_at updated_at setup_id preparation_id school_id proposal_proof_id approval_proof_id reference_digest"),
}

# This NOLOGIN owner already serves reviewed transitions. Add only capabilities
# required by these two functions; never clear or widen its existing HTTP maps.
OWNER = {
    "auth_user": PROVISIONER["auth_user"],
    "schools_school": _grant("id created_at updated_at code name timezone is_active", insert=True, update="updated_at"),
    "schools_schoolsetupintent": PROVISIONER["schools_schoolsetupintent"],
    "schools_schoolpreparationevent": PROVISIONER["schools_schoolpreparationevent"],
    "schools_operatorwebauthncredential": _grant(
        "id created_at updated_at operator_id credential_id_digest credential_data rp_id origin enrollment_verified_at sign_count revoked_at",
        update="sign_count"),
    "schools_operatorwebauthnchallenge": _grant(
        "id created_at updated_at operator_id rp_id origin credential_id_digest challenge expires_at closed_at verified_at", update="closed_at"),
    "schools_operatorwebauthnactionintent": _grant(
        "id created_at updated_at operator_id challenge_id action payload_digest expires_at consumed_at", insert=True, update="consumed_at updated_at"),
    "schools_syntheticschoolprovisioningreceipt": _grant(
        "id created_at updated_at setup_id preparation_id school_id proposal_proof_id approval_proof_id reference_digest", insert=True),
}


def inventory(*, owner=False):
    schema = _schema()
    result = {}
    for table, grant in sorted((OWNER if owner else PROVISIONER).items()):
        columns = {row["name"] for row in schema[table]["columns"]}
        if any(len(set(names)) != len(names) or not set(names) <= columns
               for names in (grant.select, grant.insert, grant.update)):
            raise ValueError("Provisioner grant differs from reviewed schema")
        if grant.insert and set(grant.insert) != columns:
            raise ValueError("Explicit insert columns must cover the reviewed row")
        result[table] = asdict(grant)
    return result


def acl_statements(*, provisioner_role, migration_role, journal_role, customer_role, operator_role, fixture_role):
    from .. import routines
    from . import manifest
    from .operations import OPERATIONS

    names = (provisioner_role, migration_role, journal_role, customer_role, operator_role, fixture_role)
    for role in names:
        role_identifier(role)
    if len(set(names)) != 6:
        raise ValueError("Provisioning and existing roles must differ")
    principal = _quote(provisioner_role)
    statements = [f'REVOKE CREATE ON SCHEMA "public" FROM {principal};',
                  f'GRANT USAGE ON SCHEMA "public" TO {principal};']
    for table, data in sorted(_schema().items()):
        target = '"public".' + _quote(table)
        columns = ", ".join(_quote(row["name"]) for row in data["columns"])
        statements.extend((f"REVOKE ALL PRIVILEGES ON TABLE {target} FROM {principal};",
            f"REVOKE ALL PRIVILEGES ({columns}) ON TABLE {target} FROM {principal};"))
    for owner, recipient in ((False, principal), (True, _quote(journal_role))):
        for table, grant in inventory(owner=owner).items():
            privileges = []
            for name in ("select", "insert", "update"):
                if grant[name]:
                    columns = ", ".join(_quote(column) for column in grant[name])
                    privileges.append(f"{name.upper()} ({columns})")
            statements.append(f'GRANT {", ".join(privileges)} ON TABLE "public".{_quote(table)} TO {recipient};')
    signatures = {routine.signature for routine in routines()} | set(manifest(provisioner_role=provisioner_role)["routines"])
    for signature in sorted(signatures):
        statements.append(f"REVOKE ALL PRIVILEGES ON FUNCTION {signature} FROM {principal};")
    for routine in OPERATIONS:
        statements.append(f"GRANT EXECUTE ON FUNCTION {routine.signature} TO {principal};")
    return tuple(statements)
