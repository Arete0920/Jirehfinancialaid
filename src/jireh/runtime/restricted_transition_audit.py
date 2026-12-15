"""Read-only candidate ACL and reviewed-routine evidence on the actual login.

This is separate from the ordinary closed-runtime zero-privilege probe. The
candidate needs SELECT, but cannot directly mutate protected history. A passing
catalog check is not transaction acceptance, scanner readiness, persistence,
backup evidence, or authorization to deploy. No migration or role changes occur.
Invitation proof consumption is private; actor/session authentication remains an
application check. This envelope does not prove a complete actor-isolated database.
"""
from dataclasses import dataclass, field
import json
import re

from django.db import DatabaseError

from .restricted_transition_contract import (
    APPROVED_BASELINE_TRIGGERS, AWARD_RESPONSE_TRIGGERS, CONTRACT_VERSION, CORE_OPERATIONS,
    CORE_TRIGGERS, GUARD_ROUTINES,
    PROTECTED_TABLES, SEARCH_PATH, GuardRoutine, Operation, RoutinePin, Trigger, source_sha256,
)


_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TYPES = {"uuid", "integer", "bigint", "text", "bytea", "boolean", "timestamp with time zone", "jsonb"}
_GUARD_TYPES = _TYPES | {"text[]", "numeric", "void", "trigger"}
# These tables have no HTTP privileges, including read access.
HTTP_PRIVATE_TABLES = (
    "financial_aid_syntheticawardresponseoffer",
    "financial_aid_syntheticawardresponsehead",
    "financial_aid_syntheticawardresponseevent",
    "financial_aid_syntheticinformationrequestevent",
    "schools_verifiedrecoverycontact",
    "financial_aid_syntheticcontributorevidence",
    "financial_aid_syntheticcontributorevidencereview",
    "financial_aid_syntheticcontributorreconciliation",
    "financial_aid_synthetictaxwagereview",
    "financial_aid_syntheticresidencereview",
)
_PRINCIPALS = """SELECT oid, rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
    FROM pg_catalog.pg_roles
    WHERE rolname=CURRENT_USER OR pg_catalog.pg_has_role(oid, 'MEMBER')"""

