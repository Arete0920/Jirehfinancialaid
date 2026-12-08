from contextlib import ExitStack, contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.db import connection
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings

from jireh.runtime import restricted_admission, restricted_probes
from jireh.runtime.restricted_config import RestrictedRuntimeConfig
from jireh.runtime.restricted_storage import build_restricted_document_backend
from jireh.runtime.restricted_fixtures import (
    MAX_SUPPORTING_DOCUMENT_BYTES, SUPPORTING_DOCUMENT_CATEGORY, _manifest,
)
from jireh.runtime.config import RuntimeConfigurationError
from jireh.schools.models import HouseholdAccess
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin
from jireh.schools.workspace_documents import workspace_document_sample, workspace_document_upload
from . import test_final_submission as fixtures
from .models import FinancialDocument
from .synthetic_application_review import read_fictional_application_review
from .synthetic_document_views import _ALLOWED_FIXTURES, _fictional_pdf
from .synthetic_tax_income import (
    FictionalFilingUnit, FictionalIncomeReturn, FictionalSchedule1, FictionalTaxIncomePack,
)
from .synthetic_tax_wage_documents import CATEGORY, _forms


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


class RestrictedTaxIngestionFixture(fixtures.FinalSubmissionFixture):
    def save_answers(self, revision):
        if revision == 0:
            self.answers["household"] = {"members": [{"member_id": self.policy.member_ids[0],
                "role": "ADULT", "relationship": "PARENT_GUARDIAN", "resides_in_household": True,
                "financial_contributor": True, "student_link_id": None}]}
        return super().save_answers(revision)

    def setUp(self):
        super().setUp()
        self.ids = tuple(self.scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        self.config = RestrictedRuntimeConfig(surface="customer", runtime=None,
            origin="", rp_id="", other_origin="", migration_role="", journal_role="",
            fixture_scopes=(self.ids,), questionnaire_key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY,
            document_key=b"d" * 32, document_root=self.enterContext(TemporaryDirectory()),
            clamd_host="127.0.0.1", clamd_port=3310)
        school, household, year = self.ids
        unit = FictionalFilingUnit("SINGLE", (UUID(self.policy.member_ids[0]),), ((4567890,),),
            FictionalIncomeReturn(4567900, 0, 4567900, 0, 4567900),
            FictionalSchedule1(0, 0, 0, 0), 0, 0)
        self.pack = FictionalTaxIncomePack(school, household, year, self.draft.pk, 2025, (unit,))
        self.forms = _forms(self.pack)
        self.backend = build_restricted_document_backend(self.config)
        original = FinancialDocument.objects.get(application=self.draft)
        self.backend.put(str(original.object_key), _ALLOWED_FIXTURES[0])

    @contextmanager
    def restricted_intake(self, *, actual_login=False, **overrides):
        with ExitStack() as stack:
            values = {"JIREH_RESTRICTED_CONFIG": self.config, "JIREH_SYNTHETIC_TAX_WAGE_PACK": self.pack,
                      "JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE": True} | overrides
            stack.enter_context(self.settings(**values))
            for module in (restricted_admission.__name__, "jireh.financial_aid.synthetic_tax_wage_documents",
                           "jireh.runtime.customer_contributor_sessions"):
                stack.enter_context(patch(module + ".restricted_profile_requested", return_value=True))
            # The local test settings cannot provide the deployed TLS runtime identity.
            stack.enter_context(patch.object(restricted_admission, "restricted_profile_configured", return_value=True))
            stack.enter_context(patch.object(restricted_admission, "protected_transition_readiness",
                return_value=restricted_admission.RestrictedReadiness(())))
            if actual_login:
                stack.enter_context(patch("jireh.runtime.restricted_transition_client.restricted_profile_configured",
                                          return_value=True))
            else:
                stack.enter_context(patch("jireh.runtime.restricted_transition_client.private_contributor_hold",
                                          return_value=False))
            yield

    def upload(self, data, *, request_key=None, user=None, ids=None):
        request = RequestFactory().post("/", data=data, content_type="application/pdf",
            HTTP_X_DOCUMENT_REQUEST_KEY=str(request_key or uuid4()))
        request.user = self.scope["user"] if user is None else user
        request._dont_enforce_csrf_checks = True
        return workspace_document_upload(request, *(ids or self.ids))

    def sample(self, form, *, user=None):
        request = RequestFactory().get("/")
        request.user = self.scope["user"] if user is None else user
        return workspace_document_sample(request, *self.ids, form.variant)

    def upload_all_tax_forms(self):
        review_scope = dict(self.scope, key=self.config.questionnaire_key)
        self.assertIn("Save every fictional tax PDF listed for this application.",
                      read_fictional_application_review(**review_scope)["reasons"])
        for form in self.forms:
            sample = self.sample(form)
            self.assertEqual(sample.status_code, 200, sample.content)
            self.assertIn("no-store", sample["Cache-Control"])
            self.assertEqual(sample.content, form.data)
            key = uuid4()
            response = self.upload(form.data, request_key=key)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.upload(form.data, request_key=key).content, response.content)
            self.assertEqual(self.upload(form.data).status_code, 409)
        self.assertFalse(read_fictional_application_review(**review_scope)["reasons"])
        rows = FinancialDocument.objects.filter(application=self.draft, category=CATEGORY)
        self.assertEqual(rows.count(), len(self.forms))
        self.assertEqual({self.backend.get(str(row.object_key)) for row in rows}, {form.data for form in self.forms})


