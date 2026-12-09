"""Signed HTTP reads preserve the original fictional submission and deny edits."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE
from jireh.schools.models import HouseholdAccess, Student
from jireh.schools.saved_need_workspace import SavedNeedFixture
from jireh.schools.services import link_student_to_household
from . import test_customer_financial_portal as financial
from . import test_customer_director_sessions as fixtures
from .annual_school_plan import FICTIONAL_15145_PLAN
from .document_lifecycle import DocumentLifecycleError
from .models import (
    AidApplication, FictionalNeedDecision, SyntheticConsentReceipt, SyntheticFinalSubmission,
    SyntheticFinalSubmissionAudit, SyntheticIntakeWindow, SyntheticQuestionnaireDraft,
)
from .school_plan_revisions import record_fictional_school_plan
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import ACCURACY_VERSION, SubmissionContractError, USE_CONSENT_VERSION
from .synthetic_application_review import FictionalReviewError, read_fictional_application_review
from .synthetic_consent import record_review_consent
from .synthetic_document_views import PrivateDocumentStorageError, _ALLOWED_FIXTURES
from .synthetic_pending_payment import prepare_pending_payment
from .synthetic_prepayment_handoff import record_prepayment_handoff
from .synthetic_settlement import record_fictional_payment_event


@override_settings(**financial.CustomerFinancialPortalTests._overridden_settings,
                   JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=True,
                   JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=True)
class FinalSubmissionReaderTests(TransactionTestCase):
    get = financial.CustomerFinancialPortalTests.get
    post = financial.CustomerFinancialPortalTests.post
    token = financial.CustomerFinancialPortalTests.token
    route = financial.CustomerFinancialPortalTests.route
    password = financial.CustomerFinancialPortalTests.password
    begin = financial.CustomerFinancialPortalTests.begin
    signed = financial.CustomerFinancialPortalTests.signed
    verified = financial.CustomerFinancialPortalTests.verified
    login_family = financial.CustomerFinancialPortalTests.login_family
    family = financial.CustomerFinancialPortalTests.family
    url = financial.CustomerFinancialPortalTests.url
    csrf = financial.CustomerFinancialPortalTests.csrf
    form = financial.CustomerFinancialPortalTests.form
    rows = financial.CustomerFinancialPortalTests.rows
    upload = financial.CustomerFinancialPortalTests.upload
    collect_consent = financial.CustomerFinancialPortalTests.collect_consent

    def setUp(self):
        financial.CustomerFinancialPortalTests.setUp(self)
        self.school.code = DEMO_SCHOOL_A_CODE
        self.school.save(update_fields=["code", "updated_at"])
        self.children = []
        for grade in ("elementary", "middle"):
            child = Student.objects.create(school=self.school, first_name="Original", last_name=grade)
            link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
            self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 200)
            self.children.append(child)
        with self.settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=True):
            self.plan = record_fictional_school_plan(user=self.actor, school_id=self.school.pk,
                                                    academic_year_id=self.year.pk, plan=FICTIONAL_15145_PLAN)
        self.enterContext(self.settings(JIREH_SAVED_NEED_FIXTURE=SavedNeedFixture(
            self.school.pk, self.year.pk, self.household.pk,
            tuple((child.pk, grade) for child, grade in zip(self.children, ("elementary", "middle"))),
        )))
        now = timezone.now()
        self.window = SyntheticIntakeWindow.objects.create(
            academic_year=self.year, version=1, opens_at=now - timedelta(hours=1), closes_at=now + timedelta(hours=1),
        )
        self.collect_consent()
        answers = self.rows(value="0.00")
        answers.update({"income-0-value": "40000.00", "income-0-period_end": "2026-12-31",
                        "assets-0-as_of_date": "2026-06-30", "liabilities-0-as_of_date": "2026-06-30"})
        self.assertEqual(self.form("questionnaire", answers).status_code, 302)
        upload = self.upload(_ALLOWED_FIXTURES[0])
        self.assertEqual(upload.status_code, 200, upload.content)
        self.document_id = upload.json()["document_id"]
        self.service_scope = dict(user=self.parent, school_id=self.school.pk,
                                  household_id=self.household.pk, academic_year_id=self.year.pk)
        state = read_fictional_application_review(**self.service_scope,
                                                  key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.review_digest = state["digest"]
        self.assertEqual(self.form("review", {"state_digest": self.review_digest, "reviewed": "yes"}).status_code, 302)
        collection = SyntheticConsentReceipt.objects.get(application=self.draft, review__isnull=True)
        record_review_consent(**self.service_scope, action_id=uuid4(), collection_id=collection.pk,
                              expected_digest=self.review_digest, use_affirmed=True, use_version=USE_CONSENT_VERSION,
                              accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION)
        self.handoff = record_prepayment_handoff(**self.service_scope, expected_digest=self.review_digest,
                                                 notice_version="fictional-handoff-v1")
        self.attempt = prepare_pending_payment(**self.service_scope, handoff_id=self.handoff.pk,
                                               disclosure_version="fictional-review-v1")
        self.settlement = record_fictional_payment_event(attempt_id=self.attempt.pk, event_key=uuid4(),
                                                         kind="SETTLED", amount_cents=5500, currency="USD")
        self.submission_fields = {"action_id": str(uuid4()), "state_digest": self.review_digest, "confirmed": "yes"}

    def submit(self):
        response = self.form("final_submission", self.submission_fields)
        self.assertEqual(response.status_code, 302, response.content)
        self.assertEqual(response.url, self.url("review"))
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
        return SyntheticFinalSubmission.objects.get(application=self.draft)

    def director(self):
        client = Client(enforce_csrf_checks=True)
        self.verified(client)
        return client

    def case_url(self, *, page=False, school=None, year=None):
        name = "jireh_workspace_case" if page else "jireh_customer_case"
        return reverse(name, args=((school or self.school).pk, (year or self.year).pk, self.draft.pk))

    def test_submit_http_and_all_family_reads_are_frozen_and_read_only(self):
        self.assertContains(self.get(self.client, self.url("review")), "Submit fictional application")
        snapshot = self.submit()
        for name in ("family", "questionnaire", "review", "documents"):
            page = self.get(self.client, self.url(name))
            self.assertEqual(page.status_code, 200, page.content)
            self.assertNotContains(page, "Save fictional answers")
            self.assertNotContains(page, "Save fictional document")
            self.assertNotContains(page, "Confirm fictional review")
            self.assertNotContains(page, "Submit fictional application")
            self.assertNotContains(page, "Withdraw fictional")
        history = self.get(self.client, self.url("documents") + "?page=1")
        self.assertContains(history, "Page 1 of 1 · 1 saved version")
        self.assertContains(history, "Submitted documents — read-only")
        self.assertNotContains(history, "Remove version")
        self.assertEqual(self.get(self.client, self.url("documents") + "?page=2").status_code, 404)
        self.assertContains(self.get(self.client, self.family()), "SUBMITTED — read-only")
        self.assertContains(self.get(self.client, self.url("review")), str(snapshot.pk))
        self.assertEqual(self.get(self.client, self.url("document_read", self.document_id)).content, _ALLOWED_FIXTURES[0])
        selected = reverse("jireh_customer_selected", args=self.scope)
        self.assertCountEqual(self.get(self.client, selected).json()["student_ids"],
                              [str(child.pk) for child in self.children])
        self.assertEqual(self.form("questionnaire", self.rows(1)).status_code, 409)
        self.assertEqual(self.form("review", {"state_digest": self.review_digest, "reviewed": "yes"}).status_code, 409)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[1]).status_code, 404)
        self.assertEqual(self.post(self.client, self.url("draft"), {}, self.csrf()).status_code, 409)
        self.assertEqual(SyntheticQuestionnaireDraft.objects.get(application=self.draft).revision, 1)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.filter(submission=snapshot).count(), 1)

    def test_director_inventory_counts_and_need_use_submitted_plan(self):
        snapshot = self.submit()
        client = self.director()
        before = self.get(client, self.case_url()).json()
        self.assertEqual(before["status"], "SUBMITTED")
        self.assertEqual(before["selected_student_count"], 2)
        need = before["financial_evidence"]["need"]
        self.assertEqual(need["status"], "available", need)
        self.assertEqual(need["plan_revision"], snapshot.plan.revision)
        with self.settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=True):
            record_fictional_school_plan(user=self.actor, school_id=self.school.pk, academic_year_id=self.year.pk,
                                        plan=replace(FICTIONAL_15145_PLAN, annual_aid_budget_cents=1))
        self.assertEqual(self.get(client, self.case_url()).json()["financial_evidence"]["need"], need)
        workload = self.get(client, reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk)))
        self.assertEqual(workload.status_code, 200, workload.content)
        self.assertContains(workload, "SUBMITTED")
        self.assertContains(workload, 'id="draft-total">0<')
        case = self.get(client, self.case_url(page=True))
        self.assertContains(case, "Historical submitted evidence")
        self.assertContains(case, "$13,959.00")
        self.assertNotContains(case, "40,000.00")
        self.assertNotContains(case, "Record a fictional need decision")

    def test_history_survives_closed_intake_disabled_creation_and_original_actor_revocation(self):
        self.submit()
        other_parent = get_user_model().objects.create_user(username="submitted-reader", password=fixtures.PASSWORD)
        HouseholdAccess.objects.create(user=other_parent, household=self.household)
        other_client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.login_family(other_client, other_parent).status_code, 200)
        HouseholdAccess.objects.filter(user=self.parent, household=self.household).update(is_active=False)
        self.children[0].first_name = "Changed"
        self.children[0].save(update_fields=["first_name", "updated_at"])
        now = timezone.now()
        SyntheticIntakeWindow.objects.create(academic_year=self.year, version=2,
                                             opens_at=now + timedelta(days=1), closes_at=now + timedelta(days=2))
        director = self.director()
        with self.settings(JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=False,
                           JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=False):
            for name in ("family", "questionnaire", "review", "documents"):
                page = self.get(other_client, self.url(name))
                self.assertEqual(page.status_code, 200, page.content)
            self.assertContains(self.get(other_client, self.url("review")), "Original elementary")
            self.assertNotContains(self.get(other_client, self.url("review")), "Changed")
            self.assertEqual(self.get(other_client, self.url("document_read", self.document_id)).content,
                             _ALLOWED_FIXTURES[0])
            case = self.get(director, self.case_url())
            self.assertEqual(case.status_code, 200, case.content)
            self.assertEqual(case.json()["financial_evidence"]["need"]["status"], "available")
        self.assertIn(self.get(self.client, self.url("review")).status_code, (403, 404))

    def test_reversal_preserves_receipt_and_scope_denials(self):
        snapshot = self.submit()
        record_fictional_payment_event(attempt_id=self.attempt.pk, event_key=uuid4(), kind="REVERSED",
                                       amount_cents=5500, currency="USD", original_event_id=self.settlement.pk)
        page = self.get(self.client, self.url("review"))
        self.assertContains(page, "The fictional settlement was reversed")
        self.assertContains(page, str(snapshot.pk))
        client = self.director()
        response = self.get(client, self.case_url())
        self.assertTrue(response.json()["submission_receipt"]["settlement_reversed"])
        self.assertEqual(self.get(client, self.case_url(school=self.other_school, year=self.other_year)).status_code, 403)
        self.assertEqual(self.get(self.client, self.url("review", scope=self.other_scope)).status_code, 404)
        self.grant.is_active = False
        self.grant.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(self.get(client, self.case_url()).status_code, 403)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)

    def test_existing_decision_remains_historical_without_new_decision_controls(self):
        from jireh.schools.fictional_need_decisions import record_fictional_need_decision

        self.actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="fictionalneeddecision",
            codename="add_fictionalneeddecision",
        ))
        decision = record_fictional_need_decision(
            user=self.actor, school_id=self.school.pk, year_id=self.year.pk, application_id=self.draft.pk,
            expected_revision=0, questionnaire_revision=1, plan_revision=self.plan.revision,
            amount_cents=50000, handoff_id=self.handoff.pk,
        )
        self.submit()
        self.assertContains(self.get(self.client, self.family()), "$500.00")
        client = self.director()
        page = self.get(client, self.case_url(page=True))
        self.assertContains(page, "Historical fictional need decision")
        self.assertContains(page, "$500.00")
        self.assertNotContains(page, "Record fictional need decision")
        url = reverse("jireh_signed_need_decision", args=(self.school.pk, self.year.pk, self.draft.pk))
        response = client.post(url, urlencode({
            "handoff": str(self.handoff.pk), "decision_revision": decision.revision,
            "questionnaire_revision": 1, "plan_revision": self.plan.revision, "amount": "600.00", "confirmed": "yes",
        }), content_type="application/x-www-form-urlencoded", secure=True, HTTP_HOST=fixtures.RP,
            HTTP_ORIGIN=fixtures.ORIGIN, HTTP_X_CSRFTOKEN=self.token(client))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(FictionalNeedDecision.objects.filter(application=self.draft).count(), 1)

    def test_post_requires_csrf_strict_fields_and_current_readiness(self):
        self.assertEqual(self.form("final_submission", self.submission_fields, csrf=False).status_code, 403)
        self.assertEqual(self.form("final_submission", {**self.submission_fields, "paid": "yes"}).status_code, 400)
        self.assertEqual(self.form("final_submission", {**self.submission_fields, "state_digest": "0" * 64}).status_code, 409)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())
        now = timezone.now()
        SyntheticIntakeWindow.objects.create(academic_year=self.year, version=2,
                                             opens_at=now + timedelta(days=1), closes_at=now + timedelta(days=2))
        page = self.get(self.client, self.url("review"))
        self.assertContains(page, "Fictional intake closed")
        self.assertNotContains(page, "Submit fictional application")
        self.assertNotContains(page, "Prepare fictional payment readiness")
        self.assertEqual(self.form("final_submission", self.submission_fields).status_code, 409)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())

    def test_readiness_reread_and_submission_storage_failures_return_neutral_503(self):
        failures = (
            DocumentLifecycleError("document_storage_read_failed"),
            FictionalReviewError("review_document_unverified"),
            QuestionnaireValidationError("questionnaire_integrity_failed"),
            QuestionnaireValidationError("questionnaire_key_invalid"),
            PrivateDocumentStorageError("private_storage_unavailable"),
            OSError("private-storage-path"),
        )
        for failure in failures:
            with self.subTest(error=type(failure).__name__, reason=str(failure)), patch(
                "jireh.financial_aid.synthetic_settlement.read_fictional_application_review", side_effect=failure,
            ):
                # The first review succeeds; the readiness reconciliation rereads
                # the evidence through this independently imported reader.
                page = self.get(self.client, self.url("review"))
                self.assertEqual(page.status_code, 503)
                self.assertEqual(page.content, b"Fictional review unavailable.")
                response = self.form("final_submission", self.submission_fields)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.content, b"Fictional submission unavailable. Try again later.")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())
        self.assertFalse(SyntheticFinalSubmissionAudit.objects.exists())

    def test_submission_gate_errors_stay_409_and_scope_errors_keep_their_status(self):
        for failure in (SubmissionContractError("submission_window_closed"),
                        FictionalReviewError("review_state_changed"),
                        FictionalReviewError("review_incomplete"),
                        FictionalReviewError("review_confirmation_required")):
            with self.subTest(reason=str(failure)), patch(
                "jireh.financial_aid.synthetic_settlement.read_fictional_application_review", side_effect=failure,
            ):
                response = self.form("final_submission", self.submission_fields)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.content,
                                 b"Submission requirements changed. Reload the application review before trying again.")
        for failure, status in ((Http404("private-scope"), 404), (PermissionDenied("private-scope"), 403)):
            with self.subTest(status=status), patch(
                "jireh.financial_aid.synthetic_settlement.read_fictional_application_review", side_effect=failure,
            ):
                self.assertEqual(self.get(self.client, self.url("review")).status_code, status)
                self.assertEqual(self.form("final_submission", self.submission_fields).status_code, status)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())
        self.assertFalse(SyntheticFinalSubmissionAudit.objects.exists())
