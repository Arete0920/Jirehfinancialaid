"""Actual-session role, ACL, reviewed-operation, and trigger checks."""
from dataclasses import dataclass

from django.db import DatabaseError

from .fixture_worker_audit import _ACL_SQL
from .fixture_worker_config import role_identifier
from .provisioner_config import ProvisionerConfig
from .restricted_sql.provisioning import manifest
from .restricted_sql.provisioning.challenge_guard import SIGNATURE as CHALLENGE_GUARD
from .restricted_sql.provisioning.grants import inventory
from .restricted_sql.role_grants import _schema
from .restricted_transition_audit import _ROUTINE_SQL, _TRIGGER_SQL, _json_object, _json_rows, _search_path
from .restricted_transition_contract import source_sha256


_ROLE_SQL = """
WITH wanted AS (SELECT %s::text[] AS roles, %s::text AS journal, %s::text[] AS other_runtimes)
SELECT pg_catalog.jsonb_build_object(
    'current_user', CURRENT_USER, 'session_user', SESSION_USER,
    'database', pg_catalog.current_database(),
    'server_version', pg_catalog.current_setting('server_version_num')::integer,
    'ssl', (SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'tls_version', (SELECT version FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'replication_role', pg_catalog.current_setting('session_replication_role'),
    'search_path', pg_catalog.current_setting('search_path'),
    'login', (SELECT rolcanlogin FROM pg_catalog.pg_roles WHERE rolname=CURRENT_USER),
    'roles_present', (SELECT count(*)=6 FROM pg_catalog.pg_roles r,wanted w WHERE r.rolname=ANY(w.roles)),
    'journal_no_login', (SELECT NOT rolcanlogin FROM pg_catalog.pg_roles r,wanted w WHERE r.rolname=w.journal),
    'schema_usage', pg_catalog.has_schema_privilege(CURRENT_USER,'public','USAGE'),
    'role_membership', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r
        WHERE r.rolname<>CURRENT_USER AND pg_catalog.pg_has_role(r.oid,'MEMBER')),
    'reverse_runtime_membership', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r,wanted w,pg_catalog.pg_roles j
        WHERE j.rolname=w.journal AND r.rolname=ANY(w.other_runtimes)
          AND (pg_catalog.pg_has_role(r.oid,CURRENT_USER,'MEMBER') OR pg_catalog.pg_has_role(r.oid,j.oid,'MEMBER'))),
    'administrative', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname=CURRENT_USER
        AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)),
    'journal_admin', EXISTS (SELECT 1 FROM pg_catalog.pg_roles r,wanted w,pg_catalog.pg_roles j
        WHERE j.rolname=w.journal AND (r.oid=j.oid OR pg_catalog.pg_has_role(j.oid,r.oid,'MEMBER'))
          AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)),
    'database_owner', EXISTS (SELECT 1 FROM pg_catalog.pg_database d JOIN pg_catalog.pg_roles r ON r.oid=d.datdba
        WHERE d.datname=pg_catalog.current_database() AND r.rolname=CURRENT_USER),
    'database_create', pg_catalog.has_database_privilege(CURRENT_USER,pg_catalog.current_database(),'CREATE'),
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
          AND pg_catalog.has_function_privilege(CURRENT_USER,p.oid,'EXECUTE')
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(%s::text[]) allowed(signature)
                          WHERE p.oid=pg_catalog.to_regprocedure(allowed.signature))),
    'sequence_access', EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind='S' AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_toast'
          AND pg_catalog.has_sequence_privilege(CURRENT_USER,c.oid,'SELECT,USAGE,UPDATE'))
)
"""

_PRIVATE_SQL = """
WITH wanted AS (SELECT pg_catalog.unnest(%s::text[]) AS signature)
SELECT pg_catalog.jsonb_build_object(
    'signature', w.signature,
    'grants', (SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
        'role', CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE r.rolname END, 'grantable', a.is_grantable)
        ORDER BY a.grantee)
        FROM pg_catalog.aclexplode(COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a
        LEFT JOIN pg_catalog.pg_roles r ON r.oid=a.grantee WHERE a.privilege_type='EXECUTE')
)
FROM wanted w LEFT JOIN pg_catalog.pg_proc p ON p.oid=pg_catalog.to_regprocedure(w.signature)
"""


