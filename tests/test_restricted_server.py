"""Server launch contract only; self-signed fixture files are not target TLS evidence."""
from datetime import datetime, timedelta, timezone
from importlib import import_module, metadata
from pathlib import Path
import ssl
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from jireh.runtime.config import RuntimeConfigurationError
import test_restricted_acceptance_config as fixtures


class RestrictedServerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RestrictedAcceptanceConfigTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        root = Path(self.fixture.directory.name)
        self.key_file, self.cert_file = root / "tls.key", root / "tls.pem"
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture.example.invalid")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
                .not_valid_after(now + timedelta(hours=1)).sign(key, hashes.SHA256()))
        self.key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.key_file.chmod(0o600)
        self.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.env = self.fixture.env | {"JIREH_BIND": "127.0.0.1:8443",
            "JIREH_TLS_CERTFILE": str(self.cert_file), "JIREH_TLS_KEYFILE": str(self.key_file)}

    def module(self):
        try:
            return import_module("jireh.runtime.restricted_server")
        except ImportError:
            self.fail("Pinned restricted application server launcher is missing")

    def command(self, surface="customer", changes=None):
        module = self.module()
        with patch.object(module, "version", return_value="27.0.1"):
            return module.server_command(surface, env=self.env | (changes or {}))

    def test_exact_wsgi_direct_tls_and_config_are_selected_without_secrets_in_argv(self):
        for surface, app in (("customer", "jireh.runtime.restricted_wsgi:application"),
                             ("operator", "jireh.runtime.restricted_operator_wsgi:application")):
            changes = {"DJANGO_SETTINGS_MODULE": "jireh.schools.test_settings"}
            if surface == "operator":
                changes["JIREH_ALLOWED_HOSTS"] = "operations.example.invalid"
            command = self.command(surface, changes)
            self.assertEqual(command[:3], [sys.executable, "-m", "gunicorn"])
            self.assertEqual(command[-1], app)
            for option, value in (("--config", "python:jireh.runtime.restricted_server"),
                                  ("--bind", "127.0.0.1:8443"), ("--worker-class", "sync"),
                                  ("--http-parser", "python"), ("--forwarded-allow-ips", ""),
                                  ("--certfile", str(self.cert_file)), ("--keyfile", str(self.key_file))):
                self.assertEqual(command[command.index(option) + 1], value)
            self.assertIn("--no-control-socket", command)
            for secret in (self.env["JIREH_SECRET_KEY"], self.env["JIREH_DB_PASSWORD"], "test_settings"):
                self.assertNotIn(secret, " ".join(command))

    def test_no_default_bind_tls_or_environment_config_override(self):
        for name in ("JIREH_BIND", "JIREH_TLS_CERTFILE", "JIREH_TLS_KEYFILE"):
            with self.subTest(name=name), self.assertRaises(RuntimeConfigurationError):
                self.command(changes={name: ""})
        for bind in ("localhost:8443", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:08443",
                     "unix:/tmp/socket", "127.0.0.1:8443,0.0.0.0:443"):
            with self.subTest(bind=bind), self.assertRaises(RuntimeConfigurationError):
                self.command(changes={"JIREH_BIND": bind})
        with self.assertRaises(RuntimeConfigurationError):
            self.command(changes={"GUNICORN_CMD_ARGS": "--reload --access-logfile -"})
        self.key_file.chmod(0o644)
        with self.assertRaises(RuntimeConfigurationError):
            self.command()
        self.key_file.chmod(0o600)
        self.cert_file.write_text("not a certificate")
        with self.assertRaises(RuntimeConfigurationError):
            self.command()

    def test_missing_or_different_server_version_is_rejected(self):
        module = self.module()
        for version in ("23.0.0", "27.0.0", "27.0.1.post1"):
            with self.subTest(version=version), patch.object(module, "version", return_value=version):
                with self.assertRaisesRegex(RuntimeConfigurationError, "Gunicorn 27.0.1"):
                    module.server_command("customer", env=self.env)
        with patch.object(module, "version", side_effect=metadata.PackageNotFoundError("gunicorn")):
            with self.assertRaisesRegex(RuntimeConfigurationError, "Gunicorn 27.0.1"):
                module.server_command("customer", env=self.env)

    def test_fixed_server_settings_keep_logs_minimal_and_proxy_headers_untrusted(self):
        module = self.module()
        self.assertEqual(module.secure_scheme_headers, {})
        from gunicorn.config import ForwarderHeaders
        self.assertEqual(ForwarderHeaders.validator(module.forwarder_headers), [])
        self.assertIsNone(module.accesslog)
        self.assertFalse(module.proxy_protocol)
        self.assertFalse(module.reload)
        self.assertFalse(module.preload_app)
        context = module.ssl_context(None, lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER))
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_pinned_server_parses_its_actual_configuration_and_wsgi_application(self):
        command = self.command()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("JIREH_") and key != "DJANGO_SETTINGS_MODULE"}
        env.update(self.env)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        result = subprocess.run([*command[:-1], "--check-config", command[-1]],
                                env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
