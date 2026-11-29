"""Offline contract checks; mock catalogs do not establish PostgreSQL acceptance."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

from jireh.runtime.config import RuntimeConfig, RuntimeConfigurationError
from jireh.runtime import provisioner_admission as admission
from jireh.runtime import provisioner_audit as audit
from jireh.runtime import provisioner_client as client
from jireh.runtime.provisioner_http_audit import audit_http_provisioner_boundary
from jireh.runtime.provisioner_config import (
    FORBIDDEN_ENV, ProvisionerConfig, ProvisioningActor, SCHEMA, SETTINGS_MODULE,
    private_json, read_provisioner_config,
)
from jireh.runtime.restricted_sql import routines
from jireh.runtime.restricted_sql.provisioning import installation_statements, manifest
from jireh.runtime.restricted_sql.provisioning.grants import acl_statements, inventory
from jireh.runtime.restricted_sql.provisioning.operations import OPERATIONS, PROOF_APPEND, PROVISION
from jireh.runtime.restricted_sql.provisioning.challenge_guard import SIGNATURE as CHALLENGE_GUARD, routine as challenge_guard
from jireh.runtime.restricted_sql.role_grants import _schema
from jireh.schools.school_setup_preflight import SchoolSetupCandidate


ROLES = dict(provisioner_role="fixture_provisioner", migration_role="fixture_migration", journal_role="fixture_journal",
    customer_role="fixture_customer", operator_role="fixture_operator", fixture_role="fixture_worker")
IDS = tuple(UUID(f"{value:08x}-1111-4111-8111-{value:012x}") for value in range(1, 6))
PAYLOAD = dict(code="synthetic-provisioner-fixture", name="Synthetic Caf\u00e9", timezone="Etc/UTC", idempotency_key=str(IDS[2]))
REFERENCE = "SYNTHETIC-PROVISIONER-FIXTURE"


def config():
    runtime = RuntimeConfig("unit-only-" + "s" * 60, ("operator.example.invalid",), "fictional_acceptance",
        ROLES["provisioner_role"], "unit-only-db-password", "db.example.invalid", 5432, "/external/ca.pem")
    return ProvisionerConfig(runtime=runtime, **ROLES, setup_id=IDS[0], preparation_id=IDS[1],
        candidate=SchoolSetupCandidate(**PAYLOAD), authorization_reference=REFERENCE,
        origin="https://operator.example.invalid", rp_id="operator.example.invalid",
        proposer=ProvisioningActor(31, "a" * 64, IDS[3]), approver=ProvisioningActor(32, "b" * 64, IDS[4]))


def configured_settings():
    value = config()
    fields = dict(SETTINGS_MODULE=SETTINGS_MODULE, JIREH_OFFLINE_PROVISIONER=True, JIREH_PROVISIONER_CONFIG=value,
        ROOT_URLCONF=SETTINGS_MODULE, WSGI_APPLICATION=None, ASGI_APPLICATION=None, MIDDLEWARE=[], DATABASE_ROUTERS=[],
        JIREH_RESTRICTED_CONFIG=None, JIREH_FIXTURE_WORKER=False, JIREH_OPERATOR_PREPARATION_ACCEPTANCE=False,
        JIREH_FINANCIAL_FIXTURE_SCOPES=(), JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=None,
        JIREH_BOOTSTRAP_OPERATOR_IDS=tuple(actor.user_id for actor in value.actors))
    fields.update({name: name in admission._ENABLED for name in (*admission._CUSTOMER, *admission._OPERATOR, *admission._FORBIDDEN)})
    return SimpleNamespace(**fields)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "provisioner.json"
        value = config()
        self.raw = dict(schema=SCHEMA, setup_id=str(value.setup_id), preparation_id=str(value.preparation_id),
            candidate=PAYLOAD, authorization_reference=REFERENCE, operator_origin=value.origin,
            proposer=dict(user_id=value.proposer.user_id, credential_digest=value.proposer.credential_digest, proof_id=str(value.proposer.proof_id)),
            approver=dict(user_id=value.approver.user_id, credential_digest=value.approver.credential_digest, proof_id=str(value.approver.proof_id)))
        self.write(self.raw)
        ca = self.root / "ca.pem"
        ca.write_text("Unit fixture path only; no TLS connection is tested here.\n")
        self.env = dict(DJANGO_SETTINGS_MODULE=SETTINGS_MODULE, JIREH_OFFLINE_PROVISIONER="FICTIONAL-DATA-ONLY",
            JIREH_PROVISIONER_CONFIG_FILE=str(self.path), JIREH_ENABLE_RUNTIME="1", JIREH_SECRET_KEY="runtime-fixture-" + "s" * 60,
            JIREH_ALLOWED_HOSTS="operator.example.invalid", JIREH_DB_NAME="fictional_acceptance",
            JIREH_DB_USER=ROLES["provisioner_role"], JIREH_DB_PASSWORD="unit-only-db-password",
            JIREH_DB_HOST="db.example.invalid", JIREH_DB_SSLROOTCERT=str(ca),
            JIREH_PROVISIONER_ROLE=ROLES["provisioner_role"], JIREH_MIGRATION_ROLE=ROLES["migration_role"],
            JIREH_JOURNAL_ROLE=ROLES["journal_role"], JIREH_CUSTOMER_ROLE=ROLES["customer_role"],
            JIREH_OPERATOR_ROLE=ROLES["operator_role"], JIREH_FIXTURE_WORKER_ROLE=ROLES["fixture_role"])

    def write(self, raw):
        self.path.write_text(json.dumps(raw))
        self.path.chmod(0o600)

    def test_frozen_exact_scope_and_canonical_candidate_digest(self):
        value = read_provisioner_config(self.env)
        self.assertEqual(value.payload, PAYLOAD)
        expected = json.dumps(["jireh.school-setup-intent.v1", *PAYLOAD.values()], ensure_ascii=True, separators=(",", ":"))
        self.assertEqual(value.candidate_json, expected)
        self.assertEqual(value.candidate_digest, sha256(expected.encode("ascii")).hexdigest())
        self.path.write_text("changed after startup")
        self.assertEqual(value.payload, PAYLOAD)
        self.assertNotIn("unit-only-db-password", repr(value))
        self.assertNotIn(REFERENCE, repr(value))
        self.assertFalse(hasattr(value, "document_key"))

    def test_exact_role_settings_scope_and_origin_are_required(self):
        changes = [{"DJANGO_SETTINGS_MODULE": "jireh.schools.postgres_test_settings"},
            {"JIREH_OFFLINE_PROVISIONER": "1"}, {"JIREH_DB_NAME": "jireh_ci"}, {"JIREH_DB_NAME": "test_jireh_ci"},
            {"JIREH_DB_USER": ROLES["operator_role"]}, {"JIREH_PROVISIONER_ROLE": "postgres"},
            {"JIREH_PROVISIONER_ROLE": "pg_read_all_data"}, {"JIREH_MIGRATION_ROLE": ROLES["provisioner_role"]},
            {"JIREH_ALLOWED_HOSTS": "other.example.invalid"}]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(RuntimeConfigurationError):
                read_provisioner_config(self.env | change)
        for name in ("JIREH_PROVISIONER_CONFIG_FILE", "JIREH_PROVISIONER_ROLE", "JIREH_MIGRATION_ROLE",
                     "JIREH_JOURNAL_ROLE", "JIREH_CUSTOMER_ROLE", "JIREH_OPERATOR_ROLE", "JIREH_FIXTURE_WORKER_ROLE"):
            environment = self.env.copy()
            del environment[name]
            with self.subTest(missing=name), self.assertRaises(RuntimeConfigurationError):
                read_provisioner_config(environment)

    def test_other_profiles_financial_keys_and_extra_frozen_fields_are_rejected(self):
        for name in (*FORBIDDEN_ENV, "JIREH_FIXTURE_WORKER"):
            with self.subTest(name=name), self.assertRaises(RuntimeConfigurationError):
                read_provisioner_config(self.env | {name: "/never-read-private-data"})
        changes = [dict(schema="other"), dict(setup_id=str(UUID(int=0))), dict(authorization_reference="REAL-REFERENCE"),
            dict(operator_origin="http://operator.example.invalid"), dict(operator_origin="https://operator.example.invalid:443"),
            dict(approver=self.raw["proposer"]), dict(proposer=self.raw["proposer"] | {"user_id": True}),
            dict(candidate=PAYLOAD | {"is_active": True}), dict(activation=True)]
        for change in changes:
            self.write(self.raw | change)
            with self.subTest(change=change), self.assertRaises(RuntimeConfigurationError):
                read_provisioner_config(self.env)

    def test_private_bounded_json_rejects_duplicate_keys_symlinks_permissions_and_source_paths(self):
        for raw in ('{"schema":"x","schema":"y"}', '{"value":NaN}', "x" * 16385):
            self.path.write_text(raw)
            with self.assertRaises(RuntimeConfigurationError):
                private_json(self.path)
        self.write(self.raw)
        for mode in (0o644, 0o660, 0o700):
            self.path.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(RuntimeConfigurationError):
                private_json(self.path)
        self.path.chmod(0o600)
        link = self.root / "symlink.json"
        link.symlink_to(self.path)
        for path in (link, self.root, Path("relative.json")):
            with self.subTest(path=path), self.assertRaises(RuntimeConfigurationError):
                private_json(path)
        with patch("jireh.runtime.provisioner_config._ROOT", self.root), self.assertRaises(RuntimeConfigurationError):
            private_json(self.path)
        with patch("jireh.runtime.provisioner_config.os.geteuid", return_value=os.geteuid() + 1), self.assertRaises(RuntimeConfigurationError):
            private_json(self.path)

    def test_settings_start_without_http_keys_financial_admission_or_a_database_connection(self):
        script = """
