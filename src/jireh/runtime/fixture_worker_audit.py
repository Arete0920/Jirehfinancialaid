"""Read-only checks on the actual offline worker session, not HTTP admission."""
from dataclasses import dataclass
from importlib.resources import files
import json

from django.db import DatabaseError

from .fixture_worker_config import FixtureWorkerConfig, role_identifier
from .restricted_sql import manifest
from .restricted_sql.fixture_worker_grants import privilege_inventory
from .restricted_transition_audit import (
    _ROUTINE_SQL, _TRIGGER_SQL, _json_object, _json_rows, _search_path,
)
from .restricted_transition_contract import source_sha256


WRITE_TABLES = ("financial_aid_syntheticpaymentevent", "financial_aid_syntheticintakewindow")
GUARDS = ("public.jireh_fixture_payment_event_guard()", "public.jireh_final_intake_guard()")

_ROLE_SQL = """
WITH wanted AS (SELECT %s::text[] AS roles, %s::text AS journal, %s::text[] AS http_roles)
SELECT pg_catalog.jsonb_build_object(
    'current_user', CURRENT_USER, 'session_user', SESSION_USER,
    'database', pg_catalog.current_database(),
    'server_version', pg_catalog.current_setting('server_version_num')::integer,
    'ssl', (SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'tls_version', (SELECT version FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'replication_role', pg_catalog.current_setting('session_replication_role'),
    'search_path', pg_catalog.current_setting('search_path'),
    'login', (SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname=CURRENT_USER),
    'roles_present', (SELECT count(*)=5 FROM pg_catalog.pg_roles r,wanted w WHERE r.rolname=ANY(w.roles)),
    'journal_no_login', (SELECT NOT rolcanlogin FROM pg_catalog.pg_roles r,wanted w WHERE r.rolname=w.journal),
    'schema_usage', pg_catalog.has_schema_privilege(CURRENT_USER,'public','USAGE'),
    'role_membership', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
        WHERE r.rolname<>CURRENT_USER AND pg_catalog.pg_has_role(r.oid,'MEMBER')),
    'http_worker_membership', EXISTS (SELECT 1 FROM pg_catalog.pg_roles h, wanted w
        WHERE h.rolname=ANY(w.http_roles) AND pg_catalog.pg_has_role(h.oid,CURRENT_USER,'MEMBER')),
    'database_create', pg_catalog.has_database_privilege(CURRENT_USER,pg_catalog.current_database(),'CREATE'),
    'administrative', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname=CURRENT_USER
        AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)),
    'journal_admin', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r,wanted w,pg_catalog.pg_roles j
        WHERE j.rolname=w.journal AND (r.oid=j.oid OR pg_catalog.pg_has_role(j.oid,r.oid,'MEMBER'))
          AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)),
    'database_owner', EXISTS (SELECT 1 FROM pg_catalog.pg_database d JOIN pg_catalog.pg_roles r ON r.oid=d.datdba
        WHERE d.datname=pg_catalog.current_database() AND r.rolname=CURRENT_USER),
    'schema_owner_or_create', EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_roles r
        ON r.rolname=CURRENT_USER WHERE n.nspname<>'information_schema' AND n.nspname !~ '^pg_toast'
          AND (n.nspowner=r.oid OR pg_catalog.has_schema_privilege(r.oid,n.oid,'CREATE'))),
    'object_owner', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname=CURRENT_USER AND (
        EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relowner=r.oid)
        OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE proowner=r.oid)
        OR EXISTS (SELECT 1 FROM pg_catalog.pg_type WHERE typowner=r.oid))),
    'trigger_bypass', pg_catalog.has_parameter_privilege(CURRENT_USER,'session_replication_role','SET, ALTER SYSTEM'),
    'unexpected_definer', EXISTS (SELECT 1 FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_toast'
          AND p.prosecdef AND pg_catalog.has_schema_privilege(CURRENT_USER,n.oid,'USAGE')
          AND pg_catalog.has_function_privilege(CURRENT_USER,p.oid,'EXECUTE')),
    'sequence_access', EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind='S' AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_toast'
          AND pg_catalog.has_sequence_privilege(CURRENT_USER,c.oid,'SELECT,USAGE,UPDATE'))
)
"""

