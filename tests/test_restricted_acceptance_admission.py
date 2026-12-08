"""Restricted startup and HTTP contracts; no database, TLS or scanner evidence."""
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_restricted_acceptance_config as fixtures


class RestrictedAcceptanceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.RestrictedAcceptanceConfigTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = Path(__file__).resolve().parents[1]

    def run_profile(self, surface, code, *, durable=False):
        module = "jireh.runtime.restricted_settings" if surface == "customer" else "jireh.runtime.restricted_operator_settings"
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("JIREH_") and key != "DJANGO_SETTINGS_MODULE"}
        env.update(self.fixture.env)
        if durable:
            from jireh.runtime.restricted_config import DURABLE_CUSTOMER_MODE
            from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX

            env["JIREH_RESTRICTED_ACCEPTANCE"] = DURABLE_CUSTOMER_MODE
            env["JIREH_DB_USER"] = DURABLE_CUSTOMER_ROLE_PREFIX + "acceptance"
            env.pop("JIREH_RESTRICTED_FIXTURE_SCOPES")
            env.pop("JIREH_RESTRICTED_FIXTURES_FILE")
        env.update(PYTHONPATH=str(self.root / "src"), DJANGO_SETTINGS_MODULE=module)
        if surface == "operator":
            env["JIREH_ALLOWED_HOSTS"] = "operations.example.invalid"
            env["JIREH_DB_USER"] = "fixture_operator"
            env.pop("JIREH_QUESTIONNAIRE_KEY_FILE")
            env.pop("JIREH_DOCUMENT_KEY_FILE")
        result = subprocess.run([sys.executable, "-c", code], env=env, cwd=self.root,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_two_profiles_have_exact_origins_secure_sessions_and_no_co_mounting(self):
        code = """
import json, django
django.setup()
from django.conf import settings
from django.db import connection, DatabaseError
from django.urls import resolve, Resolver404
from unittest.mock import patch
from jireh.runtime.restricted_admission import restricted_profile_configured, restricted_profile_available
c = settings.JIREH_RESTRICTED_CONFIG
with patch.object(connection, 'cursor', side_effect=DatabaseError('Uninstalled target')):
    admitted = restricted_profile_available(c.surface)
paths = {}
for path in ('/customer/', '/operations/', '/operations/preparation/', '/admin/'):
    try:
        resolve(path)
        paths[path] = True
    except Resolver404:
        paths[path] = False
print(json.dumps({
    'surface': c.surface, 'hosts': settings.ALLOWED_HOSTS, 'origin': c.origin,
    'csrf_origins': settings.CSRF_TRUSTED_ORIGINS, 'paths': paths,
    'configured': restricted_profile_configured(c.surface),
    'admitted': admitted,
    'other_surface': restricted_profile_configured('operator' if c.surface == 'customer' else 'customer'),
    'cookie': settings.SESSION_COOKIE_NAME, 'cookie_domain': settings.SESSION_COOKIE_DOMAIN,
    'sessions': settings.SESSION_ENGINE,
    'secure': [settings.SESSION_COOKIE_SECURE, settings.SESSION_COOKIE_HTTPONLY,
               settings.CSRF_COOKIE_SECURE, settings.CSRF_COOKIE_HTTPONLY, settings.SECURE_SSL_REDIRECT],
    'db': {key: settings.DATABASES['default'][key] for key in ('ENGINE','NAME','USER','OPTIONS')},
    'routers': settings.DATABASE_ROUTERS,
    'forbidden': [getattr(settings, name, False) for name in (
        'JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE', 'JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE',
        'JIREH_SYNTHETIC_SUBMISSION_ONLY', 'JIREH_FIRST_DIRECTOR_BOOTSTRAP_ENABLED',
        'JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED', 'JIREH_EMAIL_DELIVERY_ENABLED')],
    'financial_key_present': hasattr(settings, 'JIREH_SYNTHETIC_QUESTIONNAIRE_KEY'),
}))
"""
        profiles = {surface: self.run_profile(surface, code) for surface in ("customer", "operator")}
        for surface, result in profiles.items():
            with self.subTest(surface=surface):
                host = "families.example.invalid" if surface == "customer" else "operations.example.invalid"
                self.assertEqual(result["hosts"], [host])
                self.assertEqual(result["origin"], "https://" + host)
                self.assertEqual(result["csrf_origins"], [])
                self.assertTrue(result["configured"])
                self.assertFalse(result["admitted"])
                self.assertFalse(result["other_surface"])
                self.assertEqual(result["secure"], [True] * 5)
                self.assertEqual(result["sessions"], "jireh.runtime.restricted_" + surface + "_sessions")
                self.assertIsNone(result["cookie_domain"])
                self.assertTrue(result["cookie"].startswith("__Host-"))
                self.assertEqual(result["db"]["ENGINE"], "django.db.backends.postgresql")
                self.assertEqual(result["db"]["NAME"], "fictional_acceptance")
                self.assertEqual(result["db"]["OPTIONS"]["sslmode"], "verify-full")
                self.assertEqual(result["routers"], [])
                self.assertEqual(result["forbidden"], [False] * 6)
                self.assertFalse(result["paths"]["/admin/"])
                self.assertEqual(result["paths"]["/customer/"], surface == "customer")
                self.assertEqual(result["paths"]["/operations/"], surface == "operator")
                self.assertEqual(result["paths"]["/operations/preparation/"], surface == "operator")
                self.assertEqual(result["financial_key_present"], surface == "customer")
        self.assertNotEqual(profiles["customer"]["cookie"], profiles["operator"]["cookie"])

    def test_durable_profile_loads_without_fixture_registry_and_remains_catalog_gated(self):
        code = """
import json, django, os
django.setup()
from django.conf import settings
from django.db import connection, DatabaseError
from django.test import Client
from unittest.mock import patch
from jireh.runtime.restricted_admission import restricted_profile_configured, restricted_profile_available
from jireh.runtime.customer_financial_policy import durable_scope_mode
c = settings.JIREH_RESTRICTED_CONFIG
with patch.object(connection, 'cursor', side_effect=DatabaseError('Uninstalled target')):
    admitted = restricted_profile_available('customer')
    response = Client(HTTP_HOST=c.rp_id).get('/customer/', secure=True)
configured = restricted_profile_configured('customer')
with patch.dict(os.environ, {'JIREH_RESTRICTED_ACCEPTANCE': 'FICTIONAL-DATA-ONLY'}):
    wrong_mode = restricted_profile_configured('customer')
with patch.dict(os.environ, {'JIREH_RESTRICTED_FIXTURE_SCOPES': '[]'}):
    mixed = restricted_profile_configured('customer')
print(json.dumps({'configured': configured, 'durable': durable_scope_mode(), 'admitted': admitted,
    'status': response.status_code, 'wrong_mode': wrong_mode, 'mixed': mixed,
    'scopes': c.fixture_scopes, 'manifest': c.fixture_manifest,
    'assessment_fixtures': settings.JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES,
    'tax_enabled': settings.JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE,
    'contributor_enabled': settings.JIREH_SYNTHETIC_CONTRIBUTOR_ACCEPTANCE,
    'geographic_awards': settings.JIREH_SYNTHETIC_GEOGRAPHIC_AWARD_ACCEPTANCE}))
"""
        result = self.run_profile("customer", code, durable=True)
        self.assertEqual(result, {"configured": True, "durable": True, "admitted": False,
            "status": 503, "wrong_mode": False, "mixed": False, "scopes": [], "manifest": None,
            "assessment_fixtures": {}, "tax_enabled": False, "contributor_enabled": False,
            "geographic_awards": False})

    def test_missing_transition_boundary_blocks_all_nonprobe_traffic_before_session_access(self):
        code = """
import json, django
django.setup()
from unittest.mock import patch
from django.conf import settings
from django.db import connection, DatabaseError
from django.test import Client
from jireh.runtime.restricted_admission import restricted_readiness
c = settings.JIREH_RESTRICTED_CONFIG
client = Client(enforce_csrf_checks=True, HTTP_HOST=c.rp_id)
responses = {}
with patch.object(connection, 'cursor', side_effect=DatabaseError('Uninstalled target')):
    for method, path in (('get','/healthz/'), ('get','/readyz/'), ('get','/customer/'),
                         ('post','/customer/family/sign-in/'), ('post','/operations/preparation/'),
                         ('get','/operations/'), ('get','/missing/')):
        response = getattr(client, method)(path, secure=True)
        responses[method + ' ' + path] = [response.status_code, response.json(), response.get('Cache-Control')]
    blockers = restricted_readiness(c.surface).blocking_reasons
print(json.dumps({'responses': responses, 'blockers': blockers}))
"""
        for surface in ("customer", "operator"):
            with self.subTest(surface=surface):
                result = self.run_profile(surface, code)
                self.assertIn("transition_catalog_query_failed", result["blockers"])
                for route, response in result["responses"].items():
                    status, body, cache = response
                    self.assertEqual(status, 200 if route == "get /healthz/" else 503)
                    self.assertEqual(body, {"status": "alive" if status == 200 else "unavailable"})
                    self.assertIn("no-store", cache)

    def test_cross_origin_host_aliases_and_settings_mutations_do_not_admit_requests(self):
        code = """
import json, django
django.setup()
from django.conf import settings
from django.test import Client, override_settings
from jireh.runtime.restricted_admission import restricted_profile_configured
c = settings.JIREH_RESTRICTED_CONFIG
client = Client()
statuses = []
for host, origin in ((c.rp_id.upper(), None), (c.rp_id + ':443', None),
                     (c.other_origin.removeprefix('https://'), None), (c.rp_id, c.other_origin)):
    headers = {'HTTP_HOST': host}
    if origin is not None: headers['HTTP_ORIGIN'] = origin
    statuses.append(client.get('/healthz/', secure=True, **headers).status_code)
mutations = []
module = settings.SETTINGS_MODULE
for values in ({'ROOT_URLCONF': 'jireh.runtime.urls'}, {'DEBUG': True},
               {'SESSION_ENGINE': 'django.contrib.sessions.backends.signed_cookies'},
               {'JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE': True},
               {'SECURE_PROXY_SSL_HEADER': ('HTTP_X_FORWARDED_PROTO','https')},
               {'JIREH_RESTRICTED_WRITABLE': True}):
    with override_settings(SETTINGS_MODULE=module, **values):
        mutations.append(restricted_profile_configured(c.surface))
print(json.dumps({'statuses': statuses, 'mutations': mutations}))
"""
        for surface in ("customer", "operator"):
            with self.subTest(surface=surface):
                result = self.run_profile(surface, code)
                self.assertEqual(result["statuses"], [400, 400, 400, 403])
                # An invented writable flag is ignored and never grants admission.
                self.assertEqual(result["mutations"], [False, False, False, False, False, True])

    def test_each_wsgi_entry_forces_its_own_profile(self):
        code = """
import importlib, json, os
from unittest.mock import patch
entries = {}
for name, expected in (
    ('jireh.runtime.restricted_wsgi','jireh.runtime.restricted_settings'),
    ('jireh.runtime.restricted_operator_wsgi','jireh.runtime.restricted_operator_settings'),
    ('jireh.runtime.wsgi','jireh.runtime.settings')):
    os.environ['DJANGO_SETTINGS_MODULE'] = 'jireh.schools.test_settings'
    with patch('django.core.wsgi.get_wsgi_application', return_value=object()) as build:
        module = importlib.import_module(name)
        entries[name] = os.environ['DJANGO_SETTINGS_MODULE'] == expected and build.call_count == 1
print(json.dumps(entries))
"""
        result = self.run_profile("customer", code)
        self.assertEqual(len(result), 3)
        self.assertTrue(all(result.values()))


if __name__ == "__main__":
    unittest.main()