import django
django.setup()
from django.conf import settings
from django.db import connections
from jireh.runtime.provisioner_admission import configuration
from jireh.runtime.customer_financial_policy import financial_profile_available
from jireh.schools.demo_setup_intents import _require_setup_context
from django.core.exceptions import PermissionDenied
configuration()
assert settings.WSGI_APPLICATION is None and settings.ASGI_APPLICATION is None
assert settings.MIDDLEWARE == [] and settings.ALLOWED_HOSTS == []
assert __import__(settings.ROOT_URLCONF, fromlist=['urlpatterns']).urlpatterns == ()
assert not financial_profile_available()
assert settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY is None
assert not settings.JIREH_FIRST_DIRECTOR_BOOTSTRAP_ENABLED
try:
    _require_setup_context(None, privileged=True)
except PermissionDenied:
    pass
else:
    raise AssertionError('Legacy test-only setup admission was broadened')
assert connections['default'].connection is None
print('closed provisioner bootstrap verified')
"""
        result = subprocess.run([sys.executable, "-c", script], env=os.environ | self.env,
            text=True, capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("closed provisioner bootstrap verified", result.stdout)


class SourceAndGrantTests(unittest.TestCase):
    def test_explicit_provisioner_acl_has_no_raw_provisioning_identity_or_session_writes(self):
        grants = inventory()
        self.assertEqual(len(grants), 8)
        self.assertEqual({table for table, grant in grants.items() if grant["insert"]}, {"schools_operatorwebauthnchallenge"})
        self.assertEqual(grants["auth_user"]["update"], ("last_login",))
        self.assertEqual(grants["schools_schoolsetupintent"]["update"], ("id",))
        self.assertEqual(grants["schools_operatorwebauthnactionintent"]["update"], ("updated_at",))
        self.assertEqual(grants["schools_school"]["update"], ())
        self.assertEqual(grants["schools_syntheticschoolprovisioningreceipt"]["update"], ())
        for table in _schema():
            if "session" in table or table.startswith("financial_aid_") or table in ("auth_permission", "auth_user_user_permissions", "auth_user_groups"):
                self.assertNotIn(table, grants)
        sql = "\n".join(acl_statements(**ROLES))
        for table in _schema():
            self.assertIn(f'REVOKE ALL PRIVILEGES ON TABLE "public"."{table}" FROM "fixture_provisioner";', sql)
        self.assertNotIn("CREATE ROLE", sql)
        self.assertNotIn("SET ROLE", sql)
        self.assertEqual(len(inventory(owner=True)), 8)

    def test_two_private_functions_have_source_derived_pins_and_original_guard_provenance(self):
        source = manifest(provisioner_role=ROLES["provisioner_role"])
        self.assertEqual(len(source["routines"]), 10)
        self.assertEqual(len(source["triggers"]), 8)
        self.assertEqual(source["operation_signatures"], [routine.signature for routine in OPERATIONS])
        sql = "\n".join(installation_statements(**ROLES))
        self.assertEqual(sql.count("CREATE OR REPLACE FUNCTION"), 3)
        self.assertEqual(sql.count("SECURITY DEFINER\nSET search_path = pg_catalog, public, pg_temp;"), 3)
        for routine in OPERATIONS:
            self.assertEqual(source["routines"][routine.signature]["source_sha256"], sha256(routine.body.encode()).hexdigest())
            self.assertIn(f'GRANT EXECUTE ON FUNCTION {routine.signature} TO "fixture_provisioner";', sql)
            self.assertIn(f'REVOKE ALL PRIVILEGES ON FUNCTION {routine.signature} FROM PUBLIC, "fixture_provisioner", "fixture_customer", "fixture_operator", "fixture_worker";', sql)
        captured = json.loads(files("jireh.runtime.restricted_sql.provisioning").joinpath("guard_sources.json").read_text())
        source_root = Path(__import__("jireh.runtime.provisioner_config", fromlist=["__file__"]).__file__).parents[3]
        for row in captured["guards"]:
            path = source_root / row["source_file"]
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), row["source_file_sha256"])
            self.assertIn(row["body"], path.read_text())
            pin = source["routines"]["public." + row["name"] + "()"]
            self.assertEqual(pin["source_sha256"], sha256(row["body"].encode()).hexdigest())
            self.assertEqual(pin["owner_role"], "migration")
            self.assertIsNone(pin["search_path"])
            self.assertFalse(pin["security_definer"])

    def test_action_completion_guard_pins_explicit_role_isolation_and_current_binding(self):
        guard = challenge_guard(provisioner_role=ROLES["provisioner_role"])
        source = manifest(provisioner_role=ROLES["provisioner_role"])
        self.assertEqual(sha256(guard.body.encode()).hexdigest(), source["routines"][CHALLENGE_GUARD]["source_sha256"])
        self.assertIn("SESSION_USER::text<>'fixture_provisioner'", guard.body)
        self.assertIn("current_setting('transaction_isolation')<>'read committed'", guard.body)
        self.assertIn("WHERE challenge_id=OLD.id AND action IN ('SCHOOL_SETUP_PROPOSE','SCHOOL_SETUP_APPROVE')", guard.body)
        self.assertTrue(guard.security_definer)
        self.assertEqual(guard.volatility, "v")
        self.assertFalse(source["routines"][CHALLENGE_GUARD]["runtime_execute"])
        self.assertNotEqual(guard.body, challenge_guard(provisioner_role="another_provisioner").body)

    def test_sql_binds_existing_digest_domain_and_derives_atomic_inactive_writes(self):
        for routine in OPERATIONS:
            self.assertIn("'jireh-privileged-school-setup-action-v1'", routine.body)
            self.assertIn("pg_catalog.decode('00','hex')", routine.body)
            self.assertIn("v_last.id<>p_preparation_id", routine.body)
            self.assertNotIn("EXECUTE ", routine.body)
        self.assertIn("v_challenge.closed_at IS NOT NULL OR v_challenge.verified_at IS NOT NULL", PROOF_APPEND.body)
        self.assertIn("v_credential.revoked_at IS NOT NULL", PROOF_APPEND.body)
        self.assertIn("v_proposal.operator_id,v_proposal.action,v_proposal.payload_digest", PROVISION.body)
        self.assertIn("v_approval.operator_id,v_approval.action,v_approval.payload_digest", PROVISION.body)
        self.assertIn("v_credential.revoked_at IS NOT NULL", PROVISION.body)
        self.assertIn("GET DIAGNOSTICS v_changed=ROW_COUNT", PROVISION.body)
        self.assertIn("IF v_changed<>2", PROVISION.body)
        self.assertIn("VALUES (v_school_id,v_now,v_now,v_code,v_name,v_timezone,false)", PROVISION.body)
        self.assertIn("pg_catalog.gen_random_uuid()", PROVISION.body)
        self.assertLess(PROVISION.body.index("SET consumed_at=v_now"), PROVISION.body.index("INSERT INTO public.schools_school("))
        self.assertLess(PROVISION.body.index("INSERT INTO public.schools_school("), PROVISION.body.index("INSERT INTO public.schools_syntheticschoolprovisioningreceipt"))


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.config = config()
        value = self.config.runtime
        self.connection = MagicMock(vendor="postgresql", alias="default", in_atomic_block=True)
        self.connection.settings_dict = dict(NAME=value.db_name, USER=value.db_user, PASSWORD=value.db_password,
            HOST=value.db_host, PORT=str(value.db_port), OPTIONS={"sslmode": "verify-full", "sslrootcert": value.db_sslrootcert})
        self.role = dict(current_user=value.db_user, session_user=value.db_user, database=value.db_name,
            server_version=160016, ssl=True, tls_version="TLSv1.3", replication_role="origin", search_path="pg_catalog, public, pg_temp",
            login=True, roles_present=True, journal_no_login=True, schema_usage=True, role_membership=False,
            reverse_runtime_membership=False, administrative=False, journal_admin=False, database_owner=False, database_create=False,
            schema_owner_or_create=False, object_owner=False, trigger_bypass=False, unexpected_definer=False, sequence_access=False)
        grants = inventory()
        self.tables = [dict(schema="public", name=table, kind="r", table_access=False, grant_option=False, references=False,
            columns=[column["name"] for column in spec["columns"]],
            **{operation: list(grants.get(table, {}).get(operation, ())) for operation in ("select", "insert", "update")})
            for table, spec in _schema().items()]
        source = manifest(provisioner_role=ROLES["provisioner_role"])
        captured = json.loads(files("jireh.runtime.restricted_sql.provisioning").joinpath("guard_sources.json").read_text())
        bodies = {routine.signature: routine.body for routine in (*routines(), *OPERATIONS,
            challenge_guard(provisioner_role=ROLES["provisioner_role"]))}
        bodies.update({"public." + row["name"] + "()": row["body"] for row in captured["guards"]})
        self.routines = [dict(signature=signature, owner=ROLES[pin["owner_role"] + "_role"], security_definer=pin["security_definer"],
            source=bodies[signature], language=pin["language"], result_type=pin["result_type"],
            config=None if pin["search_path"] is None else ["search_path=" + ", ".join(pin["search_path"])],
            kind="f", variadic=False, argument_names=pin["argument_names"], input_only=True, set_returning=pin["set_returning"], strict=False,
            planner_support=False, argument_defaults=0, volatility=pin["volatility"], parallel="u", leakproof=False,
            public_execute=pin["public_execute"], runtime_execute=pin["runtime_execute"], reachable_execute=pin["runtime_execute"],
            runtime_granted=pin["runtime_granted"], runtime_grant_option=False) for signature, pin in source["routines"].items()]
        self.triggers = [dict(table=row["table"], name=row["name"], routine=row["routine_signature"], enabled="O",
            trigger_type=row["trigger_type"], deferrable=False, initially_deferred=False, constraint=False, condition=None, arguments=0,
            columns=row.get("update_columns", []), internal=False) for row in source["triggers"]]
        self.private = [dict(signature=signature, grants=[
            dict(role=ROLES["journal_role"], grantable=False),
            *([dict(role=ROLES["provisioner_role"], grantable=False)] if signature != CHALLENGE_GUARD else [])])
            for signature in (*source["operation_signatures"], CHALLENGE_GUARD)]

    def run_audit(self):
        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (json.dumps(self.role),)
        cursor.fetchall.side_effect = [[(json.dumps(row),) for row in values]
            for values in (self.tables, self.routines, self.triggers, self.private)]
        return audit.audit_provisioner(self.connection, config=self.config)

    def test_exact_mock_boundary_passes_without_claiming_pg_acceptance(self):
        result = self.run_audit()
        self.assertTrue(result.ready, result.blocking_reasons)
        cursor = self.connection.cursor.return_value.__enter__.return_value
        role_sql = cursor.execute.call_args_list[0].args[0]
        self.assertIn("pg_catalog.pg_has_role(r.oid,CURRENT_USER,'MEMBER')", role_sql)
        self.assertIn("pg_catalog.pg_has_role(r.oid,j.oid,'MEMBER')", role_sql)
        self.assertIn("has_database_privilege(CURRENT_USER,pg_catalog.current_database(),'CREATE')", role_sql)
        self.assertNotIn("c.relname=ANY", cursor.execute.call_args_list[1].args[0])
        self.assertNotIn("t.tgname=", cursor.execute.call_args_list[3].args[0])

    def test_current_session_role_tls_admin_owner_and_reachability_fail_closed(self):
        changes = dict(current_user=ROLES["journal_role"], session_user=ROLES["operator_role"], database="jireh_ci", server_version=170001,
            ssl=False, tls_version="TLSv1.1", replication_role="replica", search_path="untrusted, public", login=False, roles_present=False,
            journal_no_login=False, schema_usage=False, role_membership=True, reverse_runtime_membership=True, administrative=True,
            journal_admin=True, database_owner=True, database_create=True, schema_owner_or_create=True, object_owner=True,
            trigger_bypass=True, unexpected_definer=True, sequence_access=True)
        for name, value in changes.items():
            prior = self.role[name]
            self.role[name] = value
            with self.subTest(name=name):
                self.assertFalse(self.run_audit().ready)
            self.role[name] = prior
        for name, value in (("vendor", "sqlite"), ("alias", "writer"), ("in_atomic_block", False)):
            prior = getattr(self.connection, name)
            setattr(self.connection, name, value)
            with self.subTest(name=name):
                self.assertFalse(self.run_audit().ready)
            setattr(self.connection, name, prior)
        self.connection.settings_dict["OPTIONS"] = {"sslmode": "require"}
        self.assertFalse(self.run_audit().ready)

    def test_raw_provisioning_auth_authority_and_every_session_privilege_are_denied(self):
        cases = [("schools_school", "insert", ["id"]), ("schools_school", "update", ["is_active"]),
            ("schools_syntheticschoolprovisioningreceipt", "insert", ["id"]),
            ("schools_operatorwebauthnactionintent", "insert", ["id"]),
            ("schools_operatorwebauthnactionintent", "update", ["updated_at", "consumed_at"]),
            ("auth_user", "update", ["last_login", "is_superuser"]),
            ("auth_user_user_permissions", "select", ["permission_id"]),
            ("schools_operatorwebauthncredential", "update", ["sign_count", "updated_at", "enrollment_verified_at"])]
        cases.extend((table, "select", ["session_key"]) for table in
            ("django_session", "schools_restrictedcustomersession", "schools_restrictedoperatorsession"))
        for table, field, value in cases:
            row = next((row for row in self.tables if row["name"] == table), None)
            added = row is None
            if added:
                row = dict(schema="public", name=table, kind="r", table_access=False, grant_option=False,
                    references=False, columns=["session_key", "session_data", "expire_date"], select=[], insert=[], update=[])
                self.tables.append(row)
            old = row[field]
            row[field] = value
            with self.subTest(table=table, field=field):
                self.assertFalse(self.run_audit().ready)
            row[field] = old
            if added:
                self.tables.remove(row)
        self.tables.append(dict(schema="other", name="session_view", kind="v", columns=["key"],
            table_access=False, grant_option=False, references=False, select=["key"], insert=[], update=[]))
        self.assertFalse(self.run_audit().ready)

    def test_pinned_source_property_drift_and_extra_enabled_trigger_are_denied(self):
        for index, changes in ((0, dict(source="BEGIN RETURN NEW; END;", owner=ROLES["provisioner_role"], security_definer=True,
                config=["search_path=public"], public_execute=False)),
            (next(index for index, row in enumerate(self.routines) if row["signature"] == PROVISION.signature),
                dict(source="BEGIN RETURN NULL; END;", owner=ROLES["migration_role"], security_definer=False,
                public_execute=True, runtime_granted=False, argument_defaults=1, set_returning=True, result_type="text"))):
            for name, value in changes.items():
                prior = self.routines[index][name]
                self.routines[index][name] = value
                with self.subTest(index=index, name=name):
                    self.assertFalse(self.run_audit().ready)
                self.routines[index][name] = prior
        self.triggers.append(self.triggers[0] | {"name": "stale_extra_provisioner_writer"})
        self.assertIn("provisioner_trigger_inventory_invalid", self.run_audit().blocking_reasons)

    def test_catalog_errors_are_neutral_and_malformed_rows_deny(self):
        from django.db import DatabaseError

        cursor = self.connection.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = DatabaseError("private SQL and credentials")
        self.assertEqual(self.run_audit().blocking_reasons, ("provisioner_catalog_query_failed",))
        cursor.execute.side_effect = None
        self.tables.append(self.tables[0].copy())
        self.assertFalse(self.run_audit().ready)

    def test_undisclosed_execute_grantee_or_grant_option_blocks_private_functions(self):
        for name in ("PUBLIC", ROLES["operator_role"], "unrelated_login"):
            self.private[0]["grants"].append(dict(role=name, grantable=False))
            with self.subTest(name=name):
                self.assertFalse(self.run_audit().ready)
            self.private[0]["grants"].pop()
        self.private[0]["grants"][1]["grantable"] = True
        self.assertFalse(self.run_audit().ready)

    def test_http_extension_requires_exact_role_pins_and_no_operation_execute(self):
        current = SimpleNamespace(runtime=replace(self.config.runtime, db_user=ROLES["operator_role"]),
            migration_role=ROLES["migration_role"], journal_role=ROLES["journal_role"], surface="operator")
        signatures = {routine.signature for routine in OPERATIONS}
        rows = [row | (dict(runtime_execute=False, reachable_execute=False, runtime_granted=False)
            if row["signature"] in signatures else {}) for row in self.routines]

        def check(role=ROLES["provisioner_role"]):
            cursor = self.connection.cursor.return_value.__enter__.return_value
            cursor.fetchall.side_effect = [[(json.dumps(row),) for row in values] for values in (rows, self.triggers, self.private)]
            return audit_http_provisioner_boundary(self.connection, config=current, provisioner_role=role)

        result = check()
        self.assertTrue(result.ready, result.blocking_reasons)
        for role in (None, "", ROLES["operator_role"], "another_provisioner"):
            with self.subTest(role=role):
                self.assertFalse(check(role).ready)
        row = next(row for row in rows if row["signature"] in signatures)
        row["reachable_execute"] = True
        self.assertFalse(check().ready)
        row["reachable_execute"] = False
        self.triggers[:] = [row for row in self.triggers if row["routine"] != CHALLENGE_GUARD]
        self.assertFalse(check().ready)

    def test_http_readiness_refuses_missing_extension_even_when_main_boundary_passes(self):
        from jireh.runtime.restricted_admission import protected_transition_readiness

        current = SimpleNamespace(provisioner_role=ROLES["provisioner_role"])
        with patch("jireh.runtime.restricted_transition_audit.audit_restricted_transition_boundary",
                   return_value=SimpleNamespace(blocking_reasons=())), \
             patch("jireh.runtime.provisioner_http_audit.audit_http_provisioner_boundary",
                   return_value=SimpleNamespace(blocking_reasons=("provisioner_trigger_inventory_invalid",))) as extension:
            result = protected_transition_readiness(config=current)
        self.assertFalse(result.ready)
        self.assertEqual(result.blocking_reasons, ("provisioner_trigger_inventory_invalid",))
        self.assertEqual(extension.call_args.kwargs, dict(config=current, provisioner_role=ROLES["provisioner_role"]))


class AdmissionAndClientTests(unittest.TestCase):
    def setUp(self):
        self.settings = configured_settings()
        self.connection = MagicMock(vendor="postgresql", alias="default", in_atomic_block=True)
        self.connection.atomic_blocks = [object()]
        self.settings_patch = patch.object(admission, "settings", self.settings)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.connections_patch = patch.object(admission, "connections", {"default": self.connection})
        self.connections_patch.start()
        self.addCleanup(self.connections_patch.stop)

    def command(self, stage="provision", actor_id=None):
        value = admission._Command(self.settings.JIREH_PROVISIONER_CONFIG, self.connection, stage, actor_id)
        token = admission._command.set(value)
        self.addCleanup(admission._command.reset, token)
        return value

    def test_marker_alone_or_financial_http_misconfiguration_cannot_enable_context(self):
        self.assertIs(admission.configuration(), self.settings.JIREH_PROVISIONER_CONFIG)
        with self.assertRaises(admission.ProvisionerUnavailable):
            admission._active()
        for name, bad in (("JIREH_PROVISIONER_CONFIG", None), ("JIREH_SYNTHETIC_QUESTIONNAIRE_KEY", b"x" * 32),
                         ("WSGI_APPLICATION", "jireh.runtime.wsgi.application"), ("JIREH_FIRST_DIRECTOR_BOOTSTRAP_ENABLED", True)):
            old = getattr(self.settings, name)
            setattr(self.settings, name, bad)
            with self.subTest(name=name), self.assertRaises(admission.ProvisionerUnavailable):
                admission.configuration()
            setattr(self.settings, name, old)

    def test_begin_and_provision_require_exact_configured_actor_action_payload_and_proofs(self):
        command = self.command("begin", self.settings.JIREH_PROVISIONER_CONFIG.proposer.user_id)
        value = command.config
        actor = SimpleNamespace(pk=value.proposer.user_id)
        with patch.object(admission, "_digest", return_value="fixture-digest"):
            self.assertIs(admission.guard_begin(operator=actor, credential_digest=value.proposer.credential_digest,
                action="SCHOOL_SETUP_PROPOSE", digest="fixture-digest"), command)
            for change in (dict(action="DIRECTOR_PROPOSE"), dict(action="SCHOOL_SETUP_APPROVE"),
                           dict(credential_digest=value.approver.credential_digest), dict(digest="other"),
                           dict(operator=SimpleNamespace(pk=value.approver.user_id))):
                values = dict(operator=actor, credential_digest=value.proposer.credential_digest,
                    action="SCHOOL_SETUP_PROPOSE", digest="fixture-digest") | change
                with self.subTest(change=change), self.assertRaises(admission.ProvisionerUnavailable):
                    admission.guard_begin(**values)
        command.stage, command.actor_id = "provision", None
        values = dict(proposer=actor, approver=SimpleNamespace(pk=value.approver.user_id), payload=value.payload,
            proposal_proof_id=value.proposer.proof_id, approval_proof_id=value.approver.proof_id,
            authorization_reference=value.authorization_reference)
        self.assertIs(admission.provision_context(**values), command)
        for change in (dict(payload=value.payload | {"is_active": True}), dict(approval_proof_id=value.proposer.proof_id),
                       dict(authorization_reference="SYNTHETIC-OTHER")):
            with self.subTest(change=change), self.assertRaises(admission.ProvisionerUnavailable):
                admission.provision_context(**(values | change))

    def test_both_model_validated_proofs_must_share_the_root_transaction_before_sql(self):
        command = self.command()
        with patch.object(admission, "_audit") as check, patch.object(admission, "_digest", return_value="fixture-digest"):
            with admission.provision_transaction(command):
                with self.assertRaises(admission.ProvisionerUnavailable):
                    admission.operation_context(final=True)
                for actor, action in zip(command.config.actors, ("SCHOOL_SETUP_PROPOSE", "SCHOOL_SETUP_APPROVE"), strict=True):
                    account = SimpleNamespace(pk=actor.user_id)
                    self.assertIs(admission.guard_consume(account=account, intent_id=actor.proof_id, action=action, digest="fixture-digest"), command)
                    intent = SimpleNamespace(pk=actor.proof_id, operator_id=actor.user_id, action=action, consumed_at=object(), full_clean=MagicMock())
                    admission.defer_consumption(command, intent)
                    intent.full_clean.assert_called_once_with()
                    with self.assertRaises(admission.ProvisionerUnavailable):
                        admission.guard_consume(account=account, intent_id=actor.proof_id, action=action, digest="fixture-digest")
                self.assertIs(admission.operation_context(final=True), command)
                original = self.connection.atomic_blocks[0]
                self.connection.atomic_blocks[0] = object()
                with self.assertRaises(admission.ProvisionerUnavailable):
                    admission.operation_context(final=True)
                self.connection.atomic_blocks[0] = original
            self.assertEqual(command.deferred_proofs, set())
            self.assertIsNone(command.root_transaction)
            self.assertEqual(check.call_count, 2)

    def test_context_requires_real_default_pg_and_is_cleared_after_error(self):
        self.connection.in_atomic_block = False
        self.connection.atomic_blocks = []

        @contextmanager
        def atomic(*, using):
            self.assertEqual(using, "default")
            self.connection.in_atomic_block = True
            self.connection.atomic_blocks.append(object())
            try:
                yield
            finally:
                self.connection.atomic_blocks.pop()
                self.connection.in_atomic_block = False

        with patch.object(admission.transaction, "atomic", atomic), patch.object(admission, "_audit"), patch.object(admission, "_scope"):
            with self.assertRaisesRegex(RuntimeError, "bounded test"):
                with admission.command_context("provision"):
                    raise RuntimeError("bounded test")
            self.assertIsNone(admission._command.get())
            self.connection.vendor = "sqlite"
            with self.assertRaises(admission.ProvisionerUnavailable):
                with admission.command_context("provision"):
                    pass

    def test_typed_operation_executes_parameterized_on_the_default_transaction_only(self):
        self.connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (IDS[3],)
        args = (IDS[3], 31, IDS[4], IDS[0], IDS[1], "SCHOOL_SETUP_PROPOSE", REFERENCE,
                "a" * 64, "operator.example.invalid", "https://operator.example.invalid")
        with patch.object(client, "connections", {"default": self.connection}):
            self.assertEqual(client._execute(PROOF_APPEND, args), IDS[3])
            cursor = self.connection.cursor.return_value.__enter__.return_value
            query, parameters = cursor.execute.call_args.args
            query = query.as_string()
            self.assertEqual(parameters, args)
            self.assertNotIn(REFERENCE, query)
            self.assertEqual(query.count("%s::"), 10)
            with self.assertRaises(admission.ProvisionerUnavailable):
                client._execute(replace(PROOF_APPEND, name="unreviewed_operation"), args)
            for invalid in ((str(IDS[3]), *args[1:]), (args[0], True, *args[2:]), (*args[:-1], "x" * 4097)):
                with self.assertRaises(admission.ProvisionerUnavailable):
                    client._execute(PROOF_APPEND, invalid)
            self.connection.in_atomic_block = False
            with self.assertRaises(admission.ProvisionerUnavailable):
                client._execute(PROOF_APPEND, args)


if __name__ == "__main__":
    unittest.main()
