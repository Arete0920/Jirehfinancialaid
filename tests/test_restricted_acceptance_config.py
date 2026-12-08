"""Restricted acceptance configuration; no target infrastructure certification."""
from importlib import import_module
import json
from pathlib import Path
import tempfile
import unittest
from uuid import UUID

from jireh.runtime.config import RuntimeConfigurationError


class RestrictedAcceptanceConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.questionnaire = root / "questionnaire.key"
        self.document = root / "document.key"
        for path, value in ((self.questionnaire, b"q" * 32), (self.document, b"d" * 32)):
            path.write_bytes(value)
            path.chmod(0o600)
        self.storage = root / "documents"
        self.storage.mkdir(mode=0o700)
        ca = root / "ca.pem"
        ca.write_text("fixture CA path; not TLS evidence\n")
        self.scope = ("11111111-1111-4111-8111-111111111111",
                      "22222222-2222-4222-8222-222222222222",
                      "33333333-3333-4333-8333-333333333333")
        self.manifest = root / "fictional-fixtures.json"
        self.manifest.write_text(json.dumps({"schema": "jireh-restricted-fixtures-v1", "submitted_aid": [],
                                             "saved_need": None, "legacy_income_review": False}))
        self.manifest.chmod(0o600)
        self.env = {
            "JIREH_ENABLE_RUNTIME": "1", "JIREH_SECRET_KEY": "external-secret-" + "s" * 60,
            "JIREH_ALLOWED_HOSTS": "families.example.invalid",
            "JIREH_DB_NAME": "fictional_acceptance", "JIREH_DB_USER": "fixture_customer",
            "JIREH_DB_PASSWORD": "external-database-password", "JIREH_DB_HOST": "db.example.invalid",
            "JIREH_DB_SSLROOTCERT": str(ca),
            "JIREH_RESTRICTED_ACCEPTANCE": "FICTIONAL-DATA-ONLY",
            "JIREH_RESTRICTED_CUSTOMER_ORIGIN": "https://families.example.invalid",
            "JIREH_RESTRICTED_OPERATOR_ORIGIN": "https://operations.example.invalid",
            "JIREH_MIGRATION_ROLE": "fixture_migration", "JIREH_JOURNAL_ROLE": "fixture_journal",
            "JIREH_PROVISIONER_ROLE": "fixture_provisioner",
            "JIREH_RESTRICTED_FIXTURE_SCOPES": json.dumps([self.scope]),
            "JIREH_RESTRICTED_FIXTURES_FILE": str(self.manifest),
            "JIREH_QUESTIONNAIRE_KEY_FILE": str(self.questionnaire),
            "JIREH_DOCUMENT_KEY_FILE": str(self.document),
            "JIREH_DOCUMENT_ROOT": str(self.storage),
            "JIREH_CLAMD_HOST": "127.0.0.1", "JIREH_CLAMD_PORT": "3310",
            "JIREH_RESTRICTED_OPERATOR_IDS": "[101, 202]",
        }

    def reader(self):
        try:
            return import_module("jireh.runtime.restricted_config").read_restricted_config
        except ImportError:
            self.fail("Restricted acceptance configuration reader is missing")

    def read(self, surface="customer", changes=None):
        values = self.env | (changes or {})
        return self.reader()(surface=surface, env=values)

    def test_customer_requires_external_keys_storage_and_exact_fixture_scope(self):
        config = self.read()
        self.assertEqual(config.origin, "https://families.example.invalid")
        self.assertEqual(config.rp_id, "families.example.invalid")
        self.assertEqual(config.fixture_scopes, (tuple(UUID(value) for value in self.scope),))
        self.assertEqual(config.document_root, str(self.storage))
        self.assertEqual(config.questionnaire_key, b"q" * 32)
        self.assertEqual(config.document_key, b"d" * 32)
        for private in ("external-database-password", "external-secret-", "qqqq", "dddd"):
            self.assertNotIn(private, repr(config))

    def test_durable_customer_requires_dedicated_login_and_no_fixture_inputs(self):
        from jireh.runtime.restricted_config import DURABLE_CUSTOMER_MODE
        from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX

        env = self.env | {"JIREH_RESTRICTED_ACCEPTANCE": DURABLE_CUSTOMER_MODE,
                          "JIREH_DB_USER": DURABLE_CUSTOMER_ROLE_PREFIX + "acceptance"}
        fixture_names = ("JIREH_RESTRICTED_FIXTURE_SCOPES", "JIREH_RESTRICTED_FIXTURES_FILE")
        for name in fixture_names:
            env.pop(name)
        config = self.reader()(surface="customer", env=env)
        self.assertTrue(config.durable_scope)
        self.assertEqual(config.fixture_scopes, ())
        self.assertIsNone(config.fixture_manifest)
        self.assertEqual(config.questionnaire_key, b"q" * 32)
        self.assertFalse(self.read().durable_scope)
        for changes in ({"JIREH_DB_USER": "fixture_customer"}, {"JIREH_RESTRICTED_ACCEPTANCE": "FICTIONAL-DATA-ONLY"},
                        *({name: self.env[name]} for name in fixture_names)):
            with self.subTest(changes=changes), self.assertRaises(RuntimeConfigurationError):
                self.reader()(surface="customer", env=env | changes)
        with self.assertRaises(RuntimeConfigurationError):
            self.read(changes={"JIREH_DB_USER": DURABLE_CUSTOMER_ROLE_PREFIX + "acceptance"})
        with self.assertRaises(RuntimeConfigurationError):
            self.reader()(surface="operator", env=env)

    def test_opt_in_and_every_customer_dependency_are_required(self):
        for name in (
            "JIREH_RESTRICTED_ACCEPTANCE", "JIREH_RESTRICTED_CUSTOMER_ORIGIN",
            "JIREH_RESTRICTED_OPERATOR_ORIGIN", "JIREH_MIGRATION_ROLE", "JIREH_JOURNAL_ROLE", "JIREH_PROVISIONER_ROLE",
            "JIREH_RESTRICTED_FIXTURE_SCOPES", "JIREH_QUESTIONNAIRE_KEY_FILE",
            "JIREH_RESTRICTED_FIXTURES_FILE",
            "JIREH_DOCUMENT_KEY_FILE", "JIREH_DOCUMENT_ROOT", "JIREH_CLAMD_HOST", "JIREH_CLAMD_PORT",
        ):
            values = self.env.copy()
            values.pop(name)
            with self.subTest(name=name), self.assertRaises(RuntimeConfigurationError):
                self.reader()(surface="customer", env=values)
        with self.assertRaises(RuntimeConfigurationError):
            self.read(changes={"JIREH_RESTRICTED_ACCEPTANCE": "1"})

    def test_origin_host_rp_aliases_and_co_mounted_origins_are_rejected(self):
        for origin in (
            "http://families.example.invalid", "https://families.example.invalid:443",
            "https://families.example.invalid/", "https://families.example.invalid/path",
            "https://user@families.example.invalid", "https://Families.example.invalid",
            "https://127.0.0.1", "https://localhost", "https://families.example.invalid?x=1",
        ):
            with self.subTest(origin=origin), self.assertRaises(RuntimeConfigurationError):
                self.read(changes={"JIREH_RESTRICTED_CUSTOMER_ORIGIN": origin})
        for changes in (
            {"JIREH_RESTRICTED_OPERATOR_ORIGIN": self.env["JIREH_RESTRICTED_CUSTOMER_ORIGIN"]},
            {"JIREH_ALLOWED_HOSTS": "families.example.invalid,operations.example.invalid"},
            {"JIREH_ALLOWED_HOSTS": "operations.example.invalid"},
        ):
            with self.subTest(changes=changes), self.assertRaises(RuntimeConfigurationError):
                self.read(changes=changes)

    def test_ci_demo_settings_and_role_reuse_are_rejected(self):
        for changes in (
            {"JIREH_POSTGRES_CI_ONLY": "1"}, {"JIREH_LOCAL_DEMO_ONLY": "YES-SYNTHETIC-ONLY"},
            {"DJANGO_SETTINGS_MODULE": "jireh.schools.test_settings"},
            {"JIREH_DB_NAME": "jireh_ci"}, {"JIREH_DB_NAME": "test_jireh_ci"},
            {"JIREH_DB_USER": "jireh_ci"}, {"JIREH_MIGRATION_ROLE": "fixture_customer"},
            {"JIREH_JOURNAL_ROLE": "fixture_migration"}, {"JIREH_JOURNAL_ROLE": "unsafe role"},
            {"JIREH_PROVISIONER_ROLE": "fixture_customer"}, {"JIREH_PROVISIONER_ROLE": "fixture_journal"},
            {"JIREH_PROVISIONER_ROLE": "postgres"}, {"JIREH_PROVISIONER_ROLE": "pg_read_all_data"},
        ):
            with self.subTest(changes=changes), self.assertRaises(RuntimeConfigurationError):
                self.read(changes=changes)

    def test_private_key_and_storage_fail_closed_without_fallback(self):
        self.questionnaire.chmod(0o644)
        with self.assertRaises(RuntimeConfigurationError):
            self.read()
        self.questionnaire.chmod(0o600)
        self.document.write_bytes(b"q" * 32)
        with self.assertRaises(RuntimeConfigurationError):
            self.read()
        self.document.write_bytes(b"short")
        with self.assertRaises(RuntimeConfigurationError):
            self.read()
        self.document.write_bytes(b"d" * 32)
        self.storage.chmod(0o755)
        with self.assertRaises(RuntimeConfigurationError):
            self.read()
        self.storage.chmod(0o700)
        for changes in (
            {"JIREH_DOCUMENT_ROOT": "relative/documents"},
            {"JIREH_DOCUMENT_ROOT": str(self.storage / "missing")},
            {"JIREH_DOCUMENT_KEY_FILE": str(self.storage / "missing.key")},
            {"JIREH_CLAMD_HOST": "scanner.example.invalid"},
            {"JIREH_CLAMD_HOST": "192.0.2.1"}, {"JIREH_CLAMD_PORT": "0"},
            {"JIREH_CLAMD_UNIX_SOCKET": str(self.storage / "missing.sock")},
        ):
            with self.subTest(changes=changes), self.assertRaises(RuntimeConfigurationError):
                self.read(changes=changes)

    def test_fixture_scopes_are_canonical_nonempty_bounded_and_unique(self):
        bad = ([], [self.scope, self.scope], [[*self.scope[:2], "0" * 32]],
               [[*self.scope[:2], "00000000-0000-0000-0000-000000000000"]],
               [[*self.scope[:2], 12]], [self.scope[:2]], [self.scope] * 101)
        for scopes in bad:
            with self.subTest(scopes=scopes), self.assertRaises(RuntimeConfigurationError):
                self.read(changes={"JIREH_RESTRICTED_FIXTURE_SCOPES": json.dumps(scopes)})

    def test_operator_is_separate_and_does_not_load_financial_keys(self):
        self.questionnaire.unlink()
        self.document.unlink()
        config = self.read("operator", {"JIREH_ALLOWED_HOSTS": "operations.example.invalid"})
        self.assertEqual(config.origin, "https://operations.example.invalid")
        self.assertEqual(config.rp_id, "operations.example.invalid")
        self.assertEqual(config.operator_ids, (101, 202))
        self.assertIsNone(config.questionnaire_key)
        self.assertIsNone(config.document_key)
        self.assertIsNone(config.preparation)
        for ids in ("[]", "[101]", "[101,101]", "[true,202]", "[0,202]", "[101,{}]"):
            with self.subTest(ids=ids), self.assertRaises(RuntimeConfigurationError):
                self.read("operator", {"JIREH_ALLOWED_HOSTS": "operations.example.invalid",
                                       "JIREH_RESTRICTED_OPERATOR_IDS": ids})

    def test_operator_preparation_accepts_only_explicit_fictional_candidate(self):
        proposal = {"operator_id": 101, "candidate": {
            "code": "synthetic-restricted", "name": "Fictional acceptance school",
            "timezone": "Etc/UTC", "idempotency_key": self.scope[0],
        }}
        changes = {"JIREH_ALLOWED_HOSTS": "operations.example.invalid",
                   "JIREH_RESTRICTED_PREPARATION": json.dumps(proposal)}
        config = self.read("operator", changes)
        self.assertEqual(config.preparation[0], 101)
        self.assertEqual(config.preparation[1].code, "synthetic-restricted")
        for bad in (
            proposal | {"operator_id": 303},
            proposal | {"candidate": proposal["candidate"] | {"code": "live-school"}},
            proposal | {"candidate": proposal["candidate"] | {"is_active": True}},
        ):
            with self.subTest(proposal=bad), self.assertRaises(RuntimeConfigurationError):
                self.read("operator", changes | {"JIREH_RESTRICTED_PREPARATION": json.dumps(bad)})


if __name__ == "__main__":
    unittest.main()
