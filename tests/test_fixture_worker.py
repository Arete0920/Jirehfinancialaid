"""Offline worker contract checks. Mock catalogs are not PostgreSQL acceptance."""
from contextlib import contextmanager
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from jireh.runtime.config import RuntimeConfig, RuntimeConfigurationError
from jireh.runtime import fixture_worker as worker
from jireh.runtime import fixture_worker_audit as audit
from jireh.runtime import fixture_worker_policy as policy
from jireh.runtime.fixture_worker_config import (
    FORBIDDEN_ENV, FixtureWorkerConfig, SETTINGS_MODULE, SCOPE_SCHEMA,
    read_fixture_worker_config, read_scopes,
)
from jireh.runtime.restricted_sql import manifest, routines
from jireh.runtime.restricted_sql.fixture_worker_grants import WORKER_GRANTS, acl_statements, privilege_inventory
from jireh.runtime.restricted_sql.role_grants import _schema


SCOPE = tuple(UUID(value) for value in (
    "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222",
    "33333333-3333-4333-8333-333333333333"))
ROLES = dict(fixture_role="fixture_worker", customer_role="fixture_customer", operator_role="fixture_operator",
             journal_role="fixture_journal", migration_role="fixture_migration")


def config():
    runtime = RuntimeConfig("unit-only-" + "s" * 60, ("worker.example.invalid",),
        "fictional_acceptance", ROLES["fixture_role"], "unit-only-db-password", "db.example.invalid", 5432, "/external/ca.pem")
    return FixtureWorkerConfig(runtime, ROLES["fixture_role"], ROLES["migration_role"], ROLES["journal_role"],
        ROLES["customer_role"], ROLES["operator_role"], (SCOPE,))


def worker_settings():
    values = dict(SETTINGS_MODULE=SETTINGS_MODULE, JIREH_FIXTURE_WORKER=True, JIREH_FIXTURE_WORKER_CONFIG=config(),
        ROOT_URLCONF=SETTINGS_MODULE, WSGI_APPLICATION=None, ASGI_APPLICATION=None,
        MIDDLEWARE=[], DATABASE_ROUTERS=[], JIREH_FINANCIAL_FIXTURE_SCOPES=(),
        JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=None, JIREH_RESTRICTED_CONFIG=None)
    values.update({name: False for name in (*policy._CUSTOMER, *policy._OPERATOR, *policy._FORBIDDEN)})
    return SimpleNamespace(**values)


class WorkerConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "scopes.json"
        self.write_scopes()
        ca = self.root / "ca.pem"
        ca.write_text("A fixture CA path, not TLS proof.\n")
        self.env = {
            "DJANGO_SETTINGS_MODULE": SETTINGS_MODULE, "JIREH_FIXTURE_WORKER": "FICTIONAL-DATA-ONLY",
            "JIREH_FIXTURE_WORKER_SCOPES_FILE": str(self.path), "JIREH_ENABLE_RUNTIME": "1",
            "JIREH_SECRET_KEY": "external-runtime-secret-" + "s" * 60,
            "JIREH_ALLOWED_HOSTS": "worker.example.invalid", "JIREH_DB_NAME": "fictional_acceptance",
            "JIREH_DB_USER": ROLES["fixture_role"], "JIREH_DB_PASSWORD": "external-worker-db-password",
            "JIREH_DB_HOST": "db.example.invalid", "JIREH_DB_SSLROOTCERT": str(ca),
            "JIREH_FIXTURE_WORKER_ROLE": ROLES["fixture_role"], "JIREH_MIGRATION_ROLE": ROLES["migration_role"],
            "JIREH_JOURNAL_ROLE": ROLES["journal_role"], "JIREH_CUSTOMER_ROLE": ROLES["customer_role"],
            "JIREH_OPERATOR_ROLE": ROLES["operator_role"],
        }

    def write_scopes(self, value=None):
        self.path.write_text(json.dumps(value or {"schema": SCOPE_SCHEMA, "scopes": [[str(item) for item in SCOPE]]}))
        self.path.chmod(0o600)

    def test_private_scope_file_is_frozen_without_financial_keys_or_secrets_in_repr(self):
        value = read_fixture_worker_config(self.env)
        self.assertEqual(value.scopes, (SCOPE,))
        self.path.write_text("changed after startup")
        self.assertEqual(value.scopes, (SCOPE,))
        for secret in ("external-worker-db-password", "external-runtime-secret", str(SCOPE[1])):
            self.assertNotIn(secret, repr(value))
        self.assertFalse(hasattr(value, "questionnaire_key"))
        self.assertFalse(hasattr(value, "document_key"))

    def test_missing_activation_identity_and_role_aliases_fail_closed(self):
        changes = [
            {"DJANGO_SETTINGS_MODULE": "jireh.runtime.settings"}, {"JIREH_FIXTURE_WORKER": "1"},
            {"JIREH_DB_NAME": "jireh_ci"}, {"JIREH_DB_NAME": "test_jireh_ci"},
            {"JIREH_DB_USER": ROLES["customer_role"]}, {"JIREH_FIXTURE_WORKER_ROLE": "postgres"},
            {"JIREH_FIXTURE_WORKER_ROLE": "pg_read_all_data"},
            {"JIREH_MIGRATION_ROLE": ROLES["fixture_role"]}, {"JIREH_CUSTOMER_ROLE": ROLES["operator_role"]},
        ]
        for values in changes:
            with self.subTest(values=values), self.assertRaises(RuntimeConfigurationError):
                read_fixture_worker_config(self.env | values)
        for name in ("JIREH_FIXTURE_WORKER", "JIREH_FIXTURE_WORKER_ROLE", "JIREH_FIXTURE_WORKER_SCOPES_FILE",
                     "JIREH_CUSTOMER_ROLE", "JIREH_OPERATOR_ROLE", "JIREH_MIGRATION_ROLE", "JIREH_JOURNAL_ROLE"):
            values = self.env.copy()
            values.pop(name)
            with self.subTest(missing=name), self.assertRaises(RuntimeConfigurationError):
                read_fixture_worker_config(values)

    def test_http_ci_and_financial_key_environment_is_rejected_before_reading_it(self):
        for name in FORBIDDEN_ENV:
            with self.subTest(name=name), self.assertRaises(RuntimeConfigurationError):
                read_fixture_worker_config(self.env | {name: "/unreadable/never-opened-secret"})

    def test_scope_shape_duplicates_canonicality_and_limits_are_rejected(self):
        raw = [str(item) for item in SCOPE]
        bad = [
            {"schema": SCOPE_SCHEMA, "scopes": []}, {"schema": "other", "scopes": [raw]},
            {"schema": SCOPE_SCHEMA, "scopes": [raw, raw]},
            {"schema": SCOPE_SCHEMA, "scopes": [raw[:2]]},
            {"schema": SCOPE_SCHEMA, "scopes": [[str(UUID(int=0)), *raw[1:]]]},
            {"schema": SCOPE_SCHEMA, "scopes": [[raw[0].replace("-", ""), *raw[1:]]]},
            {"schema": SCOPE_SCHEMA, "scopes": [raw], "scope_wildcard": True},
        ]
        for value in bad:
            self.write_scopes(value)
            with self.subTest(value=value), self.assertRaises(RuntimeConfigurationError):
                read_scopes(self.path)
        for raw in ('{"schema":"x","schema":"y","scopes":[]}', '{"schema":NaN,"scopes":[]}', "x" * 16385):
            self.path.write_text(raw)
            with self.subTest(raw=raw[:40]), self.assertRaises(RuntimeConfigurationError):
                read_scopes(self.path)

    def test_scope_permissions_owner_symlink_directory_and_source_paths_are_rejected(self):
        for mode in (0o644, 0o660, 0o700):
            self.path.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(RuntimeConfigurationError):
                read_scopes(self.path)
        self.path.chmod(0o600)
        with patch("jireh.runtime.fixture_worker_config.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(RuntimeConfigurationError):
                read_scopes(self.path)
        link = self.root / "link.json"
        link.symlink_to(self.path)
        for path in (link, self.root, Path("relative.json")):
            with self.subTest(path=path), self.assertRaises(RuntimeConfigurationError):
                read_scopes(path)
        with patch("jireh.runtime.fixture_worker_config._SOURCE_ROOT", self.root):
            with self.assertRaises(RuntimeConfigurationError):
                read_scopes(self.path)

    def test_worker_settings_bootstrap_without_financial_profile_http_or_database_connection(self):
        script = '''
import django
django.setup()
from django.conf import settings
from django.db import connections
from jireh.runtime.customer_financial_policy import financial_profile_available
from jireh.runtime.fixture_worker_policy import worker_configuration, payment_event_scope_allowed
worker_configuration()
assert settings.WSGI_APPLICATION is None and settings.ASGI_APPLICATION is None
assert settings.MIDDLEWARE == [] and settings.ALLOWED_HOSTS == []
assert __import__(settings.ROOT_URLCONF, fromlist=['urlpatterns']).urlpatterns == ()
assert not financial_profile_available()
assert settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY is None
assert not payment_event_scope_allowed(*settings.JIREH_FIXTURE_WORKER_CONFIG.scopes[0])
from django.http import Http404
from jireh.financial_aid.synthetic_settlement import _require_fixture
try:
    _require_fixture(*settings.JIREH_FIXTURE_WORKER_CONFIG.scopes[0])
except Http404:
    pass
else:
    raise AssertionError('Worker must not admit financial reconciliation')
assert connections['default'].connection is None
print('closed worker bootstrap verified')
'''
        result = subprocess.run([sys.executable, "-c", script], env=os.environ | self.env,
            text=True, capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("closed worker bootstrap verified", result.stdout)


class WorkerGrantTests(unittest.TestCase):
    def test_exact_nine_table_policy_has_only_two_insert_targets_and_lock_columns(self):
        self.assertEqual(set(WORKER_GRANTS), {
            "schools_school", "schools_academicyear", "schools_household", "financial_aid_aidapplication",
            "financial_aid_syntheticpendingpayment", "financial_aid_syntheticconsentreceipt",
            "financial_aid_syntheticprepaymenthandoff", *audit.WRITE_TABLES,
        })
        self.assertEqual({table for table, grant in WORKER_GRANTS.items() if grant.insert}, set(audit.WRITE_TABLES))
        self.assertEqual({table: grant.update for table, grant in WORKER_GRANTS.items() if grant.update},
            {"schools_school": ("updated_at",), "financial_aid_aidapplication": ("updated_at",)})
        inventory = privilege_inventory()
        for table in audit.WRITE_TABLES:
            self.assertEqual(set(inventory[table]["insert"]), {item["name"] for item in _schema()[table]["columns"]})
        self.assertEqual(inventory["schools_household"]["select"], ("id", "school_id"))

    def test_sql_does_not_grant_auth_sequences_protected_history_operations_or_http_roles(self):
        statements = acl_statements(**ROLES)
        grants = [statement for statement in statements if statement.startswith("GRANT ")]
        self.assertEqual(len(grants), 10)  # Public-schema USAGE plus nine explicit column grants.
        for statement in statements:
            self.assertTrue(statement.endswith('"fixture_worker";'))
        for statement in grants:
            self.assertNotIn("EXECUTE", statement)
            self.assertNotIn("SEQUENCE", statement)
            self.assertNotIn("auth_", statement)
            self.assertNotIn("DELETE", statement)
            self.assertNotIn("SELECT ON", statement)
            self.assertNotIn('UPDATE ("status"', statement)
        self.assertEqual(sum("REVOKE ALL PRIVILEGES ON FUNCTION" in statement for statement in statements), len(routines()))

    def test_builder_rejects_owner_http_aliases_and_identifier_injection(self):
        for name in ROLES:
            for bad in ("postgres", "fixture_worker; DROP ROLE fixture_customer", ROLES["fixture_role"]):
                if name == "fixture_role" and bad == ROLES["fixture_role"]:
                    continue
                with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                    acl_statements(**(ROLES | {name: bad}))


class WorkerAuditTests(unittest.TestCase):
    def setUp(self):
        self.config = config()
        runtime = self.config.runtime
        self.connection = MagicMock(vendor="postgresql", alias="default", in_atomic_block=True)
        self.connection.settings_dict = dict(NAME=runtime.db_name, USER=runtime.db_user, PASSWORD=runtime.db_password,
            HOST=runtime.db_host, PORT=str(runtime.db_port), OPTIONS={"sslmode": "verify-full", "sslrootcert": runtime.db_sslrootcert})
        self.role = dict(current_user=runtime.db_user, session_user=runtime.db_user, database=runtime.db_name,
            server_version=160016, ssl=True, tls_version="TLSv1.3", replication_role="origin",
            search_path="pg_catalog, public, pg_temp", login=True, roles_present=True, journal_no_login=True, schema_usage=True,
            role_membership=False, http_worker_membership=False, database_create=False, administrative=False, journal_admin=False, database_owner=False,
            schema_owner_or_create=False, object_owner=False, trigger_bypass=False, unexpected_definer=False, sequence_access=False)
        inventory = privilege_inventory()
        self.tables = []
        for table, spec in _schema().items():
            grant = inventory.get(table, {})
            self.tables.append(dict(schema="public", name=table, kind="r", table_access=False, grant_option=False,
                references=False, columns=[item["name"] for item in spec["columns"]],
                **{name: list(grant.get(name, ())) for name in ("select", "insert", "update")}))
        self.routines = []
        for routine in routines():
            if routine.signature in audit.GUARDS:
                self.routines.append(dict(signature=routine.signature, owner=ROLES["journal_role"], security_definer=False,
                    source=routine.body, language=routine.language, result_type="trigger", config=["search_path=pg_catalog, public, pg_temp"],
                    kind="f", variadic=False, argument_names=[], input_only=True, set_returning=False, strict=False,
                    planner_support=False, argument_defaults=0, volatility="v", parallel="u", leakproof=False,
                    public_execute=False, runtime_execute=False, reachable_execute=False, runtime_granted=False, runtime_grant_option=False))
        self.triggers = [dict(table=row["table"], name=row["name"], routine=row["routine_signature"], enabled="O",
            trigger_type=31, deferrable=False, initially_deferred=False, constraint=False, condition=None, arguments=0,
            columns=[], internal=False) for row in manifest()["triggers"] if row["table"] in audit.WRITE_TABLES]

    def run_audit(self):
        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (json.dumps(self.role),)
        cursor.fetchall.side_effect = [
            [(json.dumps(row),) for row in self.tables],
            [(json.dumps(row),) for row in self.routines],
            [(json.dumps(row),) for row in self.triggers],
        ]
        return audit.audit_fixture_worker(self.connection, config=self.config)

    def test_http_membership_in_worker_and_database_create_each_block_admission(self):
        for name in ("http_worker_membership", "database_create"):
            with self.subTest(name=name):
                self.role[name] = True
                self.assertEqual(self.run_audit().blocking_reasons, ("worker_role_invalid:" + name,))
                self.role[name] = False
        cursor = self.connection.cursor.return_value.__enter__.return_value
        query, parameters = cursor.execute.call_args_list[0].args
        self.assertEqual(parameters[-1], [self.config.customer_role, self.config.operator_role])
        self.assertIn("h.rolname=ANY(w.http_roles) AND pg_catalog.pg_has_role(h.oid,CURRENT_USER,'MEMBER')", query)
        self.assertIn("pg_catalog.has_database_privilege(CURRENT_USER,pg_catalog.current_database(),'CREATE')", query)

    def test_exact_mock_boundary_passes_but_is_not_database_acceptance(self):
        result = self.run_audit()
        self.assertTrue(result.worker_boundary_pass, result.blocking_reasons)
        cursor = self.connection.cursor.return_value.__enter__.return_value
        self.assertEqual(cursor.execute.call_count, 4)
        self.assertIn("pg_catalog.pg_proc", cursor.execute.call_args_list[0].args[0])
        self.assertNotIn("c.relname=ANY", cursor.execute.call_args_list[1].args[0])
        self.assertNotIn("t.tgname=", cursor.execute.call_args_list[3].args[0])

    def test_database_column_order_need_not_equal_model_field_order(self):
        for table in self.tables:
            table["columns"].reverse()
        result = self.run_audit()
        self.assertTrue(result.worker_boundary_pass, result.blocking_reasons)

    def test_wrong_connection_identity_options_and_transaction_are_rejected(self):
        for field, bad in (("vendor", "sqlite"), ("alias", "writer"), ("in_atomic_block", False)):
            old = getattr(self.connection, field)
            setattr(self.connection, field, bad)
            with self.subTest(field=field):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            setattr(self.connection, field, old)
        for field, value in (("USER", ROLES["customer_role"]), ("NAME", "test_jireh_ci"),
                             ("OPTIONS", {"sslmode": "require"})):
            prior = self.connection.settings_dict[field]
            self.connection.settings_dict[field] = value
            with self.subTest(field=field):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            self.connection.settings_dict[field] = prior

    def test_tls_login_membership_owner_admin_and_database_spoof_cannot_pass(self):
        changes = {"current_user": ROLES["journal_role"], "session_user": ROLES["migration_role"],
            "database": "jireh_ci", "server_version": 170001, "ssl": False, "tls_version": "TLSv1.1",
            "replication_role": "replica", "search_path": "untrusted, public", "login": False,
            "roles_present": False, "journal_no_login": False, "schema_usage": False, "role_membership": True,
            "administrative": True, "journal_admin": True, "database_owner": True, "schema_owner_or_create": True,
            "object_owner": True, "trigger_bypass": True, "unexpected_definer": True, "sequence_access": True}
        for name, value in changes.items():
            previous = self.role[name]
            self.role[name] = value
            with self.subTest(name=name):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            self.role[name] = previous

    def test_missing_insert_extra_auth_read_cipher_read_status_write_and_grant_option_fail(self):
        cases = [
            ("financial_aid_syntheticpaymentevent", "insert", []),
            ("auth_user", "select", ["password"]),
            ("auth_user", "update", ["is_active"]),
            ("financial_aid_syntheticquestionnairedraft", "select", ["answers_ciphertext"]),
            ("financial_aid_aidapplication", "update", ["updated_at", "status"]),
            ("schools_household", "table_access", True),
            ("financial_aid_syntheticintakewindow", "grant_option", True),
            ("financial_aid_syntheticintakewindow", "references", True),
        ]
        for table, field, value in cases:
            row = next(row for row in self.tables if row["name"] == table)
            previous = row[field]
            row[field] = value
            with self.subTest(table=table, field=field):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            row[field] = previous

    def test_unexpected_schema_relation_access_and_view_access_fail(self):
        for namespace, kind in (("extra", "r"), ("public", "v"), ("extra", "m")):
            self.tables.append(dict(schema=namespace, name="unexpected_evidence", kind=kind,
                table_access=False, grant_option=False, references=False, columns=["secret"],
                select=["secret"], insert=[], update=[]))
            with self.subTest(namespace=namespace, kind=kind):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            self.tables.pop()

    def test_guard_body_owner_search_path_execute_and_enabled_trigger_drift_fail(self):
        for field, bad in (("source", "BEGIN RETURN NEW; END;"), ("owner", ROLES["fixture_role"]),
                ("security_definer", True), ("public_execute", True), ("runtime_execute", True),
                ("config", ["search_path=public"]), ("result_type", "void")):
            old = self.routines[0][field]
            self.routines[0][field] = bad
            with self.subTest(field=field):
                self.assertFalse(self.run_audit().worker_boundary_pass)
            self.routines[0][field] = old
        self.triggers.append(self.triggers[0] | {"name": "stale_extra_worker_writer"})
        self.assertIn("worker_trigger_inventory_invalid", self.run_audit().blocking_reasons)
        self.triggers.pop()
        self.triggers[0]["enabled"] = "A"
        self.assertFalse(self.run_audit().worker_boundary_pass)

    def test_catalog_errors_and_malformed_rows_fail_without_driver_details(self):
        from django.db import DatabaseError

        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = DatabaseError("private SQL and credentials")
        result = self.run_audit()
        self.assertEqual(result.blocking_reasons, ("worker_catalog_query_failed",))
        cursor.execute.side_effect = None
        self.tables.append(self.tables[0].copy())
        self.assertEqual(self.run_audit().blocking_reasons, ("worker_catalog_evidence_invalid",))


class WorkerPermitTests(unittest.TestCase):
    def setUp(self):
        self.settings = worker_settings()
        self.connection = MagicMock(vendor="postgresql", alias="default", in_atomic_block=False)
        self.connection.atomic_blocks = []
        self.events = []

        @contextmanager
        def atomic(*, using):
            self.assertEqual(using, "default")
            self.connection.in_atomic_block = True
            self.connection.atomic_blocks.append(object())
            self.events.append("begin")
            try:
                yield
                self.events.append("commit")
            except Exception:
                self.events.append("rollback")
                raise
            finally:
                self.connection.atomic_blocks.pop()
                self.connection.in_atomic_block = False

        for target, value in (("settings", self.settings), ("connections", {"default": self.connection})):
            context = patch.object(policy, target, value)
            context.start()
            self.addCleanup(context.stop)
        context = patch.object(policy.transaction, "atomic", side_effect=atomic)
        context.start()
        self.addCleanup(context.stop)
        context = patch.object(audit, "audit_fixture_worker", return_value=audit.WorkerBoundaryAudit(()))
        self.auditor = context.start()
        self.addCleanup(context.stop)

    def test_only_audited_payment_transaction_permits_its_exact_scope(self):
        self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
        with policy.worker_transaction(SCOPE, operation="payment"):
            self.assertTrue(policy.payment_event_scope_allowed(*SCOPE))
            self.assertFalse(policy.payment_event_scope_allowed(SCOPE[0], uuid4(), SCOPE[2]))
            self.connection.atomic_blocks.append(object())
            self.assertTrue(policy.payment_event_scope_allowed(*SCOPE))
            self.connection.atomic_blocks.pop()
        self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
        self.assertEqual(self.events, ["begin", "commit"])
        self.auditor.assert_called_once_with(self.connection, config=self.settings.JIREH_FIXTURE_WORKER_CONFIG)

    def test_intake_never_opens_payment_writer_and_exception_clears_permit(self):
        with policy.worker_transaction(SCOPE, operation="intake"):
            self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
        with self.assertRaisesRegex(ValueError, "forced rollback"):
            with policy.worker_transaction(SCOPE, operation="payment"):
                self.assertTrue(policy.payment_event_scope_allowed(*SCOPE))
                raise ValueError("forced rollback")
        self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
        self.assertEqual(self.events[-1], "rollback")

    def test_bad_role_evidence_and_unlisted_scope_never_issue_permit(self):
        self.auditor.return_value = audit.WorkerBoundaryAudit(("worker_role_invalid:role_membership",))
        with self.assertRaises(policy.FixtureWorkerUnavailable):
            with policy.worker_transaction(SCOPE, operation="payment"):
                self.fail("An unaudited scope was admitted")
        self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
        self.auditor.reset_mock()
        with self.assertRaises(policy.FixtureWorkerUnavailable):
            with policy.worker_transaction((SCOPE[0], uuid4(), SCOPE[2]), operation="payment"):
                self.fail("An unlisted scope was admitted")
        self.auditor.assert_not_called()

    def test_wrong_module_http_activation_or_keys_cannot_fall_back(self):
        for name, value in (("SETTINGS_MODULE", "jireh.schools.test_settings"),
                ("JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE", True), ("JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", b"x" * 32),
                ("JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE", True), ("WSGI_APPLICATION", "jireh.runtime.wsgi.application")):
            previous = getattr(self.settings, name)
            setattr(self.settings, name, value)
            with self.subTest(name=name):
                self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))
                with self.assertRaises(policy.FixtureWorkerUnavailable):
                    policy.worker_configuration()
            setattr(self.settings, name, previous)

    def test_ordinary_writer_retains_original_financial_profile_predicate(self):
        ordinary = SimpleNamespace(SETTINGS_MODULE="jireh.schools.test_settings", JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=True)
        with patch.object(policy, "settings", ordinary), patch.dict(os.environ, {}, clear=True), \
                patch("jireh.runtime.customer_financial_policy.financial_scope_allowed", return_value=True) as allowed:
            self.assertTrue(policy.payment_event_scope_allowed(*SCOPE))
            allowed.assert_called_once_with(*SCOPE)
            ordinary.JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE = False
            self.assertFalse(policy.payment_event_scope_allowed(*SCOPE))


class WorkerCommandTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(zip(("school_id", "household_id", "academic_year_id"), SCOPE, strict=True))
        self.intake = self.scope | dict(window_id=uuid4(), version=2,
            opens_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
            closes_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.payment = self.scope | dict(attempt_id=uuid4(), event_key=uuid4(), kind="SETTLED",
            amount_cents=5500, currency="USD", original_event_id=None)

    def test_parser_requires_explicit_window_identity_version_and_times(self):
        arguments = ["intake"]
        for name, value in self.intake.items():
            arguments.extend(("--" + name.replace("_", "-"), value.isoformat() if type(value) is datetime else str(value)))
        result = vars(worker.parser().parse_args(arguments))
        self.assertEqual(result, self.intake | {"operation": "intake"})
        for name in ("window-id", "version", "opens-at", "closes-at"):
            values = arguments.copy()
            index = values.index("--" + name)
            del values[index:index + 2]
            with self.subTest(missing=name), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                worker.parser().parse_args(values)

    def test_invalid_time_amount_or_reversal_never_opens_transaction(self):
        cases = [self.intake | {"opens_at": datetime(2026, 11, 29)}, self.intake | {"version": True},
                 self.intake | {"closes_at": self.intake["opens_at"]}]
        with patch.object(worker, "worker_transaction") as transaction:
            for arguments in cases:
                with self.assertRaises(policy.FixtureWorkerUnavailable):
                    worker.append_intake_episode(**arguments)
            for change in ({"amount_cents": True}, {"currency": "usd"}, {"kind": "REVERSED"},
                           {"original_event_id": uuid4()}, {"event_key": UUID(int=0)}):
                with self.subTest(change=change), self.assertRaises(policy.FixtureWorkerUnavailable):
                    worker.append_payment_event(**(self.payment | change))
            transaction.assert_not_called()

    def test_intake_exact_retry_returns_original_and_conflict_never_rewrites(self):
        expected = {name: self.intake[name] for name in ("academic_year_id", "version", "opens_at", "closes_at")}
        prior = SimpleNamespace(pk=self.intake["window_id"], **expected)
        Window = MagicMock()
        Window.objects.filter.return_value.first.return_value = prior
        with patch.object(worker, "worker_transaction"), patch.object(worker, "_lock_scope") as lock, \
                patch.object(worker, "_models", return_value=(None, None, None, Window, None)):
            self.assertIs(worker.append_intake_episode(**self.intake), prior)
            lock.assert_called_once_with(SCOPE, active_school=True)
            Window.assert_not_called()
            with self.assertRaises(policy.FixtureWorkerUnavailable):
                worker.append_intake_episode(**(self.intake | {"version": 3}))
            Window.assert_not_called()

    def test_new_intake_uses_normal_model_save_and_explicit_identity(self):
        Window = MagicMock()
        Window.objects.filter.return_value.first.return_value = None
        with patch.object(worker, "worker_transaction") as transaction, patch.object(worker, "_lock_scope"), \
                patch.object(worker, "_models", return_value=(None, None, None, Window, None)):
            self.assertIs(worker.append_intake_episode(**self.intake), Window.return_value)
        transaction.assert_called_once_with(SCOPE, operation="intake")
        self.assertEqual(Window.call_args.kwargs["id"], self.intake["window_id"])
        Window.return_value.save.assert_called_once_with(force_insert=True, using="default")

    def test_payment_preserves_existing_writer_event_key_and_exact_arguments(self):
        Pending = MagicMock()
        Pending.objects.filter.return_value.exists.return_value = True
        writer = MagicMock(return_value=SimpleNamespace(pk=uuid4(), event_key=self.payment["event_key"]))
        module = SimpleNamespace(record_fictional_payment_event=writer)
        with patch.object(worker, "worker_transaction") as transaction, patch.object(worker, "_lock_scope") as lock, \
                patch.object(worker, "_models", return_value=(None, None, None, None, Pending)), \
                patch.dict(sys.modules, {"jireh.financial_aid.synthetic_settlement": module}):
            self.assertIs(worker.append_payment_event(**self.payment), writer.return_value)
        transaction.assert_called_once_with(SCOPE, operation="payment")
        lock.assert_called_once_with(SCOPE, active_school=False)
        writer.assert_called_once_with(**{key: value for key, value in self.payment.items() if key not in self.scope})
        self.assertNotIn("id", writer.call_args.kwargs)

    def test_attempt_outside_exact_scope_never_calls_writer(self):
        Pending = MagicMock()
        Pending.objects.filter.return_value.exists.return_value = False
        writer = MagicMock()
        with patch.object(worker, "worker_transaction"), patch.object(worker, "_lock_scope"), \
                patch.object(worker, "_models", return_value=(None, None, None, None, Pending)), \
                patch.dict(sys.modules, {"jireh.financial_aid.synthetic_settlement": SimpleNamespace(record_fictional_payment_event=writer)}):
            with self.assertRaises(policy.FixtureWorkerUnavailable):
                worker.append_payment_event(**self.payment)
        writer.assert_not_called()
        Pending.objects.filter.assert_called_once_with(pk=self.payment["attempt_id"], application__school_id=SCOPE[0],
            application__household_id=SCOPE[1], application__academic_year_id=SCOPE[2])


if __name__ == "__main__":
    unittest.main()