_ACL_SQL = """
SELECT pg_catalog.jsonb_build_object(
    'schema', n.nspname, 'name', c.relname, 'kind', c.relkind,
    'table_access', pg_catalog.has_table_privilege(CURRENT_USER,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'),
    'grant_option', pg_catalog.has_table_privilege(CURRENT_USER,c.oid,
        'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION,DELETE WITH GRANT OPTION,TRUNCATE WITH GRANT OPTION,REFERENCES WITH GRANT OPTION,TRIGGER WITH GRANT OPTION')
        OR pg_catalog.has_any_column_privilege(CURRENT_USER,c.oid,
            'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION,REFERENCES WITH GRANT OPTION'),
    'references', pg_catalog.has_any_column_privilege(CURRENT_USER,c.oid,'REFERENCES'),
    'columns', ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
        WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum),
    'select', ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
        WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
          AND pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'SELECT') ORDER BY a.attnum),
    'insert', ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
        WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
          AND pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'INSERT') ORDER BY a.attnum),
    'update', ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
        WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
          AND pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'UPDATE') ORDER BY a.attnum)
)
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
WHERE c.relkind IN ('r','p','v','m','f') AND n.nspname NOT IN ('pg_catalog','information_schema')
    AND n.nspname !~ '^pg_toast'
"""


@dataclass(frozen=True, slots=True)
class WorkerBoundaryAudit:
    blocking_reasons: tuple[str, ...]

    @property
    def worker_boundary_pass(self):
        return not self.blocking_reasons


