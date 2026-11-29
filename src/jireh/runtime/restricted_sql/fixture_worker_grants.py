"""Pure SQL for a separate offline fixture login; no HTTP ACL changes."""
from dataclasses import asdict, dataclass
from importlib.resources import files
import json

from ..fixture_worker_config import role_identifier


@dataclass(frozen=True, slots=True)
class WorkerGrant:
    select: tuple[str, ...]
    insert: tuple[str, ...] = ()
    update: tuple[str, ...] = ()


def _grant(read, *, insert=False, update=""):
    columns = tuple(read.split())
    return WorkerGrant(columns, columns if insert else (), tuple(update.split()))


WORKER_GRANTS = {
    "schools_school": _grant("id created_at updated_at code name timezone is_active", update="updated_at"),
    "schools_academicyear": _grant("id school_id"),
    "schools_household": _grant("id school_id"),
    "financial_aid_aidapplication": _grant(
        "id created_at updated_at school_id academic_year_id household_id created_by_id status", update="updated_at"),
    "financial_aid_syntheticpendingpayment": _grant(
        "id created_at updated_at application_id handoff_id consent_receipt_id disclosure_version "
        "fee_amount_cents fee_currency fee_obligation_key invalidated_at intake_window_id"),
    "financial_aid_syntheticconsentreceipt": _grant(
        "id created_at updated_at application_id grant_id grant_epoch action_id collection_id review_id "
        "use_version use_digest accuracy_version accuracy_digest withdrawn_at"),
    "financial_aid_syntheticprepaymenthandoff": _grant("id created_at updated_at confirmation_id notice_version"),
    "financial_aid_syntheticpaymentevent": _grant(
        "id created_at updated_at attempt_id event_key kind original_id amount_cents currency", insert=True),
    "financial_aid_syntheticintakewindow": _grant(
        "id created_at updated_at academic_year_id version opens_at closes_at", insert=True),
}


def privilege_inventory():
    schema = json.loads(files(__package__).joinpath("schema_snapshot.json").read_text(encoding="utf-8"))
    result = {}
    for table, grant in sorted(WORKER_GRANTS.items()):
        columns = {item["name"] for item in schema[table]["columns"]}
        for names in (grant.select, grant.insert, grant.update):
            if len(set(names)) != len(names) or not set(names) <= columns:
                raise ValueError("Worker privilege differs from the reviewed schema")
        if grant.insert and set(grant.insert) != columns:
            raise ValueError("Worker insert columns must cover the exact current ORM row")
        result[table] = asdict(grant)
    return result


def acl_statements(*, fixture_role, customer_role, operator_role, journal_role, migration_role):
    """Clear only this login's direct ACLs, then grant the fixed worker policy.

    The caller installs this in a reviewed migration transaction. PUBLIC and
    inherited over-grants are rejected by admission, not silently changed here.
    No roles, memberships, ownership, sequences, or HTTP privileges are changed.
    """
    from . import routines
    from .role_grants import _schema, _quote

    roles = (fixture_role, customer_role, operator_role, journal_role, migration_role)
    for role in roles:
        role_identifier(role)
    if len(set(roles)) != len(roles):
        raise ValueError("Worker, HTTP, migration, and journal roles must differ")
    principal = _quote(fixture_role)
    statements = [f'REVOKE CREATE ON SCHEMA "public" FROM {principal};',
                  f'GRANT USAGE ON SCHEMA "public" TO {principal};']
    for table, value in sorted(_schema().items()):
        target = '"public".' + _quote(table)
        columns = ", ".join(_quote(item["name"]) for item in value["columns"])
        statements.extend((f"REVOKE ALL PRIVILEGES ON TABLE {target} FROM {principal};",
            f"REVOKE ALL PRIVILEGES ({columns}) ON TABLE {target} FROM {principal};"))
    for table, grant in privilege_inventory().items():
        privileges = []
        for operation in ("select", "insert", "update"):
            if grant[operation]:
                columns = ", ".join(_quote(column) for column in grant[operation])
                privileges.append(f"{operation.upper()} ({columns})")
        statements.append(f'GRANT {", ".join(privileges)} ON TABLE "public".{_quote(table)} TO {principal};')
    for routine in routines():
        statements.append(f"REVOKE ALL PRIVILEGES ON FUNCTION {routine.signature} FROM {principal};")
    return tuple(statements)
