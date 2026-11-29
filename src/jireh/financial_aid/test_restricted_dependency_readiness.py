from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.test import RequestFactory, TestCase, override_settings

from jireh.runtime import restricted_admission, restricted_probes
from jireh.runtime.restricted_config import RestrictedRuntimeConfig
from jireh.runtime.restricted_storage import build_restricted_document_backend
from jireh.schools.workspace_documents import workspace_document_upload
from . import test_final_submission as fixtures
from .models import FinancialDocument
from .synthetic_document_views import _ALLOWED_FIXTURES


@override_settings(**fixtures._FINAL_SETTINGS)
class RestrictedDependencyReadinessTests(fixtures.FinalSubmissionFixture, TestCase):
    def setUp(self):
        super().setUp()
        root = self.enterContext(TemporaryDirectory())
        self.config = RestrictedRuntimeConfig(
            surface="customer", runtime=None, origin="", rp_id="", other_origin="",
            migration_role="", journal_role="", fixture_scopes=settings.JIREH_FINANCIAL_FIXTURE_SCOPES,
            questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY,
            document_key=b"d" * 32, document_root=root, clamd_host="127.0.0.1", clamd_port=3310)
        self.document = FinancialDocument.objects.get(application=self.draft)
        build_restricted_document_backend(self.config).put(str(self.document.object_key), _ALLOWED_FIXTURES[0])
        self.enterContext(patch.object(restricted_admission, "restricted_profile_configured", return_value=True))
        self.enterContext(patch.object(restricted_admission, "protected_transition_readiness",
                                       return_value=restricted_admission.RestrictedReadiness(())))
        self.request = RequestFactory().get("/readyz/")

    def status(self, config):
        with self.settings(JIREH_RESTRICTED_CONFIG=config):
            return restricted_probes.readiness(self.request).status_code

    def test_readiness_authenticates_both_keys_in_exact_scopes_and_checks_the_private_root(self):
        with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True) as scan:
            self.assertEqual(self.status(self.config), 200)
            self.assertEqual(self.status(replace(self.config, questionnaire_key=b"q" * 32)), 503)
            self.assertEqual(self.status(replace(self.config, document_key=b"x" * 32)), 503)
            school, household, year = self.config.fixture_scopes[0]
            other_scopes = ((school, household, uuid4()), (school, uuid4(), year))
            self.assertEqual(self.status(replace(self.config, fixture_scopes=other_scopes,
                questionnaire_key=b"q" * 32, document_key=b"x" * 32)), 200)
            root = Path(self.config.document_root)
            root.chmod(0o755)
            try:
                self.assertEqual(self.status(self.config), 503)
            finally:
                root.chmod(0o700)
            self.assertTrue(all(call.args == (b"Jireh fictional readiness check\n",) for call in scan.call_args_list))
            self.assertEqual(scan.call_count, 4)
            self.assertEqual(len(list(root.iterdir())), 1)

    def test_live_scanner_outage_affects_customer_readiness_only(self):
        with patch("jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError) as connect:
            with self.settings(JIREH_RESTRICTED_CONFIG=self.config):
                self.assertTrue(restricted_admission.restricted_profile_available("customer"))
                connect.assert_not_called()
                result = restricted_probes.readiness(self.request)
                self.assertEqual(result.status_code, 503)
                self.assertEqual(result.content, b'{"status": "unavailable"}')
            connect.assert_called_once()
            with self.assertNumQueries(0):
                self.assertEqual(self.status(replace(self.config, surface="operator", fixture_scopes=(),
                    document_key=None, questionnaire_key=None, document_root=None)), 200)
            self.assertEqual(connect.call_count, 1)

    def test_restricted_upload_scanner_failure_returns_503_without_a_new_record(self):
        request = RequestFactory().post("/", data=_ALLOWED_FIXTURES[0], content_type="application/pdf",
            HTTP_X_DOCUMENT_REQUEST_KEY=str(uuid4()))
        request.user = self.scope["user"]
        request._dont_enforce_csrf_checks = True
        backend = build_restricted_document_backend(self.config)
        with patch("jireh.schools.workspace_documents._backend", return_value=backend), patch(
                "jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError):
            result = workspace_document_upload(request, *self.config.fixture_scopes[0])
        self.assertEqual(result.status_code, 503, result.content)
        self.assertEqual(result.content, b'{"detail": "Fictional storage unavailable."}')
        self.assertEqual(FinancialDocument.objects.filter(application=self.draft).count(), 1)
        self.assertEqual(len(list(Path(self.config.document_root).iterdir())), 1)