_ROLE_SQL = """
WITH RECURSIVE principals AS (""" + _PRINCIPALS + """), wanted AS (
    SELECT %s::text AS migration, %s::text AS journal, %s::text AS surface
), journal_principals AS (
    SELECT r.* FROM pg_catalog.pg_roles r, wanted w, pg_catalog.pg_roles j
    WHERE j.rolname=w.journal AND (r.oid=j.oid OR pg_catalog.pg_has_role(j.oid,r.oid,'MEMBER'))
), session_tables AS (
    SELECT c.oid,c.relowner,c.relname='schools_restricted' || w.surface || 'session' AS own
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN wanted w
    WHERE n.nspname='public' AND c.relkind='r' AND c.relname IN
        ('django_session','schools_restrictedcustomersession','schools_restrictedoperatorsession')
), forbidden_session_relations(oid) AS (
    SELECT oid FROM session_tables WHERE NOT own
    UNION
    SELECT v.oid FROM forbidden_session_relations f JOIN pg_catalog.pg_depend d ON d.refobjid=f.oid
    JOIN pg_catalog.pg_rewrite rw ON rw.oid=d.objid JOIN pg_catalog.pg_class v ON v.oid=rw.ev_class
    WHERE d.refclassid='pg_catalog.pg_class'::regclass AND d.classid='pg_catalog.pg_rewrite'::regclass
      AND v.relkind IN ('v','m')
), authority_tables AS (
    SELECT name, (w.surface='operator' AND name='schools_schoolsetupintent') AS allow_insert,
        CASE WHEN name='auth_user' THEN ARRAY['last_login']::text[]
             WHEN name='schools_school' THEN ARRAY['updated_at']::text[]
             WHEN w.surface='customer' AND name='schools_schoolstaffaccess' THEN ARRAY['id']::text[]
             WHEN w.surface='customer' AND name='schools_householdaccess' THEN ARRAY['id']::text[]
             WHEN w.surface='operator' AND name='schools_schoolsetupintent' THEN ARRAY['id']::text[]
             ELSE ARRAY[]::text[] END AS update_columns
    FROM (VALUES ('auth_user'),('auth_permission'),('django_content_type'),('auth_group'),
                 ('schools_schoolstaffaccess'),('schools_householdaccess'),
                 ('schools_school'),('schools_schoolsetupintent'),('schools_householdinvitation'),
                 ('schools_mailboxchallenge'),('schools_schoolinvitationevent')) AS names(name), wanted w
)
SELECT pg_catalog.jsonb_build_object(
    'current_user', CURRENT_USER, 'session_user', SESSION_USER,
    'database', pg_catalog.current_database(),
    'server_version', pg_catalog.current_setting('server_version_num')::integer,
    'ssl', (SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'tls_version', (SELECT version FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()),
    'replication_role', pg_catalog.current_setting('session_replication_role'),
    'schema_present', EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='public'),
    'configured_roles_present', (SELECT count(*)=2 FROM pg_catalog.pg_roles r, wanted w
                                WHERE r.rolname IN (w.migration,w.journal)),
    'journal_no_login', (SELECT NOT rolcanlogin FROM pg_catalog.pg_roles r,wanted w WHERE r.rolname=w.journal),
    'journal_admin', EXISTS (SELECT 1 FROM journal_principals WHERE rolsuper OR rolcreaterole
                            OR rolcreatedb OR rolreplication OR rolbypassrls),
    'administrative_role_reachable', EXISTS (SELECT 1 FROM principals WHERE rolsuper OR rolcreaterole
        OR rolcreatedb OR rolreplication OR rolbypassrls OR rolname IN
        ('pg_read_server_files','pg_write_server_files','pg_execute_server_program','pg_write_all_data')),
    'owner_role_reachable', EXISTS (SELECT 1 FROM principals p,wanted w WHERE p.rolname IN (w.migration,w.journal)),
    'database_create_reachable', EXISTS (SELECT 1 FROM principals p
        WHERE pg_catalog.has_database_privilege(p.oid,pg_catalog.current_database(),'CREATE')),
    'journal_database_create', EXISTS (SELECT 1 FROM journal_principals j
        WHERE pg_catalog.has_database_privilege(j.oid,pg_catalog.current_database(),'CREATE')),
    'database_owner_reachable', EXISTS (SELECT 1 FROM pg_catalog.pg_database d JOIN principals p
        ON d.datdba=p.oid WHERE d.datname=pg_catalog.current_database()),
    'schema_owner_or_create_reachable', EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n CROSS JOIN principals p
        WHERE n.nspname<>'information_schema' AND n.nspname !~ '^pg_toast'
          AND (n.nspowner=p.oid OR pg_catalog.has_schema_privilege(p.oid,n.oid,'CREATE'))),
    'trigger_bypass_reachable', EXISTS (SELECT 1 FROM principals p
        WHERE pg_catalog.has_parameter_privilege(p.oid,'session_replication_role','SET, ALTER SYSTEM')),
    'session_tables_present', (SELECT count(*)=3 FROM session_tables),
    'own_session_access', EXISTS (SELECT 1 FROM session_tables s WHERE s.own
        AND (SELECT bool_and(pg_catalog.has_column_privilege(CURRENT_USER,s.oid,col,'SELECT')
                         AND pg_catalog.has_column_privilege(CURRENT_USER,s.oid,col,'INSERT'))
             FROM pg_catalog.unnest(ARRAY['session_key','session_data','expire_date']) col)
        AND pg_catalog.has_column_privilege(CURRENT_USER,s.oid,'session_data','UPDATE')
        AND pg_catalog.has_column_privilege(CURRENT_USER,s.oid,'expire_date','UPDATE')
        AND pg_catalog.has_table_privilege(CURRENT_USER,s.oid,'DELETE')),
    'foreign_session_access_reachable', EXISTS (
        SELECT 1 FROM forbidden_session_relations f JOIN pg_catalog.pg_class c ON c.oid=f.oid CROSS JOIN principals p
        WHERE c.relowner=p.oid
          OR pg_catalog.has_table_privilege(p.oid,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
          OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')),
    'auth_assignment_tables_present', (SELECT count(*)=3 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='r'
          AND c.relname IN ('auth_user_user_permissions','auth_user_groups','auth_group_permissions')),
    'auth_assignment_write_reachable', EXISTS (SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN principals p
        WHERE n.nspname='public' AND c.relname IN ('auth_user_user_permissions','auth_user_groups','auth_group_permissions')
          AND (c.relowner=p.oid OR pg_catalog.has_table_privilege(p.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
               OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'INSERT,UPDATE,REFERENCES'))),
    'authority_tables_present', (SELECT count(*)=11 FROM authority_tables a
        JOIN pg_catalog.pg_class c ON c.relname=a.name AND c.relkind='r'
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace AND n.nspname='public'),
    'authority_write_reachable', EXISTS (SELECT 1 FROM authority_tables a
        JOIN pg_catalog.pg_class c ON c.relname=a.name
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace AND n.nspname='public' CROSS JOIN principals p
        WHERE c.relowner=p.oid OR pg_catalog.has_table_privilege(p.oid,c.oid,'UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
          OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'REFERENCES')
          OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION')
          OR (NOT a.allow_insert AND pg_catalog.has_any_column_privilege(p.oid,c.oid,'INSERT'))
          OR EXISTS (SELECT 1 FROM pg_catalog.pg_attribute col WHERE col.attrelid=c.oid
              AND col.attnum>0 AND NOT col.attisdropped AND NOT col.attname=ANY(a.update_columns)
              AND pg_catalog.has_column_privilege(p.oid,c.oid,col.attnum,'UPDATE'))),
    'application_present', EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname='financial_aid_aidapplication' AND c.relkind='r'),
    'application_status_write_reachable', EXISTS (SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN principals p
        WHERE n.nspname='public' AND c.relname='financial_aid_aidapplication'
          AND (c.relowner=p.oid OR pg_catalog.has_column_privilege(p.oid,c.oid,'status','UPDATE'))),
    'operator_financial_read_reachable', EXISTS (SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN principals p CROSS JOIN wanted w
        WHERE w.surface='operator' AND n.nspname='public' AND c.relname ~ '^financial_aid_'
          AND c.relkind IN ('r','p','v','m','f') AND pg_catalog.has_any_column_privilege(p.oid,c.oid,'SELECT')),
    'unexpected_definer_execution', EXISTS (SELECT 1 FROM pg_catalog.pg_proc f
        JOIN pg_catalog.pg_namespace n ON n.oid=f.pronamespace CROSS JOIN principals p
        WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname !~ '^pg_toast'
          AND f.prosecdef AND pg_catalog.has_schema_privilege(p.oid,n.oid,'USAGE')
          AND pg_catalog.has_function_privilege(p.oid,f.oid,'EXECUTE')
          AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(%s::text[]) AS wanted_signatures(signature)
                          WHERE f.oid=pg_catalog.to_regprocedure(signature))),
    'unexpected_view_access', EXISTS (SELECT 1 FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN principals p CROSS JOIN wanted w
        WHERE c.relkind IN ('v','m') AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname !~ '^pg_toast' AND pg_catalog.has_schema_privilege(p.oid,n.oid,'USAGE')
          AND (c.relowner=p.oid
            OR pg_catalog.has_table_privilege(p.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
            OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'INSERT,UPDATE,REFERENCES')
            OR (w.surface='operator' AND pg_catalog.has_any_column_privilege(p.oid,c.oid,'SELECT'))))
)
"""