def source_reasons(routines, triggers, *, pins, bindings, config):
    """Exact reviewed source properties, including explicitly original guards."""
    reasons = []
    if set(routines) != set(pins):
        reasons.append("provisioner_routine_inventory_invalid")
    for signature, pin in pins.items():
        row = routines.get(signature, {})
        path_ok = row.get("config") is None if pin["search_path"] is None else _search_path(row.get("config"))
        if (row.get("owner") != getattr(config, pin["owner_role"] + "_role")
                or row.get("security_definer") is not pin["security_definer"]
                or type(row.get("source")) is not str or source_sha256(row["source"]) != pin["source_sha256"]
                or row.get("language") != pin["language"] or row.get("result_type") != pin["result_type"]
                or row.get("argument_names") != pin["argument_names"] or row.get("input_only") is not True
                or row.get("set_returning") is not pin["set_returning"] or row.get("strict") is not False
                or row.get("planner_support") is not False or not path_ok
                or row.get("public_execute") is not pin["public_execute"]
                or row.get("runtime_execute") is not pin["runtime_execute"]
                or row.get("reachable_execute") is not pin["runtime_execute"]
                or row.get("runtime_granted") is not pin["runtime_granted"]
                or row.get("runtime_grant_option") is not False or row.get("kind") != "f"
                or row.get("variadic") is not False or type(row.get("argument_defaults")) is not int
                or row["argument_defaults"] != 0 or row.get("volatility") != pin["volatility"]
                or row.get("parallel") != "u" or row.get("leakproof") is not False):
            reasons.append("provisioner_routine_invalid:" + signature)
    if set(triggers) != {(row["table"], row["name"]) for row in bindings}:
        reasons.append("provisioner_trigger_inventory_invalid")
    for binding in bindings:
        row = triggers.get((binding["table"], binding["name"]), {})
        if (row.get("routine") != binding["routine_signature"] or row.get("enabled") != "O"
                or type(row.get("trigger_type")) is not int or row["trigger_type"] != binding["trigger_type"]
                or row.get("deferrable") is not False or row.get("initially_deferred") is not False
                or row.get("constraint") is not False or row.get("internal") is not False
                or row.get("condition") is not None or type(row.get("arguments")) is not int
                or row["arguments"] != 0 or row.get("columns") != binding.get("update_columns", [])):
            reasons.append("provisioner_trigger_invalid:" + binding["table"] + ":" + binding["name"])
    return reasons


def private_acl_reasons(rows, *, source, provisioner_role, journal_role):
    signatures = {*source["operation_signatures"], CHALLENGE_GUARD}
    if set(rows) != signatures:
        return ["provisioner_private_execute_inventory_invalid"]
    reasons = []
    for signature in signatures:
        expected = {journal_role: False}
        if signature != CHALLENGE_GUARD:
            expected[provisioner_role] = False
        grants = rows[signature].get("grants")
        if (type(grants) is not list or any(type(grant) is not dict or set(grant) != {"role", "grantable"}
                or type(grant["role"]) is not str or type(grant["grantable"]) is not bool for grant in grants)
                or len(grants) != len(expected)
                or {grant["role"]: grant["grantable"] for grant in grants} != expected):
            reasons.append("provisioner_private_execute_invalid:" + signature)
    return reasons


@dataclass(frozen=True, slots=True)
class ProvisionerBoundary:
    blocking_reasons: tuple[str, ...]

    @property
    def ready(self):
        return not self.blocking_reasons


