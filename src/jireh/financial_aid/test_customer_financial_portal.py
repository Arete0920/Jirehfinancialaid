"""Authenticated fixture-only questionnaire, PDF and review journey."""
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jireh.financial_aid.models import (
    AidApplication, FictionalNeedDecision, FinancialDocument, SyntheticAidSubmission, SyntheticApplicationReview,
    SyntheticPendingPayment, SyntheticPrepaymentHandoff, SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent,
)
from jireh.financial_aid.synthetic_document_views import _ALLOWED_FIXTURES
from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE
from jireh.schools.saved_need_workspace import SavedNeedFixture
from jireh.schools.models import (
    FictionalContributorDecision, FictionalContributorException, Household, HouseholdAccess, Student,
)
from jireh.schools.services import link_student_to_household
from jireh.runtime.customer_financial_policy import financial_school_allowed, financial_scope_allowed
from .annual_school_plan import FICTIONAL_15145_PLAN
from .school_plan_revisions import record_fictional_school_plan
from . import test_customer_portal as portal
from . import test_customer_director_sessions as fixtures


@override_settings(
    ROOT_URLCONF="jireh.runtime.customer_financial_portal_urls", ALLOWED_HOSTS=[fixtures.RP, "testserver"],
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}],
    JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE=True, JIREH_CUSTOMER_PORTAL_ACCEPTANCE=True,
    JIREH_CUSTOMER_CORE_ACCEPTANCE=True, JIREH_CUSTOMER_DIRECTOR_SESSION_ACCEPTANCE=True,
    JIREH_DIRECTOR_WEBAUTHN_ACCEPTANCE=True, JIREH_DIRECTOR_WEBAUTHN_RP_ID=fixtures.RP,
    JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE=False, JIREH_CUSTOMER_FAMILY_SESSION_ACCEPTANCE=True,
    JIREH_CUSTOMER_ONBOARDING_ACCEPTANCE=True, DEBUG=False, SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True, CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True,
    SECURE_SSL_REDIRECT=True, SESSION_ENGINE="django.contrib.sessions.backends.db",
    JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=False, JIREH_SYNTHETIC_SUBMISSION_ONLY=False,
    JIREH_SYNTHETIC_DOCUMENTS_ONLY=True, JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True,
    JIREH_SYNTHETIC_APPLICATION_REVIEW=True, JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=secrets.token_bytes(32),
    JIREH_OPERATOR_CREDENTIAL_RECOVERY_ENABLED=False,
)
class CustomerFinancialPortalTests(TransactionTestCase):
    get = portal.CustomerPortalTests.get
    post = portal.CustomerPortalTests.post
    token = portal.CustomerPortalTests.token
    route = portal.CustomerPortalTests.route
    password = portal.CustomerPortalTests.password
    begin = portal.CustomerPortalTests.begin
    signed = portal.CustomerPortalTests.signed
    verified = portal.CustomerPortalTests.verified
    login_family = portal.CustomerPortalTests.login_family
    family = portal.CustomerPortalTests.family

    def setUp(self):
        portal.CustomerPortalTests.setUp(self)
        self.scope = (self.school.pk, self.household.pk, self.year.pk)
        self.other_household = Household.objects.create(school=self.other_school, name="Other fictional family")
        HouseholdAccess.objects.create(user=self.parent, household=self.other_household)
        self.other_scope = (self.other_school.pk, self.other_household.pk, self.other_year.pk)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(self.scope,)))
        self.client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.login_family(self.client).status_code, 200)

    def url(self, name, *extra, scope=None):
        return reverse("jireh_workspace_" + name, args=(*(scope or self.scope), *extra))

    def csrf(self, client=None):
        return self.get(client or self.client, reverse("jireh_customer_csrf")).json()["csrf_token"]

    def form(self, name, payload, *, client=None, csrf=True, scope=None):
        client = client or self.client
        headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf(client)
            payload = {**payload, "csrfmiddlewaretoken": headers["HTTP_X_CSRFTOKEN"]}
        return client.post(self.url(name, scope=scope), urlencode(payload),
                           content_type="application/x-www-form-urlencoded", secure=True, **headers)

    def rows(self, revision=0, value="765.43"):
        member = str(uuid5(self.draft.pk, "fictional-contributor-v1"))
        fields = {"revision": revision}
        for section, category in (("income", "EMPLOYMENT"), ("assets", "CASH"),
                                  ("liabilities", "MORTGAGE"), ("expenses", "HOUSING")):
            fields.update({f"{section}-TOTAL_FORMS": 1, f"{section}-INITIAL_FORMS": int(revision > 0),
                           f"{section}-0-category": category, f"{section}-0-value": value})
            if section in ("income", "expenses"):
                fields.update({f"{section}-0-period_start": "2026-01-01",
                               f"{section}-0-period_end": "2026-01-31"})
            else:
                fields[f"{section}-0-as_of_date"] = "2026-01-31"
            if section != "expenses":
                fields[f"{section}-0-member"] = member
        return fields

    def upload(self, data, *, client=None, scope=None, csrf=True):
        client = client or self.client
        headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN,
                   "HTTP_X_DOCUMENT_REQUEST_KEY": str(uuid4())}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf(client)
        return client.post(self.url("document_upload", scope=scope), data=data,
                           content_type="application/pdf", secure=True, **headers)

    def collect_consent(self):
        from .submission_contract import USE_CONSENT_VERSION
        payload = {"action": "collection", "action_id": str(uuid4()), "use_version": USE_CONSENT_VERSION,
                   "use_affirmed": "yes"}
        self.assertEqual(self.form("consent", payload).status_code, 302)
        return payload

    def test_native_collection_consent_requires_same_origin_and_csrf(self):
        from .models import SyntheticConsentReceipt
        page = self.get(self.client, self.family())
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page["Referrer-Policy"], "same-origin")
        consent = page.context["consent"]
        fields = {"action": "collection", "action_id": str(consent["action_id"]),
                  "use_version": consent["use_version"], "use_affirmed": "yes"}
        token = str(page.context["csrf_token"])
        headers = {"HTTP_HOST": fixtures.RP, "HTTP_REFERER": fixtures.ORIGIN + self.family()}

        def native_post(origin, with_token=True):
            payload = {**fields, "csrfmiddlewaretoken": token} if with_token else fields
            return self.client.post(
                self.url("consent"), urlencode(payload), secure=True,
                content_type="application/x-www-form-urlencoded", HTTP_ORIGIN=origin, **headers,
            )

        self.assertEqual(native_post("null").status_code, 403)
        self.assertEqual(native_post("https://untrusted.example").status_code, 403)
        self.assertEqual(native_post(fixtures.ORIGIN, with_token=False).status_code, 403)
        self.assertFalse(SyntheticConsentReceipt.objects.exists())
        self.assertEqual(native_post(fixtures.ORIGIN).status_code, 302)
        self.assertEqual(SyntheticConsentReceipt.objects.filter(application=self.draft).count(), 1)
        self.assertContains(self.get(self.client, self.family()), "Fictional collection consent recorded")

    def test_roster_correction_invalidates_confirmed_review_and_unpaid_attempt(self):
        from .models import AidApplicationStudent, SyntheticConsentReceipt
        from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION

        child = Student.objects.create(school=self.school, first_name="Fictional", last_name="Child")
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
        included = self.post(self.client, self.url("select", child.pk), {}, self.csrf())
        self.assertEqual(included.status_code, 200)
        first = included.json()["selection_id"]
        self.collect_consent()
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 302)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 200)
        digest = self.get(self.client, self.url("review")).context["review"]["digest"]
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        collection = SyntheticConsentReceipt.objects.get(review__isnull=True)
        affirm = {"action": "review", "action_id": str(uuid4()), "collection_id": str(collection.pk),
                  "state_digest": digest, "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
                  "accuracy_version": ACCURACY_VERSION, "accuracy_affirmed": "yes"}
        self.assertEqual(self.form("consent", affirm).status_code, 302)
        handoff = {"state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}
        self.assertEqual(self.form("prepayment_handoff", handoff).status_code, 302)
        attempt = {"action": "prepare", "handoff_id": str(SyntheticPrepaymentHandoff.objects.get().pk),
                   "confirmed": "yes"}
        self.assertEqual(self.form("consent", attempt).status_code, 302)
        remove_url = self.url("remove", first)
        self.assertEqual(self.post(self.client, remove_url, {}, self.csrf()).status_code, 200)
        self.assertContains(self.get(self.client, self.family()), "0 selected")
        self.assertIsNotNone(SyntheticPendingPayment.objects.get().invalidated_at)
        self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 409)
        restored = self.post(self.client, self.url("reselect", child.pk, first), {}, self.csrf())
        self.assertEqual(restored.status_code, 200)
        self.assertNotEqual(restored.json()["selection_id"], first)
        self.assertEqual(self.post(self.client, remove_url, {}, self.csrf()).status_code, 200)
        self.assertContains(self.get(self.client, self.family()), "1 selected")
        review = self.get(self.client, self.url("review"))
        self.assertNotEqual(review.context["review"]["digest"], digest)
        self.assertIsNone(review.context["review"]["confirmation"])
        self.assertEqual(self.form("prepayment_handoff", handoff).status_code, 409)
        self.assertEqual(self.form("consent", attempt).status_code, 409)
        self.assertEqual(AidApplicationStudent.objects.filter(application=self.draft).count(), 2)
        self.assertEqual(AidApplicationStudent.objects.active().filter(application=self.draft).count(), 1)
        self.assertEqual(SyntheticApplicationReview.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertEqual(SyntheticConsentReceipt.objects.count(), 2)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_authenticated_encrypted_financial_journey_stays_draft(self):
        page = self.get(self.client, self.family())
        self.assertContains(page, "Open financial questionnaire")
        self.assertContains(page, "Manage supporting documents")
        self.assertContains(page, "Review fictional application")
        self.assertContains(page, "School-specific questions appear when configured.")
        self.assertContains(page, 'aria-label="Family application sections"')
        self.assertContains(page, 'href="#collection-consent-heading">Collection consent</a>')
        self.assertContains(page, 'href="#family-documents-panel">Documents</a>')
        self.assertContains(page, 'href="#family-review-panel">Review and consent</a>')
        self.assertNotContains(page, "school questions and consent are not yet included")
        incomplete = self.get(self.client, self.url("review"))
        self.assertContains(incomplete, "Incomplete rehearsal")
        self.assertContains(incomplete, 'data-review-state="incomplete"')
        self.assertContains(incomplete, f'href="{self.family()}#children-included"')
        for action in ("questionnaire", "documents"):
            self.assertContains(incomplete, f'href="{self.url(action)}"')
        child = Student.objects.create(school=self.school, first_name="Fictional", last_name="Child")
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
        selected = self.post(self.client, self.url("select", child.pk), {}, self.csrf())
        self.assertEqual(selected.status_code, 200)
        questionnaire = self.get(self.client, self.url("questionnaire"))
        self.assertContains(questionnaire, "Income")
        self.assertContains(questionnaire, 'class="buyer-questionnaire-layout"')
        self.assertContains(questionnaire, 'class="buyer-questionnaire-content"')
        self.assertContains(questionnaire, 'aria-labelledby="questionnaire-save-heading"')
        self.assertContains(questionnaire, 'data-save-state="unchanged"')
        self.assertContains(questionnaire, 'id="questionnaire-next">Next section</button>')
        self.assertEqual(self.form("questionnaire", self.rows(), csrf=False).status_code, 403)
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 409)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 409)
        self.assertFalse(SyntheticQuestionnaireDraft.objects.exists())
        self.assertFalse(FinancialDocument.objects.exists())
        collection_payload = self.collect_consent()
        self.assertEqual(self.form("consent", collection_payload).status_code, 302)
        self.assertEqual(self.form("consent", collection_payload, csrf=False).status_code, 403)
        self.assertContains(self.get(self.client, self.family()), "Fictional collection consent recorded")
        result = self.form("questionnaire", self.rows())
        self.assertEqual(result.status_code, 302, result.content)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        self.assertEqual(row.revision, 1)
        self.assertNotIn(b"76543", bytes(row.ciphertext))
        self.assertEqual(SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count(), 1)
        self.assertContains(self.get(self.client, self.url("questionnaire")), "765.43")
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 409)
        self.assertEqual(self.upload(b"%PDF-1.4 arbitrary content").status_code, 400)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0], csrf=False).status_code, 403)
        doc = self.upload(_ALLOWED_FIXTURES[0])
        self.assertEqual(doc.status_code, 200, doc.content)
        document_id = doc.json()["document_id"]
        self.assertEqual(self.get(self.client, self.url("document_read", document_id)).content, _ALLOWED_FIXTURES[0])
        documents = self.get(self.client, self.url("documents"))
        self.assertContains(documents, "1 listed")
        self.assertContains(documents, 'aria-label="Document workflow"')
        self.assertContains(documents, 'class="tag buyer-document-status" data-status="ACTIVE"')
        review = self.get(self.client, self.url("review"))
        self.assertContains(review, "Review required")
        self.assertContains(review, 'data-review-state="review-required"')
        self.assertContains(review, "$765.43")
        self.assertContains(review, "Final submission unavailable")
        self.assertContains(review, "$55.00")
        digest = review.context["review"]["digest"]
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        confirmed = self.get(self.client, self.url("review"))
        self.assertContains(confirmed, "Current fictional review confirmed")
        self.assertContains(confirmed, 'data-review-state="confirmed"')
        self.assertEqual(SyntheticApplicationReview.objects.count(), 1)
        from .models import SyntheticConsentReceipt
        from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION
        collection = SyntheticConsentReceipt.objects.get(review__isnull=True)
        review_payload = {"action": "review", "action_id": str(uuid4()), "collection_id": str(collection.pk),
                          "state_digest": digest, "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
                          "accuracy_version": ACCURACY_VERSION, "accuracy_affirmed": "yes"}
        self.assertEqual(self.form("consent", review_payload | {"accuracy_affirmed": "no"}).status_code, 409)
        self.assertEqual(self.form("consent", review_payload).status_code, 302)
        self.assertEqual(self.form("consent", review_payload).status_code, 302)
        self.assertContains(self.get(self.client, self.url("review")), "Current fictional consent and accuracy recorded")
        self.assertEqual(self.form("prepayment_handoff", {"state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}).status_code, 302)
        prepare = {"action": "prepare", "handoff_id": str(SyntheticPrepaymentHandoff.objects.get().pk), "confirmed": "yes"}
        self.assertEqual(self.form("consent", prepare).status_code, 302)
        self.assertEqual(self.form("consent", prepare).status_code, 302)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertContains(self.get(self.client, self.url("review")), "Fictional payment readiness recorded — unpaid")
        self.assertEqual(self.form("questionnaire", self.rows(1, "800.00")).status_code, 302)
        self.assertNotContains(self.get(self.client, self.url("review")), "Fictional payment readiness recorded — unpaid")
        self.assertEqual(self.form("consent", prepare).status_code, 409)
        self.assertIsNotNone(SyntheticPendingPayment.objects.get().invalidated_at)
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 409)
        self.assertContains(self.get(self.client, self.url("review")), "Review required")
        for _ in range(2):
            self.assertEqual(self.form("contributor_exception", {}).status_code, 302)
        self.assertEqual(FictionalContributorException.objects.count(), 1)
        self.assertContains(self.get(self.client, self.url("review")), "Additional review is pending")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticAidSubmission.objects.exists())
        self.assertEqual(self.get(self.client, self.url("review") + "rehearsal-receipt/").status_code, 404)

    def test_signed_decision_uses_current_handoff_and_preserves_draft(self):
        self.collect_consent()
        self.school.code = DEMO_SCHOOL_A_CODE
        self.school.save(update_fields=["code", "updated_at"])
        grades = []
        for grade in ("elementary", "middle"):
            child = Student.objects.create(school=self.school, first_name=grade.title(), last_name="Fictional")
            link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
            self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 200)
            grades.append((child.pk, grade))
        with self.settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=True):
            record_fictional_school_plan(
                user=self.actor, school_id=self.school.pk, academic_year_id=self.year.pk, plan=FICTIONAL_15145_PLAN,
            )
        self.enterContext(self.settings(JIREH_SAVED_NEED_FIXTURE=SavedNeedFixture(
            self.school.pk, self.year.pk, self.household.pk, tuple(grades),
        )))
        answers = self.rows(value="0.00")
        answers.update({
            "income-0-value": "40000.00", "income-0-period_end": "2026-12-31",
            "assets-0-as_of_date": "2026-06-30", "liabilities-0-as_of_date": "2026-06-30",
        })
        self.assertEqual(self.form("questionnaire", answers).status_code, 302)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 200)
        digest = self.get(self.client, self.url("review")).context["review"]["digest"]
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        self.assertEqual(self.form("prepayment_handoff", {"state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}).status_code, 302)
        handoff = SyntheticPrepaymentHandoff.objects.get()
        director = Client(enforce_csrf_checks=True)
        self.verified(director)
        case_args = (self.school.pk, self.year.pk, self.draft.pk)
        case = reverse("jireh_workspace_case", args=case_args)
        payload = {
            "handoff": str(handoff.pk), "decision_revision": 0, "questionnaire_revision": 1,
            "plan_revision": 1, "amount": "250.00", "confirmed": "yes",
        }

        def post_decision(form=None, *, client=director, csrf=True, args=case_args):
            headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN}
            if csrf:
                headers["HTTP_X_CSRFTOKEN"] = client.cookies[settings.CSRF_COOKIE_NAME].value
            return client.post(
                reverse("jireh_signed_need_decision", args=args), urlencode(form or payload),
                content_type="application/x-www-form-urlencoded", secure=True, **headers,
            )

        self.assertNotContains(self.get(director, case), "Record a fictional need decision")
        self.assertNotContains(self.get(director, case), "Fictional school-year aid budget")
        self.assertEqual(post_decision().status_code, 403)
        permission = Permission.objects.get(content_type__app_label="financial_aid", codename="add_fictionalneeddecision")
        self.actor.user_permissions.add(permission)
        self.assertContains(self.get(director, case), "Record a fictional need decision")
        unrelated = Permission.objects.get(content_type__app_label="auth", codename="change_user")
        self.actor.user_permissions.add(unrelated)
        self.assertEqual(self.get(director, case).status_code, 403)
        self.actor.user_permissions.remove(unrelated)
        self.assertEqual(post_decision(csrf=False).status_code, 403)
        self.assertEqual(post_decision(client=self.client).status_code, 403)
        self.assertEqual(post_decision(args=(self.other_school.pk, self.other_year.pk, self.draft.pk)).status_code, 403)
        self.assertEqual(post_decision({**payload, "handoff": str(uuid4())}).status_code, 409)
        self.assertEqual(post_decision({**payload, "amount": "50000.00"}).status_code, 409)
        for _ in range(2):
            response = post_decision()
            self.assertRedirects(response, case, fetch_redirect_response=False)
        row = FictionalNeedDecision.objects.get()
        self.assertEqual((row.revision, row.handoff_id, row.receipt_id, row.amount_cents),
                         (1, handoff.pk, None, 25_000))
        page = self.get(director, case)
        self.assertContains(page, "Fictional school-year aid budget")
        self.assertContains(page, '<dd id="signed-budget-allocated">$250.00</dd>', html=True)
        remaining = FICTIONAL_15145_PLAN.annual_aid_budget_cents - 25_000
        self.assertContains(page, f'<dd id="signed-budget-remaining">${remaining / 100:,.2f}</dd>', html=True)
        family = self.get(self.client, self.family())
        self.assertContains(family, "$250.00")
        self.assertNotContains(family, "Fictional school-year aid budget")
        other_parent = get_user_model().objects.create_user(
            username="second-fictional-parent", password=fixtures.PASSWORD,
        )
        HouseholdAccess.objects.create(user=other_parent, household=self.household)
        other_family = Client(enforce_csrf_checks=True)
        self.assertEqual(self.login_family(other_family, other_parent).status_code, 200)
        self.assertNotContains(self.get(other_family, self.family()), "$250.00")

        adjustment = {**payload, "decision_revision": 1, "amount": "175.50"}
        self.assertRedirects(post_decision(adjustment), case, fetch_redirect_response=False)
        page = self.get(director, case)
        self.assertContains(page, '<dd id="signed-budget-allocated">$175.50</dd>', html=True)
        remaining = FICTIONAL_15145_PLAN.annual_aid_budget_cents - 17_550
        self.assertContains(page, f'<dd id="signed-budget-remaining">${remaining / 100:,.2f}</dd>', html=True)
        self.assertContains(self.get(self.client, self.family()), "$175.50")

        self.assertEqual(self.upload(_ALLOWED_FIXTURES[1]).status_code, 200)
        self.assertEqual(post_decision(adjustment).status_code, 409)
        self.assertNotContains(self.get(self.client, self.family()), "$175.50")
        self.assertEqual(FictionalNeedDecision.objects.count(), 2)
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                FictionalNeedDecision.objects.update(amount_cents=1)
            values = FictionalNeedDecision.objects.values(
                "application_id", "questionnaire_id", "questionnaire_revision", "plan_id", "actor_user_id",
                "amount_cents", "need_cents", "remaining_budget_cents", "calculation_version", "dataset_sha256",
            ).get(revision=2)
            with self.assertRaises(IntegrityError), transaction.atomic():
                FictionalNeedDecision.objects.bulk_create([FictionalNeedDecision(**values, revision=3)])
        self.actor.user_permissions.remove(permission)
        self.assertEqual(post_decision().status_code, 403)
        self.assertNotContains(self.get(director, case), "Fictional school-year aid budget")
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_separate_prepayment_handoff_tracks_the_exact_review(self):
        from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION, SubmissionContractError
        from .synthetic_consent import record_collection_consent, record_review_consent, withdraw_consent
        from .synthetic_pending_payment import (
            prepare_pending_payment, refresh_pending_payment, withdraw_pending_payment,
        )
        scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                     academic_year_id=self.year.pk)
        collection = record_collection_consent(**scope, action_id=uuid4(), use_affirmed=True,
                                               use_version=USE_CONSENT_VERSION)

        def affirm_review(digest):
            return record_review_consent(
                **scope, action_id=uuid4(), collection_id=collection.pk, expected_digest=digest,
                use_affirmed=True, use_version=USE_CONSENT_VERSION,
                accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION,
            )

        child = Student.objects.create(school=self.school, first_name="Fictional", last_name="Child")
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
        self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 200)
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 302)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 200)

        current = self.get(self.client, self.url("review"))
        digest = current.context["review"]["digest"]
        payload = {"state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}
        director = Client(enforce_csrf_checks=True)
        self.verified(director)
        case = reverse("jireh_customer_case", args=(self.school.pk, self.year.pk, self.draft.pk))
        self.assertFalse(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])
        self.assertEqual(self.form("prepayment_handoff", payload).status_code, 409)
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        self.assertFalse(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])

        review_page = self.get(self.client, self.url("review"))
        self.assertContains(review_page, "Share this confirmed fictional draft with your school’s financial aid director.")
        self.assertContains(review_page, 'name="notice_version" value="fictional-handoff-v1"')
        old_payload = {"state_digest": digest, "handed_off": "yes"}
        self.assertEqual(self.form("prepayment_handoff", old_payload).status_code, 400)
        self.assertEqual(self.form("prepayment_handoff", {**payload, "notice_version": "old"}).status_code, 400)
        self.assertFalse(SyntheticPrepaymentHandoff.objects.exists())
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPrepaymentHandoff.objects.bulk_create([
                    SyntheticPrepaymentHandoff(confirmation=SyntheticApplicationReview.objects.get()),
                ])
        self.assertEqual(self.form("prepayment_handoff", payload, csrf=False).status_code, 403)
        self.assertEqual(self.form("prepayment_handoff", payload, client=director, csrf=False).status_code, 403)
        self.assertEqual(self.form("prepayment_handoff", payload).status_code, 302)
        self.assertEqual(self.form("prepayment_handoff", payload).status_code, 302)
        self.assertContains(self.get(self.client, self.url("review")), "Current draft handed off")
        self.assertTrue(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])
        recorded = SyntheticPrepaymentHandoff.objects.get()
        self.assertEqual(recorded.notice_version, "fictional-handoff-v1")
        prepare = dict(scope, handoff_id=recorded.pk, disclosure_version="fictional-review-v1")
        with self.assertRaises(SubmissionContractError):
            prepare_pending_payment(**(prepare | {"disclosure_version": "unapproved"}))
        with self.assertRaises(Http404):
            refresh_pending_payment(**(scope | {"school_id": self.other_school.pk}))
        with self.assertRaisesRegex(SubmissionContractError, "consent_review_required"):
            prepare_pending_payment(**prepare)
        self.assertFalse(SyntheticPendingPayment.objects.exists())
        consent = affirm_review(digest)
        if connection.vendor == "postgresql":
            for invalid_consent in (None, collection):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    SyntheticPendingPayment.objects.bulk_create([SyntheticPendingPayment(
                        application=self.draft, handoff=recorded, consent_receipt=invalid_consent,
                        disclosure_version="fictional-review-v1", fee_amount_cents=5500,
                        fee_currency="USD", fee_obligation_key=f"jireh:household-application-fee:v1:{self.draft.pk}",
                    )])
            barrier = Barrier(2)

            def prepare_concurrently():
                try:
                    barrier.wait(timeout=10)
                    return prepare_pending_payment(**prepare).pk
                finally:
                    connection.close()

            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(prepare_concurrently) for _ in range(2)]
                first_id, second_id = [future.result(timeout=30) for future in futures]
            self.assertEqual(first_id, second_id)
            attempt = SyntheticPendingPayment.objects.get(pk=first_id)
        else:
            attempt = prepare_pending_payment(**prepare)
        with patch("jireh.financial_aid.synthetic_prepayment_handoff.read_fictional_application_review",
                   side_effect=OSError("fictional evidence temporarily unavailable")):
            with self.assertRaises(OSError):
                prepare_pending_payment(**prepare)
            with self.assertRaises(OSError):
                refresh_pending_payment(**scope)
        attempt.refresh_from_db()
        self.assertIsNone(attempt.invalidated_at)
        self.assertEqual(prepare_pending_payment(**prepare).pk, attempt.pk)
        self.assertEqual(refresh_pending_payment(**scope).pk, attempt.pk)
        self.assertEqual((attempt.fee_amount_cents, attempt.fee_currency), (5500, "USD"))
        self.assertEqual(attempt.consent_receipt_id, consent.pk)
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPendingPayment.objects.filter(pk=attempt.pk).update(fee_amount_cents=1)
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPendingPayment.objects.filter(pk=attempt.pk).update(
                    consent_receipt=collection, invalidated_at=timezone.now(),
                )
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPendingPayment.objects.filter(pk=attempt.pk).delete()
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPrepaymentHandoff.objects.update(notice_version=None)
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPrepaymentHandoff.objects.update(confirmation_id=SyntheticApplicationReview.objects.get().pk)
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPrepaymentHandoff.objects.all().delete()
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[1]).status_code, 200)
        with self.assertRaises(SubmissionContractError):
            prepare_pending_payment(**prepare)
        attempt.refresh_from_db()
        self.assertIsNotNone(attempt.invalidated_at)
        self.assertIsNone(refresh_pending_payment(**scope))
        self.assertFalse(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])
        self.assertEqual(self.form("questionnaire", self.rows(1, "800.00")).status_code, 302)
        self.assertEqual(self.form("prepayment_handoff", payload).status_code, 409)
        self.assertFalse(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])

        new_digest = self.get(self.client, self.url("review")).context["review"]["digest"]
        self.assertEqual(self.form("review", {"state_digest": new_digest, "reviewed": "yes"}).status_code, 302)
        new_payload = {"state_digest": new_digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}
        self.assertEqual(self.form("prepayment_handoff", new_payload).status_code, 302)
        self.assertEqual(SyntheticPrepaymentHandoff.objects.count(), 2)
        next_handoff = SyntheticPrepaymentHandoff.objects.exclude(pk=recorded.pk).get()
        next_consent = affirm_review(new_digest)
        next_attempt = prepare_pending_payment(**(prepare | {"handoff_id": next_handoff.pk}))
        self.assertEqual(next_attempt.consent_receipt_id, next_consent.pk)
        withdraw = {"action": "withdraw_attempt", "attempt_id": str(attempt.pk), "confirmed": "yes"}
        self.assertEqual(self.form("consent", withdraw, csrf=False).status_code, 403)
        self.assertEqual(self.form("consent", withdraw | {"confirmed": "no"}).status_code, 400)
        self.assertEqual(self.form("consent", withdraw | {"attempt_id": str(uuid4())}).status_code, 404)
        self.assertEqual(self.form("consent", withdraw, scope=self.other_scope).status_code, 404)
        self.assertEqual(self.form("consent", withdraw).status_code, 302)
        self.assertEqual(refresh_pending_payment(**scope).pk, next_attempt.pk)
        self.assertContains(self.get(self.client, self.url("review")), "Withdraw fictional payment readiness")
        current_withdrawal = withdraw | {"attempt_id": str(next_attempt.pk)}
        self.assertEqual(self.form("consent", current_withdrawal).status_code, 302)
        self.assertEqual(self.form("consent", current_withdrawal).status_code, 302)
        self.assertIsNone(refresh_pending_payment(**scope))
        self.assertContains(self.get(self.client, self.url("review")), "Previous attempt is no longer current.")
        # Collection withdrawal invalidates the exact active payment attempt.
        withdraw_consent(**scope, receipt_id=collection.pk)
        next_attempt.refresh_from_db()
        self.assertIsNotNone(next_attempt.invalidated_at)
        withdrawn = withdraw_pending_payment(**scope, attempt_id=next_attempt.pk)
        self.assertEqual(withdraw_pending_payment(**scope, attempt_id=next_attempt.pk).pk, withdrawn.pk)
        with self.assertRaisesRegex(SubmissionContractError, "submission_pending_attempt_invalidated"):
            prepare_pending_payment(**(prepare | {"handoff_id": next_handoff.pk}))
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, "DRAFT")
        self.assertFalse(SyntheticAidSubmission.objects.exists())
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticPendingPayment.objects.filter(pk=withdrawn.pk).update(invalidated_at=None)
        self.assertIsNone(refresh_pending_payment(**scope))
        self.assertTrue(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])
        self.assertEqual(self.form("contributor_exception", {}).status_code, 302)
        self.assertEqual(self.form("prepayment_handoff", new_payload).status_code, 409)
        self.assertFalse(self.get(director, case).json()["financial_evidence"]["prepayment_handoff_current"])
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_durable_consent_receipts_are_review_bound_and_replay_safe(self):
        from .models import SyntheticConsentReceipt
        from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION, SubmissionContractError
        from .synthetic_consent import record_collection_consent, record_review_consent, read_current_consent, withdraw_consent
        scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                     academic_year_id=self.year.pk)
        collection_inputs = dict(scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        with self.assertRaisesRegex(SubmissionContractError, "consent_affirmation_required"):
            record_collection_consent(**(collection_inputs | {"use_affirmed": 1}))
        with self.assertRaises(Http404):
            record_collection_consent(**(collection_inputs | {"school_id": self.other_school.pk}))
        collection = record_collection_consent(**collection_inputs)
        self.assertEqual(record_collection_consent(**collection_inputs).pk, collection.pk)
        with self.assertRaisesRegex(SubmissionContractError, "consent_action_conflict"):
            record_collection_consent(**(collection_inputs | {"action_id": uuid4()}))
        child = Student.objects.create(school=self.school, first_name="Fictional", last_name="Child")
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
        self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 200)
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 302)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 200)
        digest = self.get(self.client, self.url("review")).context["review"]["digest"]
        review_inputs = dict(scope, action_id=uuid4(), collection_id=collection.pk, expected_digest=digest,
                             use_affirmed=True, use_version=USE_CONSENT_VERSION,
                             accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION)
        with self.assertRaisesRegex(SubmissionContractError, "submission_review_changed"):
            record_review_consent(**review_inputs)
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        with self.assertRaisesRegex(SubmissionContractError, "submission_attestation_required"):
            record_review_consent(**(review_inputs | {"accuracy_affirmed": False}))
        with self.assertRaisesRegex(SubmissionContractError, "consent_collection_required"):
            record_review_consent(**(review_inputs | {"collection_id": uuid4()}))
        receipt = record_review_consent(**review_inputs)
        self.assertEqual(record_review_consent(**review_inputs).pk, receipt.pk)
        self.assertEqual(SyntheticConsentReceipt.objects.count(), 2)
        records = read_current_consent(**scope, expected_digest=digest)
        self.assertEqual(tuple(r.purpose.value for r in records), ("COLLECTION", "REVIEW_USE", "REVIEW_ACCURACY"))
        self.assertEqual(tuple(r.review_digest for r in records), (None, digest, digest))
        self.assertEqual(tuple(r.scope.actor_user_id for r in records), (self.parent.pk,) * 3)
        if connection.vendor == "postgresql":
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticConsentReceipt.objects.filter(pk=receipt.pk).update(action_id=uuid4())
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticConsentReceipt.objects.filter(pk=receipt.pk).delete()
        withdrawn = withdraw_consent(**scope, receipt_id=receipt.pk)
        self.assertEqual(withdraw_consent(**scope, receipt_id=receipt.pk).withdrawn_at, withdrawn.withdrawn_at)
        with self.assertRaisesRegex(SubmissionContractError, "consent_review_required"):
            read_current_consent(**scope, expected_digest=digest)
        with self.assertRaisesRegex(SubmissionContractError, "consent_action_conflict"):
            record_review_consent(**review_inputs)
        new_receipt = record_review_consent(**(review_inputs | {"action_id": uuid4()}))
        self.assertNotEqual(new_receipt.pk, receipt.pk)
        self.assertEqual(self.form("questionnaire", self.rows(1, "800.00")).status_code, 302)
        with self.assertRaisesRegex(SubmissionContractError, "submission_review_changed"):
            read_current_consent(**scope, expected_digest=digest)
        withdraw_consent(**scope, receipt_id=collection.pk)
        with self.assertRaisesRegex(SubmissionContractError, "consent_action_conflict"):
            record_collection_consent(**collection_inputs)
        renewed = record_collection_consent(**(collection_inputs | {"action_id": uuid4()}))
        self.assertNotEqual(renewed.pk, collection.pk)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_collection_consent_denies_disabled_profile_revocation_and_cross_scope(self):
        from .models import SyntheticConsentReceipt
        from .submission_contract import USE_CONSENT_VERSION, SubmissionContractError
        from .synthetic_consent import record_collection_consent, withdraw_consent
        from jireh.schools.grant_admin import revoke_household_access
        scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                     academic_year_id=self.year.pk)
        inputs = dict(scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        with self.settings(JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE=False), self.assertRaises(Http404):
            record_collection_consent(**inputs)
        receipt = record_collection_consent(**inputs)
        if connection.vendor == "postgresql":
            wrong_grant = HouseholdAccess.objects.get(household=self.other_household, user=self.parent)
            with self.assertRaises(IntegrityError), transaction.atomic():
                SyntheticConsentReceipt.objects.bulk_create([SyntheticConsentReceipt(
                    application=self.draft, grant=wrong_grant, grant_epoch=wrong_grant.updated_at,
                    action_id=uuid4(), use_version=receipt.use_version, use_digest=receipt.use_digest,
                )])
        revoke_household_access(actor=self.actor, school_id=self.school.pk,
                                household_id=self.household.pk, subject_user_id=self.parent.pk)
        with self.assertRaises(Http404):
            record_collection_consent(**inputs)
        with self.assertRaises(Http404):
            withdraw_consent(**scope, receipt_id=receipt.pk)
        self.assertEqual(SyntheticConsentReceipt.objects.count(), 1)
        self.assertIsNone(SyntheticConsentReceipt.objects.get(pk=receipt.pk).withdrawn_at)

    def test_signed_director_can_resolve_contributor_hold_and_family_can_handoff(self):
        self.collect_consent()
        child = Student.objects.create(school=self.school, first_name="Fictional", last_name="Child")
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk)
        self.assertEqual(self.post(self.client, self.url("select", child.pk), {}, self.csrf()).status_code, 200)
        self.assertEqual(self.form("questionnaire", self.rows()).status_code, 302)
        self.assertEqual(self.upload(_ALLOWED_FIXTURES[0]).status_code, 200)
        digest = self.get(self.client, self.url("review")).context["review"]["digest"]
        self.assertEqual(self.form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        self.assertEqual(self.form("contributor_exception", {}).status_code, 302)
        handoff = {"state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1"}
        self.assertEqual(self.form("prepayment_handoff", handoff).status_code, 409)

        director = Client(enforce_csrf_checks=True)
        self.verified(director)
        args = (self.school.pk, self.year.pk, self.draft.pk)
        case = reverse("jireh_workspace_case", args=args)
        self.assertNotContains(self.get(director, case), "Record contributor decision")
        self.assertNotContains(self.get(director, case), "Additional review is pending.")
        permission = Permission.objects.get(
            content_type__app_label="schools", codename="view_fictionalcontributorexception",
        )
        self.actor.user_permissions.add(permission)
        page = self.get(director, case)
        self.assertContains(page, "Record contributor decision")
        self.assertEqual(page["Referrer-Policy"], "same-origin")

        def decide(outcome="alternate_evidence_accepted", *, client=director, csrf=True, case_args=args):
            headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN}
            if csrf:
                headers["HTTP_X_CSRFTOKEN"] = client.cookies[settings.CSRF_COOKIE_NAME].value
            return client.post(
                reverse("jireh_workspace_contributor_decision", args=case_args),
                urlencode({"decision": outcome}), content_type="application/x-www-form-urlencoded",
                secure=True, **headers,
            )

        self.assertEqual(decide(csrf=False).status_code, 403)
        self.assertEqual(decide(client=self.client).status_code, 403)
        self.assertEqual(decide(case_args=(self.other_school.pk, self.other_year.pk, self.draft.pk)).status_code, 403)
        out_of_scope_household = Household.objects.create(school=self.school, name="Out-of-scope fictional family")
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=((self.school.pk, out_of_scope_household.pk, self.year.pk),)):
            self.assertEqual(decide().status_code, 404)
        self.actor.user_permissions.remove(permission)
        self.assertEqual(decide().status_code, 404)
        self.assertFalse(FictionalContributorDecision.objects.exists())
        self.actor.user_permissions.add(permission)

        for _ in range(2):
            self.assertRedirects(decide(), case, fetch_redirect_response=False)
        self.assertEqual(decide("contributor_exception_approved").status_code, 409)
        resolution = FictionalContributorDecision.objects.get(marker__application=self.draft)
        self.assertEqual(resolution.decided_by_id, self.actor.pk)
        self.assertEqual(resolution.outcome, "alternate_evidence_accepted")
        self.assertContains(self.get(director, case), "Alternate evidence accepted")
        self.actor.user_permissions.remove(permission)
        self.assertNotContains(self.get(director, case), "Alternate evidence accepted")
        family_review = self.get(self.client, self.url("review"))
        self.assertContains(family_review, "Additional review completed.")
        self.assertNotContains(family_review, "Alternate evidence accepted")
        self.assertEqual(self.form("prepayment_handoff", handoff).status_code, 302)
        self.assertEqual(SyntheticPrepaymentHandoff.objects.count(), 1)
        self.assertFalse(SyntheticAidSubmission.objects.exists())

    def test_financial_admission_uses_current_durable_tenant_identity(self):
        self.assertTrue(financial_scope_allowed(*self.scope))
        self.assertTrue(financial_school_allowed(self.school.pk, self.year.pk))
        self.assertTrue(financial_school_allowed(self.school.pk))
        self.assertFalse(financial_school_allowed(self.other_school.pk))
        self.assertFalse(financial_school_allowed(self.school.pk, self.other_year.pk))
        other = Household.objects.create(school=self.school, name="Unadmitted fictional family")
        HouseholdAccess.objects.create(user=self.parent, household=other)
        other_scope = (self.school.pk, other.pk, self.year.pk)
        self.assertFalse(financial_scope_allowed(*other_scope))
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(self.scope, other_scope)):
            self.assertTrue(financial_scope_allowed(*other_scope))
            Household.objects.filter(pk=self.household.pk).update(is_active=False)
            self.assertFalse(financial_scope_allowed(*self.scope))
            self.assertTrue(financial_school_allowed(self.school.pk, self.year.pk))
        self.assertFalse(financial_school_allowed(self.school.pk, self.year.pk))
        self.assertEqual(self.get(self.client, self.url("questionnaire")).status_code, 404)
        Household.objects.filter(pk=self.household.pk).update(is_active=True)
        self.assertTrue(financial_scope_allowed(*self.scope))
        self.school.is_active = False
        self.school.save(update_fields=["is_active", "updated_at"])
        self.assertFalse(financial_scope_allowed(*self.scope))
        self.assertFalse(financial_school_allowed(self.school.pk))

    def test_configured_stale_and_cross_school_financial_scopes_fail_closed(self):
        invalid = (
            (self.school.pk, uuid4(), self.year.pk),
            (self.school.pk, self.other_household.pk, self.year.pk),
            (self.school.pk, self.household.pk, self.other_year.pk),
            (self.school.pk, self.household.pk, uuid4()),
        )
        for scope in invalid:
            with self.subTest(scope=scope), self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(scope,)):
                self.assertFalse(financial_scope_allowed(*scope))
                self.assertFalse(financial_school_allowed(scope[0]))
                self.assertFalse(financial_school_allowed(scope[0], scope[2]))
        self.assertFalse(financial_scope_allowed(str(self.school.pk), self.household.pk, self.year.pk))
        self.assertFalse(financial_school_allowed(self.school.pk, "invalid"))
        with self.settings(JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE=False):
            self.assertFalse(financial_scope_allowed(*self.scope))
            self.assertFalse(financial_school_allowed(self.school.pk))

    def test_exact_scope_roles_revocation_and_profile_boundaries(self):
        for name in ("questionnaire", "documents", "review"):
            self.assertEqual(self.get(self.client, self.url(name, scope=self.other_scope)).status_code, 404)
        other = get_user_model().objects.create_user(username="unmarked-family", password=fixtures.PASSWORD)
        HouseholdAccess.objects.create(user=other, household=self.household)
        unmarked = Client(enforce_csrf_checks=True)
        unmarked.force_login(other)
        self.assertEqual(self.get(unmarked, self.url("questionnaire")).status_code, 403)
        director = Client(enforce_csrf_checks=True)
        self.verified(director)
        self.assertEqual(self.get(director, self.url("review")).status_code, 403)
        for values in ({"JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE": False},
                       {"JIREH_SYNTHETIC_SUBMISSION_ONLY": True},
                       {"JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE": True},
                       {"JIREH_FINANCIAL_FIXTURE_SCOPES": ()},
                       {"JIREH_SYNTHETIC_QUESTIONNAIRE_KEY": b"bad"},
                       {"ROOT_URLCONF": "jireh.runtime.customer_portal_urls"},
                       {"ROOT_URLCONF": "jireh.runtime.urls"}):
            url = self.url("questionnaire")
            with self.settings(**values):
                self.assertEqual(self.get(self.client, url).status_code, 404)
        HouseholdAccess.objects.filter(user=self.parent, household=self.household).update(is_active=False)
        self.assertEqual(self.get(self.client, self.url("questionnaire")).status_code, 404)
        self.assertFalse(SyntheticQuestionnaireDraft.objects.exists())
        self.assertFalse(FinancialDocument.objects.exists())
        self.assertFalse(SyntheticApplicationReview.objects.exists())