_TABLE_SQL = """
WITH RECURSIVE principals AS (""" + _PRINCIPALS + """), wanted AS (
    SELECT pg_catalog.unnest(%s::text[]) AS name
), evidence_relations(name, oid) AS (
    SELECT w.name,c.oid FROM wanted w JOIN pg_catalog.pg_class c ON c.relname=w.name
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace AND n.nspname='public'
    UNION
    SELECT e.name,v.oid FROM evidence_relations e JOIN pg_catalog.pg_depend d ON d.refobjid=e.oid
    JOIN pg_catalog.pg_rewrite rw ON rw.oid=d.objid JOIN pg_catalog.pg_class v ON v.oid=rw.ev_class
    WHERE d.refclassid='pg_catalog.pg_class'::regclass AND d.classid='pg_catalog.pg_rewrite'::regclass
      AND v.relkind IN ('v','m')
)
SELECT pg_catalog.jsonb_build_object(
    'name', w.name, 'kind', c.relkind,
    'owner_reachable', EXISTS (SELECT 1 FROM principals WHERE oid=c.relowner),
    'raw_write', EXISTS (SELECT 1 FROM principals p
        WHERE pg_catalog.has_table_privilege(p.oid,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           OR pg_catalog.has_any_column_privilege(p.oid,c.oid,'INSERT,UPDATE,REFERENCES')),
    'can_select', pg_catalog.has_table_privilege(CURRENT_USER,c.oid,'SELECT'),
    'reachable_read', EXISTS (
        SELECT 1 FROM evidence_relations e JOIN pg_catalog.pg_class r ON r.oid=e.oid CROSS JOIN principals p
        WHERE e.name=w.name AND (r.relowner=p.oid OR pg_catalog.has_any_column_privilege(p.oid,r.oid,'SELECT')))
)
FROM wanted w LEFT JOIN pg_catalog.pg_namespace n ON n.nspname='public'
LEFT JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid AND c.relname=w.name
"""

