"""Install the reviewed fictional acceptance boundary with the migration login.

This offline command never creates a role or accepts an HTTP request. Database
provisioning must supply separate customer/operator/fixture/provisioner logins,
a NOLOGIN journal owner, and migration membership in that journal role.
Run migrations first, then this command, then verify each actual runtime login.
"""
import argparse
import json
import os
import re


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")


class RestrictedInstallationError(RuntimeError):
    pass


def install_boundary(*, customer_role, operator_role, journal_role, migration_role,
                     fixture_role, provisioner_role):
    from django.conf import settings
    from django.db import connection, transaction
    from django.db.migrations.executor import MigrationExecutor
    from psycopg import sql
    from . import restricted_sql
    from .restricted_sql.role_grants import _schema, acl_statements
    from .restricted_sql.fixture_worker_grants import acl_statements as fixture_acl_statements
    from .restricted_sql.provisioning import installation_statements as provisioning_statements
    from .restricted_sql.provisioning.grants import acl_statements as provisioner_acl_statements

    roles = (customer_role, operator_role, journal_role, migration_role, fixture_role, provisioner_role)
    if (len(set(roles)) != 6 or any(type(value) is not str or _IDENTIFIER.fullmatch(value) is None
                                  for value in roles)
            or settings.SETTINGS_MODULE != "jireh.runtime.settings"
            or os.environ.get("DJANGO_SETTINGS_MODULE") != "jireh.runtime.settings"
            or os.environ.get("JIREH_ENABLE_RUNTIME") != "1"
            or any(os.environ.get(name) for name in (
                "JIREH_RESTRICTED_ACCEPTANCE", "JIREH_POSTGRES_CI_ONLY", "JIREH_LOCAL_DEMO_ONLY"))
            or connection.alias != "default" or connection.vendor != "postgresql"
            or connection.settings_dict.get("USER") != migration_role
            or connection.settings_dict.get("NAME") in ("jireh_ci", "test_jireh_ci")
            or connection.settings_dict.get("OPTIONS", {}).get("sslmode") != "verify-full"):
        raise RestrictedInstallationError("A separate closed-runtime migration login is required")
    acl = acl_statements(customer_role=customer_role, operator_role=operator_role,
                         journal_role=journal_role, migration_role=migration_role)
    fixture_acl = fixture_acl_statements(fixture_role=fixture_role, customer_role=customer_role,
        operator_role=operator_role, journal_role=journal_role, migration_role=migration_role)
    provisioning_roles = dict(provisioner_role=provisioner_role, fixture_role=fixture_role,
        customer_role=customer_role, operator_role=operator_role,
        journal_role=journal_role, migration_role=migration_role)
    provisioning_sql = provisioning_statements(**provisioning_roles)
    provisioner_acl = provisioner_acl_statements(**provisioning_roles)
    schema = _schema()
    executor = MigrationExecutor(connection)
    if executor.migration_plan(executor.loader.graph.leaf_nodes()):
        raise RestrictedInstallationError("Apply the complete bundled schema before installing the boundary")
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(%s))",
                           ("jireh-restricted-transitions-install-v1",))
            cursor.execute("""SELECT CURRENT_USER, SESSION_USER,
                pg_catalog.current_setting('server_version_num')::integer,
                ssl, version FROM pg_catalog.pg_stat_ssl WHERE pid=pg_catalog.pg_backend_pid()""")
            current, session, version, ssl, tls = cursor.fetchone()
            if (current != migration_role or session != migration_role or version // 10000 != 16
                    or ssl is not True or tls not in ("TLSv1.2", "TLSv1.3")):
                raise RestrictedInstallationError("Migration session identity, PostgreSQL 16, and verified TLS are required")
            cursor.execute("""SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb,
                rolreplication, rolbypassrls FROM pg_catalog.pg_roles WHERE rolname=ANY(%s::text[])""", (list(roles),))
            found = {row[0]: row[1:] for row in cursor.fetchall()}
            if set(found) != set(roles) or any(any(found[name][1:]) for name in roles):
                raise RestrictedInstallationError("Six dedicated nonadministrative roles must already exist")
            if found[journal_role][0] or not all(found[name][0] for name in roles if name != journal_role):
                raise RestrictedInstallationError("The journal owner must be NOLOGIN; the other dedicated roles require LOGIN")
            cursor.execute("""SELECT pg_catalog.pg_has_role(CURRENT_USER,%s,'USAGE'),
                pg_catalog.pg_has_role(CURRENT_USER,%s,'SET'),
                EXISTS (SELECT 1 FROM pg_catalog.pg_roles h, pg_catalog.pg_roles owner
                    WHERE h.rolname=ANY(%s::text[]) AND owner.rolname=ANY(%s::text[])
                      AND pg_catalog.pg_has_role(h.oid,owner.oid,'MEMBER'))""",
                (journal_role, journal_role, [customer_role, operator_role, fixture_role, provisioner_role],
                 [migration_role, journal_role]))
            inherited, can_set, http_owner = cursor.fetchone()
            if inherited is not True or can_set is not True or http_owner:
                raise RestrictedInstallationError("Migration ownership-transfer membership is required; application/worker ownership membership is forbidden")
            cursor.execute("""SELECT c.relname, a.attname, r.rolname
                FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
                JOIN pg_catalog.pg_roles r ON r.oid=c.relowner
                WHERE n.nspname='public' AND c.relkind='r' AND c.relname=ANY(%s::text[])
                ORDER BY c.relname,a.attnum""", (list(schema),))
            columns = {}
            for table, column, owner in cursor.fetchall():
                if owner != migration_role:
                    raise RestrictedInstallationError("Reviewed application tables must belong to the migration role")
                columns.setdefault(table, []).append(column)
            if set(columns) != set(schema) or any(
                    set(columns[table]) != {column["name"] for column in data["columns"]}
                    for table, data in schema.items()):
                raise RestrictedInstallationError("Installed table columns differ from the reviewed source schema")
            # PostgreSQL requires CREATE on the containing schema during an
            # ownership transfer. The same transaction revokes it before commit.
            cursor.execute(sql.SQL('GRANT CREATE ON SCHEMA "public" TO {}').format(
                sql.Identifier(journal_role)))
            for statement in restricted_sql.installation_statements(journal_role=journal_role):
                cursor.execute(statement)
            for statement in provisioning_sql:
                cursor.execute(statement)
            for grant_set in (acl, fixture_acl, provisioner_acl):
                for statement in grant_set:
                    cursor.execute(statement)
            # Per-schema defaults add to global defaults; both must be cleared.
            # https://www.postgresql.org/docs/16/sql-alterdefaultprivileges.html
            for statement in (
                    sql.SQL('ALTER DEFAULT PRIVILEGES FOR ROLE {} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC'),
                    sql.SQL('ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA "public" '
                            'REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC')):
                cursor.execute(statement.format(sql.Identifier(migration_role)))
            cursor.execute("SELECT pg_catalog.has_schema_privilege(%s,'public','CREATE')", (journal_role,))
            if cursor.fetchone()[0]:
                raise RestrictedInstallationError("Journal-owner schema creation privilege was not removed")
    manifest = restricted_sql.manifest()
    return dict(contract_version=manifest["contract_version"], routine_count=len(manifest["routines"]),
                operation_count=len(manifest["operation_signatures"]), table_count=len(schema),
                offline_provisioning_operations=2, offline_challenge_guard_installed=True,
                installed=True, runtime_roles_verified=False, authorizes_release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("customer", "operator", "journal", "migration", "fixture", "provisioner"):
        parser.add_argument("--" + name + "-role", required=True)
    args = parser.parse_args()
    import django
    django.setup()
    try:
        result = install_boundary(**vars(args))
    except RestrictedInstallationError as error:
        parser.exit(2, str(error) + "\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
