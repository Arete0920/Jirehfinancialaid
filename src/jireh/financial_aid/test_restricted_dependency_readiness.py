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
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from jireh.runtime import restricted_admission, restricted_probes
from jireh.runtime.restricted_config import RestrictedRuntimeConfig
from jireh.runtime.restricted_storage import build_restricted_document_backend
from jireh.runtime.restricted_fixtures import (
    MAX_SUPPORTING_DOCUMENT_BYTES, SUPPORTING_DOCUMENT_CATEGORY, _manifest,
)
from jireh.runtime.config import RuntimeConfigurationError
from jireh.schools.models import HouseholdAccess, SyntheticFinancialScopeAdmission
from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin
from jireh.schools.workspace_documents import workspace_document_sample, workspace_document_upload
from . import test_final_submission as fixtures
from .models import FinancialDocument, SyntheticSupportingDocumentAdmission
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


class DurableDocumentFixture(RestrictedTaxIngestionFixture):
    def setUp(self):
        super().setUp()
        self.config = replace(self.config, fixture_scopes=(), fixture_manifest=None, durable_scope=True)
        self.admission = SyntheticFinancialScopeAdmission.objects.create(
            school_id=self.ids[0], household_id=self.ids[1], academic_year_id=self.ids[2],
            evidence_sha256="a" * 64)

    @contextmanager
    def durable_intake(self, *, actual_login=False):
        with self.restricted_intake(actual_login=actual_login, JIREH_SYNTHETIC_TAX_WAGE_ACCEPTANCE=False,
                                    JIREH_SYNTHETIC_TAX_WAGE_PACK=None, JIREH_FINANCIAL_FIXTURE_SCOPES=()):
            yield


class DurableSupportingDocumentFixture(DurableDocumentFixture):
    def setUp(self):
        super().setUp()
        self.support = _fictional_pdf(label=b"FICTIONAL AUTHORIZED WORKSHEET", extra_lines=(b"x" * 10000,))
        self.support_digest = sha256(self.support).hexdigest()

    def receipt(self, **changes):
        return SyntheticSupportingDocumentAdmission(**(dict(
            scope=self.admission, application=self.draft, sha256=self.support_digest,
            byte_count=len(self.support)) | changes))