_ROUTINE_SQL = """
WITH principals AS (""" + _PRINCIPALS + """), wanted AS (
    SELECT pg_catalog.unnest(%s::text[]) AS signature
)
SELECT pg_catalog.jsonb_build_object(
    'signature', w.signature, 'owner', r.rolname, 'security_definer', p.prosecdef,
    'source', p.prosrc, 'language', l.lanname,
    'result_type', CASE WHEN tn.nspname='pg_catalog' THEN pg_catalog.format_type(p.prorettype,NULL)
                       ELSE tn.nspname||'.'||rt.typname END,
    'config', p.proconfig, 'kind', p.prokind, 'variadic', p.provariadic<>0,
    'argument_names', COALESCE(p.proargnames,ARRAY[]::text[]),
    'input_only', p.proargmodes IS NULL AND p.proallargtypes IS NULL,
    'set_returning', p.proretset, 'strict', p.proisstrict, 'planner_support', p.prosupport<>0,
    'argument_defaults', p.pronargdefaults, 'volatility', p.provolatile,
    'parallel', p.proparallel, 'leakproof', p.proleakproof,
    'public_execute', EXISTS (SELECT 1 FROM pg_catalog.aclexplode(
        COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'),
    'runtime_execute', pg_catalog.has_function_privilege(CURRENT_USER,p.oid,'EXECUTE'),
    'reachable_execute', EXISTS (SELECT 1 FROM principals q WHERE pg_catalog.has_function_privilege(q.oid,p.oid,'EXECUTE')),
    'runtime_granted', EXISTS (SELECT 1 FROM pg_catalog.aclexplode(
        COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a JOIN pg_catalog.pg_roles q ON q.oid=a.grantee
        WHERE q.rolname=CURRENT_USER AND a.privilege_type='EXECUTE' AND NOT a.is_grantable),
    'runtime_grant_option', EXISTS (SELECT 1 FROM pg_catalog.aclexplode(
        COALESCE(p.proacl,pg_catalog.acldefault('f',p.proowner))) a JOIN principals q ON q.oid=a.grantee
        WHERE a.privilege_type='EXECUTE' AND a.is_grantable)
)
FROM wanted w LEFT JOIN pg_catalog.pg_proc p ON p.oid=pg_catalog.to_regprocedure(w.signature)
LEFT JOIN pg_catalog.pg_roles r ON r.oid=p.proowner LEFT JOIN pg_catalog.pg_language l ON l.oid=p.prolang
LEFT JOIN pg_catalog.pg_type rt ON rt.oid=p.prorettype
LEFT JOIN pg_catalog.pg_namespace tn ON tn.oid=rt.typnamespace
"""