@override_settings(**fixtures._FINAL_SETTINGS)
class RestrictedTaxIngestionTests(RestrictedTaxIngestionFixture, TestCase):
    def test_scoped_sample_upload_and_review_use_encrypted_storage(self):
        with self.restricted_intake(), patch(
            "jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True,
        ) as scan:
            self.upload_all_tax_forms()
            self.assertCountEqual([call.args[0] for call in scan.call_args_list],
                                  [form.data for form in self.forms])
            self.assertEqual(self.upload(_ALLOWED_FIXTURES[1]).status_code, 200)

    def test_manifest_bound_large_supporting_document_roundtrip(self):
        data = _fictional_pdf(label=b"FICTIONAL SUPPLEMENTAL WORKSHEET", extra_lines=(b"x" * 10000,))
        digest = sha256(data).hexdigest()
        self.assertGreater(len(data), 4096)
        row = dict(zip(("school_id", "household_id", "academic_year_id"), map(str, self.ids)))
        row.update(application_id=str(self.draft.pk), sha256=digest, byte_count=len(data))
        manifest = {"schema": "jireh-restricted-fixtures-v1", "submitted_aid": [], "saved_need": None,
                    "legacy_income_review": False, "supporting_documents": [row]}
        raw = json.dumps(manifest).encode()
        _manifest(raw, self.config.fixture_scopes)
        for invalid in (row | {"byte_count": True}, row | {"byte_count": MAX_SUPPORTING_DOCUMENT_BYTES + 1},
                        row | {"sha256": "bad"}, row | {"school_id": str(uuid4())}):
            with self.assertRaises(RuntimeConfigurationError):
                _manifest(json.dumps(manifest | {"supporting_documents": [invalid]}).encode(), self.config.fixture_scopes)
        with self.assertRaises(RuntimeConfigurationError):
            _manifest(json.dumps(manifest | {"supporting_documents": [row, row]}).encode(), self.config.fixture_scopes)
        with self.restricted_intake():
            self.assertEqual(self.upload(data).status_code, 400)
        self.config = replace(self.config, fixture_manifest=raw)
        key = uuid4()
        with self.restricted_intake():
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=False):
                self.assertEqual(self.upload(data).status_code, 409)
            with patch("jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError):
                self.assertEqual(self.upload(data).status_code, 503)
            self.assertFalse(FinancialDocument.objects.filter(application=self.draft,
                                                              category=SUPPORTING_DOCUMENT_CATEGORY).exists())
        with self.restricted_intake(), patch(
                "jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True) as scan:
            self.assertEqual(self.upload(data[:-1] + b"X").status_code, 400)
            self.assertEqual(self.upload(data, user=self.fixture["director_a"]).status_code, 404)
            response = self.upload(data, request_key=key)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.upload(data, request_key=key).content, response.content)
            self.assertEqual(self.upload(data).status_code, 409)
            doc = FinancialDocument.objects.get(application=self.draft, category=SUPPORTING_DOCUMENT_CATEGORY)
            self.assertEqual(doc.sha256, digest)
            self.assertEqual(self.backend.get(str(doc.object_key)), data)
            scan.assert_called_once_with(data)
            self.upload_all_tax_forms()
            review = read_fictional_application_review(**self.scope, key=self.config.questionnaire_key)
            self.assertFalse(review["reasons"])
        # Authorization for one annual application must not transfer to another.
        wrong = manifest | {"supporting_documents": [row | {"application_id": str(uuid4())}]}
        self.config = replace(self.config, fixture_manifest=json.dumps(wrong).encode())
        with self.restricted_intake():
            self.assertEqual(self.upload(data).status_code, 400)
            from .synthetic_application_review import FictionalReviewError
            with self.assertRaisesRegex(FictionalReviewError, "review_document_unverified"):
                read_fictional_application_review(**self.scope, key=self.config.questionnaire_key)

    def test_scope_declaration_and_profile_fail_closed(self):
        form = self.forms[0]
        with self.restricted_intake():
            self.assertEqual(self.upload(form.data + b"x").status_code, 400)
            for index in range(3):
                ids = tuple(uuid4() if i == index else value for i, value in enumerate(self.ids))
                self.assertIn(self.upload(form.data, ids=ids).status_code, (403, 404))
            self.assertEqual(self.upload(form.data, user=self.fixture["director_a"]).status_code, 404)
            self.assertEqual(self.sample(form, user=self.fixture["director_a"]).status_code, 404)
        with self.restricted_intake(JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False):
            self.assertEqual(self.sample(form).status_code, 404)
            self.assertEqual(self.upload(form.data).status_code, 400)
        with self.restricted_intake(JIREH_SYNTHETIC_TAX_WAGE_PACK=replace(self.pack, application_id=uuid4())):
            self.assertEqual(self.sample(form).status_code, 404)
            self.assertEqual(self.upload(form.data).status_code, 400)
        undeclared_unit = replace(self.pack.units[0], member_ids=(uuid4(),))
        undeclared_pack = replace(self.pack, units=(undeclared_unit,))
        with self.restricted_intake(JIREH_SYNTHETIC_TAX_WAGE_PACK=undeclared_pack):
            self.assertEqual(self.upload(_forms(undeclared_pack)[0].data).status_code, 409)
        HouseholdAccess.objects.filter(household_id=self.ids[1], user=self.scope["user"]).update(is_active=False)
        with self.restricted_intake():
            self.assertEqual(self.upload(form.data).status_code, 404)
        self.assertFalse(FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).exists())

    def test_scanner_and_encryption_failures_leave_no_tax_metadata(self):
        from .local_encrypted_backend import PrivateDocumentStorageError

        form = self.forms[0]
        with self.restricted_intake():
            with patch("jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError):
                self.assertEqual(self.upload(form.data).status_code, 503)
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True), patch(
                "jireh.financial_aid.local_encrypted_backend.LocalEncryptedClamdBackend.put",
                side_effect=PrivateDocumentStorageError("fictional_storage_unavailable"),
            ):
                self.assertEqual(self.upload(form.data).status_code, 503)
        self.assertFalse(FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).exists())
        self.assertEqual(len(list(Path(self.config.document_root).iterdir())), 1)


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**fixtures._FINAL_SETTINGS)
class RestrictedTaxIngestionPostgresTests(RestrictedPostgresLoginMixin, RestrictedTaxIngestionFixture,
                                          TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_customer_login_executes_scoped_tax_upload_with_encrypted_storage(self):
        connection.close()
        with patch.dict(connection.settings_dict, {"USER": self.customer_role, "PASSWORD": self.customer_password}):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                with self.restricted_intake(actual_login=True), patch(
                    "jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True,
                ):
                    self.upload_all_tax_forms()
            finally:
                connection.close()