@override_settings(**fixtures._FINAL_SETTINGS)
class DurableSupportingDocumentTests(DurableSupportingDocumentFixture, TestCase):
    def test_live_application_authorization_controls_upload_retry_and_review(self):
        from .synthetic_application_review import FictionalReviewError
        from jireh.runtime.restricted_fixtures import supporting_document_authorizations

        self.assertGreater(len(self.support), 4096)
        with self.durable_intake():
            self.assertEqual(supporting_document_authorizations(self.draft), ())
            self.assertEqual(self.upload(self.support).status_code, 400)
        receipt = self.receipt()
        receipt.save()
        request_key = uuid4()
        with self.durable_intake():
            self.assertEqual(supporting_document_authorizations(self.draft),
                             ((self.support_digest, len(self.support)),))
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=False):
                self.assertEqual(self.upload(self.support).status_code, 409)
            with patch("jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError):
                self.assertEqual(self.upload(self.support).status_code, 503)
            self.assertFalse(FinancialDocument.objects.filter(
                application=self.draft, category=SUPPORTING_DOCUMENT_CATEGORY).exists())
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True) as scan:
                self.assertEqual(self.upload(self.support[:-1] + b"X").status_code, 400)
                self.assertEqual(self.upload(self.support, user=self.fixture["director_a"]).status_code, 404)
                response = self.upload(self.support, request_key=request_key)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.upload(self.support, request_key=request_key).content, response.content)
                self.assertEqual(self.upload(self.support).status_code, 409)
                scan.assert_called_once_with(self.support)
            saved = FinancialDocument.objects.get(application=self.draft, category=SUPPORTING_DOCUMENT_CATEGORY)
            self.assertEqual((saved.sha256, saved.byte_count), (self.support_digest, len(self.support)))
            self.assertEqual(self.backend.get(str(saved.object_key)), self.support)
            read_fictional_application_review(**self.scope, key=self.config.questionnaire_key)
            receipt.revoked_at = timezone.now()
            receipt.save()
            self.assertEqual(supporting_document_authorizations(self.draft), ())
            self.assertEqual(self.upload(self.support, request_key=request_key).status_code, 400)
            with self.assertRaisesRegex(FictionalReviewError, "review_document_unverified"):
                read_fictional_application_review(**self.scope, key=self.config.questionnaire_key)
            self.assertEqual(self.backend.get(str(saved.object_key)), self.support)

    def test_receipt_identity_scope_and_revocation_history_are_immutable(self):
        for changes in ({"sha256": "Z" * 64}, {"byte_count": 0},
                        {"byte_count": MAX_SUPPORTING_DOCUMENT_BYTES + 1},
                        {"revoked_at": timezone.now()}, {"application_id": uuid4()},
                        {"scope_id": uuid4()}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.receipt(**changes).save()
        receipt = self.receipt()
        receipt.save()
        for field, value in (("sha256", "b" * 64), ("byte_count", 1), ("scope_id", uuid4())):
            current = SyntheticSupportingDocumentAdmission.objects.get(pk=receipt.pk)
            setattr(current, field, value)
            with self.subTest(field=field), self.assertRaises(ValidationError):
                current.save()
        receipt.revoked_at = timezone.now()
        receipt.save()
        current = SyntheticSupportingDocumentAdmission.objects.get(pk=receipt.pk)
        current.revoked_at = None
        with self.assertRaises(ValidationError):
            current.save()
        with self.assertRaises(ValidationError):
            receipt.delete()
        self.assertEqual(SyntheticSupportingDocumentAdmission.objects.count(), 1)


class DurableDocumentLoginMixin(RestrictedPostgresLoginMixin):
    customer_role_prefix = DURABLE_CUSTOMER_ROLE_PREFIX

    def setUp(self):
        self.setUpTestData()
        super().setUp()

    @contextmanager
    def actual_durable_login(self):
        connection.close()
        with patch.dict(connection.settings_dict, {"USER": self.customer_role, "PASSWORD": self.customer_password}):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_user, session_user")
                    self.assertEqual(cursor.fetchone(), (self.customer_role, self.customer_role))
                with self.durable_intake(actual_login=True):
                    yield
            finally:
                connection.close()


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**fixtures._FINAL_SETTINGS)
class DurableSupportingDocumentPostgresTests(DurableDocumentLoginMixin, DurableSupportingDocumentFixture,
                                              TransactionTestCase):
    def raw_document(self, **changes):
        return FinancialDocument(**(dict(school_id=self.ids[0], household_id=self.ids[1],
            application_id=self.draft.pk, created_by_id=self.scope["user"].pk, version=99,
            category=SUPPORTING_DOCUMENT_CATEGORY, detected_media_type="application/pdf",
            byte_count=len(self.support), sha256=self.support_digest) | changes))

    def assert_raw_denied(self, **changes):
        with self.assertRaisesRegex(IntegrityError, "Supporting document admission unavailable"), transaction.atomic():
            FinancialDocument.objects.bulk_create([self.raw_document(**changes)])

    def test_actual_login_requires_live_receipt_and_cannot_issue_or_mutate_it(self):
        from psycopg.errors import InsufficientPrivilege

        with self.actual_durable_login():
            self.assert_raw_denied()
            self.assertEqual(self.upload(self.support).status_code, 400)
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                SyntheticSupportingDocumentAdmission.objects.bulk_create([self.receipt()])
            self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
        receipt = self.receipt()
        receipt.save()
        with self.actual_durable_login():
            for changes in ({"sha256": "b" * 64}, {"byte_count": len(self.support) + 1},
                            {"detected_media_type": "application/octet-stream"}):
                with self.subTest(changes=changes):
                    self.assert_raw_denied(**changes)
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                SyntheticSupportingDocumentAdmission.objects.filter(pk=receipt.pk).update(revoked_at=timezone.now())
            self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True):
                response = self.upload(self.support)
                self.assertEqual(response.status_code, 200, response.content)
        saved = FinancialDocument.objects.get(application=self.draft, category=SUPPORTING_DOCUMENT_CATEGORY)
        self.assertEqual(self.backend.get(str(saved.object_key)), self.support)
        receipt.revoked_at = timezone.now()
        receipt.save()
        with self.actual_durable_login():
            self.assert_raw_denied()
            self.assertEqual(self.upload(self.support).status_code, 400)
        self.assertEqual(FinancialDocument.objects.filter(
            application=self.draft, category=SUPPORTING_DOCUMENT_CATEGORY).count(), 1)

    def test_postgresql_admission_history_rejects_raw_mutation(self):
        for changes in ({"sha256": "X" * 64}, {"byte_count": 0},
                        {"application_id": uuid4()}, {"scope_id": uuid4()},
                        {"revoked_at": timezone.now()}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticSupportingDocumentAdmission.objects.bulk_create([self.receipt(**changes)])
        receipt = self.receipt()
        receipt.save()
        rows = SyntheticSupportingDocumentAdmission.objects.filter(pk=receipt.pk)
        for changes in ({"sha256": "b" * 64}, {"byte_count": 1}, {"id": uuid4()}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                rows.update(**changes)
        rows.update(revoked_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(revoked_at=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.delete()
        self.assertEqual(rows.count(), 1)


class DurableTaxAdmissionFixture(DurableDocumentFixture):
    def tax_receipt(self, **changes):
        from .synthetic_tax_wage_documents import build_durable_tax_pack_admission

        return build_durable_tax_pack_admission(**(dict(
            admission=self.admission, application=self.draft, pack=self.pack) | changes))


@override_settings(**fixtures._FINAL_SETTINGS)
class DurableTaxAdmissionTests(DurableTaxAdmissionFixture, TestCase):
    def test_admission_authenticates_typed_values_and_inventory(self):
        from django.http import Http404
        from .synthetic_tax_wage_documents import decode_durable_tax_pack

        receipt = self.tax_receipt()
        receipt.save()
        receipt.refresh_from_db()
        self.assertEqual(decode_durable_tax_pack(receipt, self.ids), self.pack)
        self.assertEqual(receipt.inventory, {sha256(form.data).hexdigest(): len(form.data) for form in self.forms})
        self.assertNotIn(b"4567890", bytes(receipt.pack_ciphertext))
        self.assertNotEqual(self.tax_receipt().pack_ciphertext, receipt.pack_ciphertext)
        for field, invalid in (
            ("id", uuid4()), ("scope_id", uuid4()), ("application_id", uuid4()),
            ("pack_sha256", "0" * 64), ("inventory", {next(iter(receipt.inventory)): 1}),
            ("pack_ciphertext", bytes(receipt.pack_ciphertext)[:-1]),
        ):
            with self.subTest(field=field), patch.object(receipt, field, invalid), self.assertRaises(Http404):
                decode_durable_tax_pack(receipt, self.ids)
        with self.settings(JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=b"z" * 32), self.assertRaises(Http404):
            decode_durable_tax_pack(receipt, self.ids)
        for field in ("school_id", "household_id", "academic_year_id", "application_id"):
            with self.subTest(field=field), self.assertRaises(Http404):
                self.tax_receipt(pack=replace(self.pack, **{field: uuid4()}))

    def test_live_inventory_requires_every_verified_form_and_terminal_revocation(self):
        from jireh.schools.workspace_documents import workspace_document_read
        from .synthetic_application_review import FictionalReviewError, confirm_fictional_application_review
        from django.http import Http404

        form = self.forms[0]
        with self.durable_intake():
            self.assertEqual(self.sample(form).status_code, 404)
            self.assertEqual(self.upload(form.data).status_code, 400)
        receipt = self.tax_receipt()
        receipt.save()
        review_scope = dict(self.scope, key=self.config.questionnaire_key)
        with self.durable_intake():
            review = read_fictional_application_review(**review_scope)
            with self.assertRaisesRegex(FictionalReviewError, "review_incomplete"):
                confirm_fictional_application_review(**review_scope, expected_digest=review["digest"], reviewed=True)
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=False):
                self.assertEqual(self.upload(form.data).status_code, 409)
            with patch("jireh.financial_aid.clamav_instream.socket.create_connection", side_effect=OSError):
                self.assertEqual(self.upload(form.data).status_code, 503)
            self.assertFalse(FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).exists())
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True) as scan:
                self.upload_all_tax_forms()
            self.assertEqual(scan.call_count, len(self.forms))
            document = FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).first()
            request = RequestFactory().get("/")
            request.user = self.scope["user"]
            self.assertEqual(workspace_document_read(request, *self.ids, document.pk).status_code, 200)
            receipt.revoked_at = timezone.now()
            receipt.save()
            self.assertEqual(self.sample(form).status_code, 404)
            self.assertEqual(self.upload(form.data).status_code, 400)
            self.assertEqual(workspace_document_read(request, *self.ids, document.pk).status_code, 404)
            with self.assertRaises(Http404):
                read_fictional_application_review(**review_scope)
        receipt.revoked_at = None
        with self.assertRaises(ValidationError):
            receipt.save()
        with self.assertRaises(ValidationError):
            receipt.delete()