_TRIGGER_SQL = """
SELECT pg_catalog.jsonb_build_object(
    'table', c.relname, 'name', t.tgname,
    'routine', fn.nspname||'.'||p.proname||'()', 'enabled', t.tgenabled,
    'trigger_type', t.tgtype, 'deferrable', t.tgdeferrable,
    'initially_deferred', t.tginitdeferred, 'constraint', t.tgconstraint<>0,
    'condition', pg_catalog.pg_get_expr(t.tgqual,t.tgrelid),
    'arguments', t.tgnargs,
    'columns', ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(t.tgattr::smallint[])
        WITH ORDINALITY AS trigger_columns(attnum,position)
        JOIN pg_catalog.pg_attribute a ON a.attrelid=t.tgrelid AND a.attnum=trigger_columns.attnum
        ORDER BY trigger_columns.position),
    'internal', t.tgisinternal
)
FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
JOIN pg_catalog.pg_namespace fn ON fn.oid=p.pronamespace
WHERE n.nspname='public' AND c.relname=ANY(%s::text[]) AND NOT t.tgisinternal AND t.tgenabled<>'D'
"""


@dataclass(frozen=True, slots=True)
class TransitionBoundaryAudit:
    blocking_reasons: tuple[str, ...]
    contract_version: str = field(default=CONTRACT_VERSION, init=False)
    authorizes_release: bool = field(default=False, init=False)

    @property
    def candidate_boundary_pass(self):
        return not self.blocking_reasons


def _guard_type(value):
    return type(value) is str and (value in _GUARD_TYPES
        or (value.startswith("public.") and _NAME.fullmatch(value.removeprefix("public.")) is not None))