def audit_fixture_worker(connection, *, config):
    """Require a fresh check inside the same default transaction as the write."""
    if (connection.vendor != "postgresql" or connection.alias != "default"
            or connection.in_atomic_block is not True):
        return WorkerBoundaryAudit(("worker_default_postgresql_transaction_required",))
    try:
        if type(config) is not FixtureWorkerConfig:
            raise ValueError()
        runtime = config.runtime
        roles = (config.fixture_role, config.customer_role, config.operator_role,
                 config.migration_role, config.journal_role)
        if (len(set(roles)) != 5 or runtime.db_user != config.fixture_role
                or runtime.db_name in ("jireh_ci", "test_jireh_ci")):
            raise ValueError()
        for role in roles:
            role_identifier(role)
        expected = {"NAME": runtime.db_name, "USER": runtime.db_user, "PASSWORD": runtime.db_password,
            "HOST": runtime.db_host, "PORT": str(runtime.db_port),
            "OPTIONS": {"sslmode": "verify-full", "sslrootcert": runtime.db_sslrootcert}}
        if any(connection.settings_dict.get(key) != value for key, value in expected.items()):
            raise ValueError()
        inventory = privilege_inventory()
        schema = json.loads(files("jireh.runtime.restricted_sql").joinpath("schema_snapshot.json").read_text(encoding="utf-8"))
        source = manifest()
        pins = {signature: source["routines"][signature] for signature in GUARDS}
        bindings = [row for row in source["triggers"] if row["table"] in WRITE_TABLES]
        if len(bindings) != 2 or {row["routine_signature"] for row in bindings} != set(GUARDS):
            raise ValueError()
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return WorkerBoundaryAudit(("worker_configuration_or_reviewed_source_invalid",))
    try:
        with connection.cursor() as cursor:
            cursor.execute(_ROLE_SQL, (list(roles), config.journal_role, [config.customer_role, config.operator_role]))
            row = cursor.fetchone()
            if type(row) is not tuple or len(row) != 1:
                raise ValueError()
            role = _json_object(row[0])
            cursor.execute(_ACL_SQL)
            tables = _json_rows(cursor.fetchall(), ("schema", "name"))
            cursor.execute(_ROUTINE_SQL, (list(GUARDS),))
            routines = _json_rows(cursor.fetchall(), "signature")
            cursor.execute(_TRIGGER_SQL, (list(WRITE_TABLES),))
            triggers = _json_rows(cursor.fetchall(), ("table", "name"))
    except DatabaseError:
        return WorkerBoundaryAudit(("worker_catalog_query_failed",))
    except (KeyError, TypeError, ValueError):
        return WorkerBoundaryAudit(("worker_catalog_evidence_invalid",))
    reasons = []
    try:
        for name in ("login", "roles_present", "journal_no_login", "schema_usage", "ssl"):
            if role[name] is not True:
                reasons.append("worker_role_invalid:" + name)
        for name in ("role_membership", "http_worker_membership", "database_create", "administrative", "journal_admin", "database_owner",
                     "schema_owner_or_create", "object_owner", "trigger_bypass", "unexpected_definer", "sequence_access"):
            if role[name] is not False:
                reasons.append("worker_role_invalid:" + name)
        if (role["current_user"] != config.fixture_role or role["session_user"] != config.fixture_role
                or role["database"] != runtime.db_name or type(role["server_version"]) is not int
                or role["server_version"] // 10000 != 16 or role["tls_version"] not in ("TLSv1.2", "TLSv1.3")
                or role["replication_role"] != "origin"
                or not _search_path(["search_path=" + role["search_path"]])):
            reasons.append("worker_session_mismatch")
        if not {("public", table) for table in inventory} <= set(tables):
            reasons.append("worker_required_tables_missing")
        for (namespace, table), value in tables.items():
            grant = inventory.get(table) if namespace == "public" else None
            invalid = any(value.get(key) is not False for key in ("table_access", "grant_option", "references"))
            if grant is not None:
                columns = value.get("columns")
                invalid |= (value.get("kind") != "r" or type(columns) is not list
                    or any(type(item) is not str for item in columns) or len(set(columns)) != len(columns)
                    or set(columns) != {col["name"] for col in schema[table]["columns"]})
            for operation in ("select", "insert", "update"):
                actual = value.get(operation)
                if (type(actual) is not list or any(type(item) is not str for item in actual)
                        or len(set(actual)) != len(actual)
                        or set(actual) != set(grant[operation] if grant else ())):
                    invalid = True
            if invalid:
                reasons.append("worker_table_acl_invalid:" + namespace + "." + table)
        if set(routines) != set(GUARDS):
            reasons.append("worker_guards_missing")
        for signature, pin in pins.items():
            row = routines.get(signature, {})
            if (row.get("owner") != config.journal_role or row.get("security_definer") is not False
                    or pin["security_definer"] is not False or type(row.get("source")) is not str
                    or source_sha256(row["source"]) != pin["source_sha256"]
                    or row.get("language") != pin["language"] or row.get("result_type") != "trigger"
                    or row.get("argument_names") != [] or row.get("input_only") is not True
                    or row.get("set_returning") is not False or row.get("strict") is not False
                    or row.get("planner_support") is not False or not _search_path(row.get("config"))
                    or row.get("public_execute") is not False or row.get("runtime_execute") is not False
                    or row.get("reachable_execute") is not False or row.get("runtime_granted") is not False
                    or row.get("runtime_grant_option") is not False or row.get("kind") != "f"
                    or row.get("variadic") is not False or type(row.get("argument_defaults")) is not int
                    or row["argument_defaults"] != 0 or row.get("volatility") != pin["volatility"]
                    or row.get("parallel") != "u" or row.get("leakproof") is not False):
                reasons.append("worker_guard_invalid:" + signature)
        if set(triggers) != {(row["table"], row["name"]) for row in bindings}:
            reasons.append("worker_trigger_inventory_invalid")
        for binding in bindings:
            row = triggers.get((binding["table"], binding["name"]), {})
            if (row.get("routine") != binding["routine_signature"] or row.get("enabled") != "O"
                    or type(row.get("trigger_type")) is not int or row["trigger_type"] != 31
                    or row.get("deferrable") is not False or row.get("initially_deferred") is not False
                    or row.get("constraint") is not False or row.get("internal") is not False
                    or row.get("condition") is not None or type(row.get("arguments")) is not int
                    or row["arguments"] != 0 or row.get("columns") != []):
                reasons.append("worker_trigger_invalid:" + binding["table"])
    except (KeyError, TypeError, ValueError):
        return WorkerBoundaryAudit(("worker_catalog_evidence_invalid",))
    return WorkerBoundaryAudit(tuple(dict.fromkeys(reasons)))