@skipUnless(connection.vendor == "postgresql", "Actual PostgreSQL runtime login required")
@override_settings(**fixtures._FINAL_SETTINGS)
class DurableTaxAdmissionPostgresTests(DurableDocumentLoginMixin, DurableTaxAdmissionFixture, TransactionTestCase):
    def test_actual_login_enforces_document_and_submission_inventory(self):
        from psycopg.errors import CheckViolation, InsufficientPrivilege
        from .models import SyntheticQuestionnaireDraft, SyntheticTaxPackAdmission

        form = self.forms[0]
        base = dict(school_id=self.ids[0], household_id=self.ids[1], application_id=self.draft.pk,
            created_by_id=self.scope["user"].pk, version=99, category=CATEGORY,
            detected_media_type="application/pdf", byte_count=len(form.data), sha256=sha256(form.data).hexdigest())

        def deny_document(**changes):
            with self.assertRaisesRegex(IntegrityError, "Tax document admission unavailable"), transaction.atomic():
                FinancialDocument.objects.bulk_create([FinancialDocument(**(base | changes))])

        receipt = self.tax_receipt()
        with self.actual_durable_login():
            deny_document()
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                SyntheticTaxPackAdmission.objects.bulk_create([receipt])
            self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
        receipt.save()
        with self.actual_durable_login():
            self.assertEqual(bytes(SyntheticTaxPackAdmission.objects.get(pk=receipt.pk).pack_ciphertext),
                             bytes(receipt.pack_ciphertext))
            deny_document(sha256="b" * 64)
            deny_document(byte_count=len(form.data) + 1)
            deny_document(detected_media_type="application/octet-stream")
            with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                SyntheticTaxPackAdmission.objects.filter(pk=receipt.pk).update(revoked_at=timezone.now())
            self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
            questionnaire = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
            with self.assertRaises(IntegrityError) as denied, transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    "SELECT public.jireh_restricted_submit_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    [uuid4(), uuid4(), self.scope["user"].pk, self.draft.pk, self.consent.pk, uuid4(),
                     questionnaire.pk, questionnaire.revision, self.digest, None, b"x" * 29],
                )
            self.assertIsInstance(denied.exception.__cause__, CheckViolation)
            self.assertIn("Durable tax pack inventory unavailable", str(denied.exception))
            with patch("jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True):
                self.upload_all_tax_forms()
            deny_document()

    def test_complete_verified_inventory_submits_through_actual_durable_login(self):
        from .document_lifecycle import DocumentLifecycleError

        self.tax_receipt().save()
        with self.actual_durable_login(), patch(
            "jireh.financial_aid.clamav_instream.ClamdInstreamScanner.scan", return_value=True,
        ):
            self.upload_all_tax_forms()
            self.confirm()
            self.attempt = self.prepare()
        self.event()
        document = FinancialDocument.objects.filter(application=self.draft, category=CATEGORY).first()
        key = str(document.object_key)
        original = self.backend.get(key)
        self.backend.delete(key)
        self.backend.put(key, original + b"x")
        with self.actual_durable_login(), self.assertRaises(DocumentLifecycleError):
            self.submit()
        self.assert_draft_without_submission()
        self.backend.delete(key)
        self.backend.put(key, original)
        with self.actual_durable_login():
            snapshot = self.submit()
            self.assertEqual(self.submit(action_id=snapshot.action_id).pk, snapshot.pk)
        ids = FinancialDocument.objects.filter(application=self.draft).values_list("pk", flat=True)
        self.assertCountEqual(snapshot.document_ids, map(str, ids))

    def test_concurrent_customer_insert_waits_for_terminal_revocation(self):
        from psycopg.errors import CheckViolation, LockNotAvailable

        receipt = self.tax_receipt()
        receipt.save()
        form = self.forms[0]
        document = FinancialDocument(school_id=self.ids[0], household_id=self.ids[1], application_id=self.draft.pk,
            created_by_id=self.scope["user"].pk, version=99, category=CATEGORY,
            detected_media_type="application/pdf", byte_count=len(form.data), sha256=sha256(form.data).hexdigest())
        fields = FinancialDocument._meta.concrete_fields
        columns = ", ".join(field.column for field in fields)
        values = ["%s"] * len(fields)
        insert = f"INSERT INTO public.financial_aid_financialdocument ({columns}) VALUES ({', '.join(values)})"
        document.created_at = document.updated_at = timezone.now()
        parameters = [getattr(document, field.attname) for field in fields]

        with self.customer_connection() as customer, customer.cursor() as cursor:
            with transaction.atomic():
                receipt.revoked_at = timezone.now()
                receipt.save()
                with self.assertRaises(LockNotAvailable), customer.transaction():
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    cursor.execute(insert, parameters)
            with self.assertRaises(CheckViolation), customer.transaction():
                cursor.execute(insert, parameters)
        self.assertFalse(FinancialDocument.objects.filter(pk=document.pk).exists())

    def test_database_protects_history_and_limits_journal_and_operator_columns(self):
        from importlib import import_module
        from django.apps import apps
        from psycopg import sql
        from psycopg.errors import InsufficientPrivilege
        from .models import SyntheticTaxPackAdmission

        receipt = self.tax_receipt()
        receipt.save()
        rows = SyntheticTaxPackAdmission.objects.filter(pk=receipt.pk)
        for changes in ({"inventory": {}}, {"scope_id": uuid4()}, {"pack_ciphertext": b"x" * 29}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                rows.update(**changes)
        rows.update(revoked_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.update(revoked_at=None)
        with self.assertRaises(IntegrityError), transaction.atomic():
            rows.delete()

        migration = import_module("jireh.financial_aid.migrations.0038_durable_tax_pack")
        with (self.assertRaisesRegex(RuntimeError, "Retain durable tax pack admission history"),
              connection.schema_editor() as editor):
            migration.remove_guard(apps, editor)

        table = "public.financial_aid_synthetictaxpackadmission"
        for role in (self.customer_role, self.journal_role, self.operator_role):
            with self.subTest(role=role), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                if role == self.journal_role:
                    cursor.execute("SELECT inventory FROM " + table)
                    self.assertEqual(json.loads(cursor.fetchone()[0]), receipt.inventory)
                if role != self.customer_role:
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        cursor.execute("SELECT pack_ciphertext FROM " + table)
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
                for statement in ("INSERT INTO " + table + " DEFAULT VALUES",
                                  "UPDATE " + table + " SET revoked_at=NULL", "DELETE FROM " + table):
                    with self.assertRaises(DatabaseError) as denied, transaction.atomic():
                        cursor.execute(statement)
                    self.assertIsInstance(denied.exception.__cause__, InsufficientPrivilege)