def _manifest(expected_operations, expected_routines, expected_guards, expected_triggers):
    if any(type(value) is not tuple for value in (expected_operations, expected_guards, expected_triggers)):
        raise ValueError()
    operations = (*CORE_OPERATIONS, *expected_operations)
    if len({op.name for op in operations if type(op) is Operation}) != len(operations):
        raise ValueError()
    for op in operations:
        if (type(op) is not Operation or _NAME.fullmatch(op.name) is None
                or not op.name.startswith("jireh_restricted_") or not op.name.endswith("_v1")
                or type(op.argument_types) is not tuple or any(kind not in _TYPES for kind in op.argument_types)
                or op.result_type not in ("uuid", "boolean", "jsonb") or op.language != "plpgsql"
                or type(op.surfaces) is not tuple or not op.surfaces
                or any(surface not in ("customer", "operator", "worker") for surface in op.surfaces)
                or type(op.protected_tables) is not tuple
                or any(type(name) is not str or _NAME.fullmatch(name) is None for name in op.protected_tables)):
            raise ValueError()
    guards = (*GUARD_ROUTINES, *expected_guards)
    for guard in guards:
        if (type(guard) is not GuardRoutine or type(guard.name) is not str
                or _NAME.fullmatch(guard.name) is None or not guard.name.startswith("jireh_")
                or type(guard.argument_types) is not tuple or any(not _guard_type(kind) for kind in guard.argument_types)
                or not _guard_type(guard.result_type) or guard.language not in ("plpgsql", "sql")):
            raise ValueError()
    routines = (*operations, *guards)
    if len({routine.signature for routine in routines}) != len(routines):
        raise ValueError()
    triggers = (*CORE_TRIGGERS, *expected_triggers)
    if len({(trigger.table, trigger.name) for trigger in triggers if type(trigger) is Trigger}) != len(triggers):
        raise ValueError()
    if {(trigger.table, trigger.name) for trigger in triggers} & {
            (trigger.table, trigger.name) for trigger in APPROVED_BASELINE_TRIGGERS}:
        raise ValueError()
    guard_signatures = {guard.signature for guard in guards if guard.result_type == "trigger" and not guard.argument_types}
    for trigger in triggers:
        if (type(trigger) is not Trigger or type(trigger.table) is not str or _NAME.fullmatch(trigger.table) is None
                or type(trigger.name) is not str or _NAME.fullmatch(trigger.name) is None
                or trigger.routine_signature not in guard_signatures or type(trigger.deferred) is not bool
                or type(trigger.trigger_type) is not int or trigger.trigger_type not in (5, 7, 19, 21, 23, 27, 31)
                or type(trigger.update_columns) is not tuple
                or len(set(trigger.update_columns)) != len(trigger.update_columns)
                or any(type(name) is not str or _NAME.fullmatch(name) is None for name in trigger.update_columns)
                or (trigger.update_columns and not trigger.trigger_type & 16)
                or (trigger.deferred and trigger.trigger_type != 5
                    and trigger not in AWARD_RESPONSE_TRIGGERS)):
            raise ValueError()
    if {trigger.routine_signature for trigger in triggers} != guard_signatures:
        raise ValueError()
    if type(expected_routines) is not dict or set(expected_routines) != {routine.signature for routine in routines}:
        raise ValueError()
    for routine in routines:
        pin = expected_routines[routine.signature]
        if (type(pin) is not RoutinePin or type(pin.source_sha256) is not str
                or _SHA256.fullmatch(pin.source_sha256) is None or type(pin.security_definer) is not bool
                or pin.language != routine.language
                or type(pin.argument_names) is not tuple or len(pin.argument_names) != len(routine.argument_types)
                or len(set(pin.argument_names)) != len(pin.argument_names)
                or any(type(name) is not str or _NAME.fullmatch(name) is None for name in pin.argument_names)
                or pin.volatility not in ("v", "s", "i") or type(pin.set_returning) is not bool
                or pin.result_type != routine.result_type
                or (routine.signature in {guard.signature for guard in GUARD_ROUTINES}
                    and (pin.volatility != "v" or pin.set_returning))
                or (isinstance(routine, Operation) and
                    (pin.security_definer is not True or pin.volatility != "v" or pin.set_returning))
                or (routine.name == "jireh_capture_grant_transition" and pin.security_definer is not True)
                or (any(trigger.deferred and trigger.routine_signature == routine.signature for trigger in triggers)
                    and (pin.security_definer is not True or pin.volatility != "v" or pin.set_returning))):
            raise ValueError()
    return operations, routines, triggers


def _json_object(value):
    # Django's PostgreSQL adapter intentionally returns jsonb as text, whereas
    # an independently configured psycopg cursor may already decode it.
    if type(value) is str and len(value) <= 1048576:
        value = json.loads(value)
    if type(value) is not dict:
        raise ValueError()
    return value


def _json_rows(rows, key):
    result = {}
    for row in rows:
        if type(row) is not tuple or len(row) != 1:
            raise ValueError()
        value = _json_object(row[0])
        identity = tuple(value[name] for name in key) if type(key) is tuple else value[key]
        if identity in result:
            raise ValueError()
        result[identity] = value
    return result


def _search_path(config):
    if type(config) is not list or len(config) != 1 or type(config[0]) is not str:
        return False
    name, separator, value = config[0].partition("=")
    return name == "search_path" and separator == "=" and tuple(part.strip() for part in value.split(",")) == SEARCH_PATH