def audit_provisioner(connection, *, config):
    if (connection.vendor != "postgresql" or connection.alias != "default"
            or connection.in_atomic_block is not True):
        return ProvisionerBoundary(("provisioner_default_postgresql_transaction_required",))
    try:
        if type(config) is not ProvisionerConfig:
            raise ValueError()
        runtime = config.runtime
        roles = (config.provisioner_role, config.migration_role, config.journal_role,
                 config.customer_role, config.operator_role, config.fixture_role)
        if len(set(roles)) != 6 or runtime.db_user != config.provisioner_role or runtime.db_name in ("jireh_ci", "test_jireh_ci"):
            raise ValueError()
        for role in roles:
            role_identifier(role)
        expected = dict(NAME=runtime.db_name, USER=runtime.db_user, PASSWORD=runtime.db_password,
            HOST=runtime.db_host, PORT=str(runtime.db_port),
            OPTIONS={"sslmode": "verify-full", "sslrootcert": runtime.db_sslrootcert})
        if any(connection.settings_dict.get(name) != value for name, value in expected.items()):
            raise ValueError()
        grants, schema, source = inventory(), _schema(), manifest(provisioner_role=config.provisioner_role)
        pins, bindings = source["routines"], source["triggers"]
        if len(pins) != 10 or len(bindings) != 8 or len(source["operation_signatures"]) != 2:
            raise ValueError()
        with connection.cursor() as cursor:
            cursor.execute(_ROLE_SQL, (list(roles), config.journal_role,
                [config.customer_role, config.operator_role, config.fixture_role], source["operation_signatures"]))
            row = cursor.fetchone()
            if type(row) is not tuple or len(row) != 1:
                raise ValueError()
            role = _json_object(row[0])
            cursor.execute(_ACL_SQL)
            tables = _json_rows(cursor.fetchall(), ("schema", "name"))
            cursor.execute(_ROUTINE_SQL, (list(pins),))
            routines = _json_rows(cursor.fetchall(), "signature")
            cursor.execute(_TRIGGER_SQL, (list(grants),))
            triggers = _json_rows(cursor.fetchall(), ("table", "name"))
            cursor.execute(_PRIVATE_SQL, ([*source["operation_signatures"], CHALLENGE_GUARD],))
            private = _json_rows(cursor.fetchall(), "signature")
    except DatabaseError:
        return ProvisionerBoundary(("provisioner_catalog_query_failed",))
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return ProvisionerBoundary(("provisioner_configuration_or_catalog_invalid",))
    reasons = []
    try:
        for name in ("login", "roles_present", "journal_no_login", "schema_usage", "ssl"):
            if role[name] is not True:
                reasons.append("provisioner_role_invalid:" + name)
        for name in ("role_membership", "reverse_runtime_membership", "administrative", "journal_admin",
                     "database_owner", "database_create", "schema_owner_or_create", "object_owner",
                     "trigger_bypass", "unexpected_definer", "sequence_access"):
            if role[name] is not False:
                reasons.append("provisioner_role_invalid:" + name)
        if (role["current_user"] != config.provisioner_role or role["session_user"] != config.provisioner_role
                or role["database"] != runtime.db_name or type(role["server_version"]) is not int
                or role["server_version"] // 10000 != 16 or role["tls_version"] not in ("TLSv1.2", "TLSv1.3")
                or role["replication_role"] != "origin"
                or not _search_path(["search_path=" + role["search_path"]])):
            reasons.append("provisioner_session_mismatch")
        if not {("public", table) for table in grants} <= set(tables):
            reasons.append("provisioner_required_tables_missing")
        for (namespace, name), row in tables.items():
            allowed = grants.get(name) if namespace == "public" else None
            invalid = any(row.get(field) is not False for field in ("table_access", "grant_option", "references"))
            if allowed is not None:
                columns = row.get("columns")
                invalid |= (row.get("kind") != "r" or type(columns) is not list
                    or any(type(column) is not str for column in columns) or len(set(columns)) != len(columns)
                    or set(columns) != {column["name"] for column in schema[name]["columns"]})
            for operation in ("select", "insert", "update"):
                actual = row.get(operation)
                if (type(actual) is not list or any(type(column) is not str for column in actual)
                        or len(set(actual)) != len(actual) or set(actual) != set(allowed[operation] if allowed else ())):
                    invalid = True
            if invalid:
                reasons.append("provisioner_table_acl_invalid:" + namespace + "." + name)
        reasons.extend(source_reasons(routines, triggers, pins=pins, bindings=bindings, config=config))
        reasons.extend(private_acl_reasons(private, source=source, provisioner_role=config.provisioner_role,
                                          journal_role=config.journal_role))
    except (AttributeError, KeyError, TypeError, ValueError):
        return ProvisionerBoundary(("provisioner_catalog_evidence_invalid",))
    return ProvisionerBoundary(tuple(dict.fromkeys(reasons)))