def audit_restricted_transition_boundary(connection, *, config, expected_routines=None, expected_operations=(),
                                        expected_guards=(), expected_triggers=()):
    """Inspect the configured default login; reviewed source pins are mandatory.

    ``expected_routines`` must come from reviewed installation code, never from
    the live database being measured or an operator-provided readiness flag.
    P3 operations may augment the mandatory v1 set; missing pins fail closed.
    """
    try:
        operations, routines, required_triggers = _manifest(expected_operations, expected_routines,
                                                            expected_guards, expected_triggers)
    except (TypeError, ValueError, AttributeError):
        return TransitionBoundaryAudit(("reviewed_transition_manifest_missing_or_invalid",))
    if connection.vendor != "postgresql" or connection.alias != "default":
        return TransitionBoundaryAudit(("default_postgresql_connection_required",))
    try:
        runtime = config.runtime
        roles = (runtime.db_user, config.migration_role, config.journal_role)
        if (len(set(roles)) != 3 or any(type(role) is not str or _NAME.fullmatch(role) is None for role in roles)
                or config.surface not in ("customer", "operator")
                or runtime.db_user == "jireh_ci" or runtime.db_name in ("jireh_ci", "test_jireh_ci")):
            raise ValueError()
        expected_database = {"NAME": runtime.db_name, "USER": runtime.db_user, "HOST": runtime.db_host,
            "PORT": str(runtime.db_port), "OPTIONS": {"sslmode": "verify-full", "sslrootcert": runtime.db_sslrootcert}}
        if any(connection.settings_dict.get(name) != value for name, value in expected_database.items()):
            raise ValueError()
    except (AttributeError, TypeError, ValueError):
        return TransitionBoundaryAudit(("candidate_database_identity_invalid",))
    allowed = {op.signature for op in operations if config.surface in op.surfaces}
    protected = tuple(dict.fromkeys((*PROTECTED_TABLES, *(name for op in operations for name in op.protected_tables))))
    audited_tables = tuple(dict.fromkeys((*protected, *HTTP_PRIVATE_TABLES)))
    required_triggers = (*required_triggers, *APPROVED_BASELINE_TRIGGERS)
    trigger_tables = sorted(set(protected) | {trigger.table for trigger in required_triggers})
    try:
        with connection.cursor() as cursor:
            cursor.execute(_ROLE_SQL, (config.migration_role, config.journal_role, config.surface, sorted(allowed)))
            role_result = cursor.fetchone()
            if type(role_result) is not tuple or len(role_result) != 1:
                raise ValueError()
            role = _json_object(role_result[0])
            cursor.execute(_TABLE_SQL, (list(audited_tables),))
            tables = _json_rows(cursor.fetchall(), "name")
            cursor.execute(_ROUTINE_SQL, ([routine.signature for routine in routines],))
            found_routines = _json_rows(cursor.fetchall(), "signature")
            cursor.execute(_TRIGGER_SQL, (trigger_tables,))
            triggers = _json_rows(cursor.fetchall(), ("table", "name"))
    except DatabaseError:
        return TransitionBoundaryAudit(("transition_catalog_query_failed",))
    except (KeyError, TypeError, ValueError):
        return TransitionBoundaryAudit(("transition_catalog_evidence_invalid",))
    reasons = []
    try:
        expected_true = ("schema_present", "configured_roles_present", "journal_no_login", "session_tables_present", "own_session_access",
                         "auth_assignment_tables_present", "authority_tables_present", "application_present", "ssl")
        expected_false = ("foreign_session_access_reachable", "journal_admin", "administrative_role_reachable", "owner_role_reachable",
            "database_owner_reachable", "database_create_reachable", "journal_database_create",
            "schema_owner_or_create_reachable", "trigger_bypass_reachable",
            "auth_assignment_write_reachable", "authority_write_reachable", "application_status_write_reachable",
            "operator_financial_read_reachable", "unexpected_definer_execution", "unexpected_view_access")
        for name, expected in (*( (name, True) for name in expected_true), *( (name, False) for name in expected_false)):
            if type(role[name]) is not bool:
                raise ValueError()
            if role[name] is not expected:
                reasons.append(name)
        if (role["current_user"] != runtime.db_user or role["session_user"] != runtime.db_user
                or role["database"] != runtime.db_name or type(role["server_version"]) is not int
                or role["server_version"] // 10000 != 16 or role["tls_version"] not in ("TLSv1.2", "TLSv1.3")
                or role["replication_role"] != "origin"):
            reasons.append("candidate_session_evidence_mismatch")
        if set(tables) != set(audited_tables):
            reasons.append("protected_tables_missing")
        required_reads = set(PROTECTED_TABLES) if config.surface == "customer" else set()
        required_reads.update(name for op in operations if config.surface in op.surfaces for name in op.protected_tables)
        required_reads.difference_update(HTTP_PRIVATE_TABLES)
        forbidden_reads = set(HTTP_PRIVATE_TABLES)
        if config.surface == "operator":
            forbidden_reads.update(PROTECTED_TABLES)
            forbidden_reads.update(name for op in operations if "operator" not in op.surfaces
                                   for name in op.protected_tables)
        for name in audited_tables:
            table = tables.get(name, {})
            if (table.get("kind") != "r" or table.get("owner_reachable") is not False
                    or table.get("raw_write") is not False
                    or (name in forbidden_reads
                        and (table.get("can_select") is not False or table.get("reachable_read") is not False))
                    or (name in required_reads and table.get("can_select") is not True)):
                reasons.append("protected_table_acl_invalid:" + name)
        if set(found_routines) != {routine.signature for routine in routines}:
            reasons.append("reviewed_routines_missing")
        for routine in routines:
            row = found_routines.get(routine.signature, {})
            pin = expected_routines[routine.signature]
            execute = routine.signature in allowed
            if (row.get("owner") != config.journal_role or row.get("security_definer") is not pin.security_definer
                    or type(row.get("source")) is not str or source_sha256(row["source"]) != pin.source_sha256
                    or row.get("language") != pin.language or row.get("result_type") != routine.result_type
                    or row.get("argument_names") != list(pin.argument_names) or row.get("input_only") is not True
                    or row.get("set_returning") is not pin.set_returning or row.get("strict") is not False
                    or row.get("planner_support") is not False
                    or not _search_path(row.get("config")) or row.get("public_execute") is not False
                    or row.get("runtime_execute") is not execute or row.get("reachable_execute") is not execute
                    or row.get("runtime_grant_option") is not False
                    or (execute and row.get("runtime_granted") is not True)
                    or row.get("kind") != "f" or row.get("variadic") is not False
                    or type(row.get("argument_defaults")) is not int or row["argument_defaults"] != 0
                    or row.get("volatility") != pin.volatility or row.get("parallel") != "u" or row.get("leakproof") is not False):
                reasons.append("reviewed_routine_invalid:" + routine.name)
        expected_bindings = {(trigger.table, trigger.name) for trigger in required_triggers}
        if expected_bindings - set(triggers):
            reasons.append("protected_triggers_missing")
        for table, name in sorted(set(triggers) - expected_bindings):
            reasons.append("unexpected_enabled_trigger:" + table + ":" + name)
        for expected in required_triggers:
            row = triggers.get((expected.table, expected.name), {})
            if (row.get("routine") != expected.routine_signature or row.get("enabled") != "O"
                    or type(row.get("trigger_type")) is not int or row["trigger_type"] != expected.trigger_type
                    or row.get("deferrable") is not expected.deferred
                    or row.get("initially_deferred") is not expected.deferred
                    or row.get("constraint") is not expected.deferred or row.get("internal") is not False
                    or row.get("condition") is not None or type(row.get("arguments")) is not int
                    or row["arguments"] != 0 or row.get("columns") != list(expected.update_columns)):
                reasons.append("protected_trigger_invalid:" + expected.table + ":" + expected.name)
    except (KeyError, TypeError, ValueError):
        return TransitionBoundaryAudit(("transition_catalog_evidence_invalid",))
    return TransitionBoundaryAudit(tuple(dict.fromkeys(reasons)))
