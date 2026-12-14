"""Opt-in browser acceptance of the existing fixture-only financial profile."""
import base64
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
from decimal import Decimal
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth.models import Permission

from cryptography.hazmat.primitives import serialization
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE
from jireh.schools.models import AcademicYear, DirectorWebAuthnCredential, Household, HouseholdAccess, Student
from jireh.schools.operator_browser_acceptance import _database_readback, _https_server
from jireh.schools.saved_need_workspace import SavedNeedFixture
from jireh.schools.services import link_student_to_household
from . import test_customer_director_sessions as fixtures
from . import test_customer_financial_portal as financial
from . import test_submitted_aid as submitted_fixtures
from .test_submitted_aid_readers import SubmittedAidReaderFixture
from .test_synthetic_tax_income import TAX_INCOME_SETTINGS, TaxIncomeFixture
from .annual_school_plan import FICTIONAL_15145_PLAN
from .models import (
    AidApplication, FictionalNeedDecision, FictionalSchoolPlanRevision, SyntheticAidOffer, SyntheticAidSubmission,
    SyntheticAidPolicyRevision, SyntheticAmendmentDecision, SyntheticPaymentEvent,
    SyntheticApplicationReview, SyntheticFinalSubmission, SyntheticFinalSubmissionAudit,
    SyntheticIntakeWindow, SyntheticPendingPayment, SyntheticQuestionnaireDraft,
    SyntheticSubmittedAssessment, SyntheticStudentAidDecision, SyntheticStudentAidDecisionAudit,
    SyntheticTaxWageReview,
)
from .school_plan_revisions import record_fictional_school_plan
from .buckets import AidBucket
from .fictional_planning_need import fictional_planning_context
from .saved_fictional_need import SavedFictionalNeedContext, calculate_saved_fictional_need
from .submitted_aid import read_submitted_residence_review, record_synthetic_aid_policy
from .submitted_aid_policy import SubmittedAidBucketEvidence, SubmittedAidFixture, SubmittedAidStudent, canonical, fixture_json
from .synthetic_amendments import read_effective_director_submission
from jireh.schools.workspace_questionnaire import fictional_questionnaire_policy
from .synthetic_document_views import _ALLOWED_FIXTURES
from .synthetic_settlement import record_fictional_payment_event



def _financial_browser(playwright, port, pin):
    browser = playwright.chromium.launch(headless=True, args=[
        "--no-proxy-server",
        f"--host-resolver-rules=MAP {fixtures.RP}:443 127.0.0.1:{port}, MAP * ~NOTFOUND",
        f"--ignore-certificate-errors-spki-list={pin}",
    ])
    try:
        context = browser.new_context(service_workers="block")
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith(fixtures.ORIGIN + "/") else route.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        return browser, context, page, errors
    except BaseException:
        browser.close()
        raise


def _prepare_unpaid_submission(page, expect):
    """Use the same exact consent and unpaid assertions for both financial bases."""
    page.get_by_role("checkbox", name="I reviewed this saved fictional application.").check()
    page.get_by_role("button", name="Confirm fictional review").click()
    page.get_by_role("checkbox", name="Reaffirm the use clause for this fictional review.").check()
    page.get_by_role("checkbox", name="Attest to the accuracy of this fictional review.").check()
    page.get_by_role("button", name="Record fictional review consent").click()
    page.get_by_role("checkbox", name="Share this confirmed fictional draft with your school’s financial aid director.").check()
    page.get_by_role("button", name="Hand off confirmed draft").click()
    page.get_by_role("checkbox", name="Prepare this fictional $55 fee obligation without collecting payment.").check()
    page.get_by_role("button", name="Prepare fictional payment readiness").click()
    expect(page.locator("#submission-readiness-status")).to_have_text("Awaiting fictional settlement")
    expect(page.get_by_role("button", name="Submit fictional application")).to_have_count(0)

@override_settings(**financial.CustomerFinancialPortalTests._overridden_settings)
class AuthenticatedFinancialBrowserAcceptance(TransactionTestCase):
    """Use shared-memory test DB and real HTTPS sessions, not force_login."""

    def setUp(self):
        fixtures.DirectorSessionTests.setUp(self)
        self.scope = (self.school.pk, self.household.pk, self.year.pk)
        self.school.code = DEMO_SCHOOL_A_CODE
        self.school.save(update_fields=["code", "updated_at"])
        grades = []
        for grade in ("elementary", "middle"):
            child = Student.objects.create(
                school=self.school, first_name=grade.title(), last_name="Fictional",
            )
            link_student_to_household(
                school_id=self.school.pk, household_id=self.household.pk, student_id=child.pk,
            )
            grades.append((child.pk, grade))
        # Seed the identical fictional school plan used by the case API tests.
        # Never enable rehearsal receipts or awards while the HTTP server runs.
        with self.settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=True):
            record_fictional_school_plan(
                user=self.actor, school_id=self.school.pk,
                academic_year_id=self.year.pk, plan=FICTIONAL_15145_PLAN,
            )
        self.actor.user_permissions.add(
            Permission.objects.get(content_type__app_label="financial_aid", codename="add_fictionalneeddecision"),
            Permission.objects.get(content_type__app_label="schools", codename="view_fictionalcontributorexception"),
        )
        self.enterContext(self.settings(
            JIREH_FINANCIAL_FIXTURE_SCOPES=(self.scope,),
            JIREH_SAVED_NEED_FIXTURE=SavedNeedFixture(
                self.school.pk, self.year.pk, self.household.pk, tuple(grades),
            ),
        ))

    def _family_login(self, page, expect):
        page.goto(fixtures.ORIGIN + "/customer/")
        form = page.locator("section").filter(has=page.get_by_role("heading", name="Family sign-in"))
        form.get_by_label("Username").fill(self.parent.username)
        form.get_by_label("Password").fill(fixtures.PASSWORD)
        form.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.get_by_role("heading", name="Your workspace")).to_be_visible(timeout=15000)

    def _director_login(self, context, page, expect, case_url):
        page.goto(fixtures.ORIGIN + "/customer/")
        form = page.locator("section").filter(
            has=page.get_by_role("heading", name="School director sign-in"),
        )
        form.get_by_label("School reference").fill(str(self.school.pk))
        form.get_by_label("Username").fill(self.actor.username)
        form.get_by_label("Password").fill(fixtures.PASSWORD)
        form.get_by_role("button", name="Continue to security key").click()
        expect(page.get_by_role("heading", name="Verify your security key")).to_be_visible(timeout=15000)
        self.assertEqual(page.goto(case_url).status, 403)
        page.goto(fixtures.ORIGIN + "/customer/")
        cdp = context.new_cdp_session(page)
        cdp.send("WebAuthn.enable")
        authenticator = cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "usb", "hasResidentKey": False,
            "hasUserVerification": True, "isUserVerified": True,
            "automaticPresenceSimulation": True,
        }})["authenticatorId"]
        private = self.key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        sign_count = _database_readback(lambda: type(self.credential).objects.get(pk=self.credential.pk).sign_count)
        cdp.send("WebAuthn.addCredential", {"authenticatorId": authenticator, "credential": {
            "credentialId": base64.b64encode(fixtures.CREDENTIAL_ID).decode(),
            "isResidentCredential": False, "rpId": fixtures.RP,
            "privateKey": base64.b64encode(private).decode(), "signCount": sign_count,
        }})
        page.get_by_role("button", name="Verify security key").click()
        expect(page.get_by_role("heading", name="Your workspace")).to_be_visible(timeout=15000)

    def _save_answers(self, page, expect):
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 0")
        viewport = page.viewport_size
        self.assertIsNotNone(viewport)
        try:
            page.set_viewport_size({"width": 320, "height": 900})
            expect(page.locator("#id_household-0-role")).to_be_visible()
            expect(page.locator("#id_household-1-role")).to_be_visible()
            expect(page.locator("#id_income-0-category")).not_to_be_visible()
            expect(page.locator("#questionnaire-progress")).to_contain_text("Section 1 of")
            page.get_by_role("button", name="Next section", exact=True).click()
            expect(page.locator("#id_income-0-category")).to_be_visible()
            page.get_by_role("button", name="Previous section", exact=True).click()
            expect(page.locator("#id_household-0-role")).to_be_visible()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"),
                            "Household declaration form overflow at 320px")
        finally:
            page.set_viewport_size(viewport)
        for section, category in (("income", "EMPLOYMENT"), ("assets", "CASH"),
                                  ("liabilities", "MORTGAGE"), ("expenses", "HOUSING")):
            page.locator(f'[data-questionnaire-go="{section}"]').click()
            expect(page.locator(f"#id_{section}-0-category")).to_be_visible()
            page.locator(f"#id_{section}-0-category").select_option(category)
            page.locator(f"#id_{section}-0-value").fill("40000.00" if section == "income" else "0.00")
            if section == "income":
                page.locator('[data-financial-section="income"] .financial-row').first.get_by_role(
                    "button", name="Use full reporting year", exact=True).click()
                expect(page.locator("#id_income-0-period_start")).to_have_value("2026-01-01")
                expect(page.locator("#id_income-0-period_end")).to_have_value("2026-12-31")
            elif section == "expenses":
                page.locator(f"#id_{section}-0-period_start").fill("2026-01-01")
                page.locator(f"#id_{section}-0-period_end").fill(
                    "2026-12-31" if section == "income" else "2026-01-31",
                )
            else:
                page.locator(f"#id_{section}-0-as_of_date").fill("2026-06-30")
        expect(page.locator("#questionnaire-save-state")).to_contain_text("Unsaved changes")
        page.get_by_role("button", name="Review all sections", exact=True).click()
        expect(page.locator("#id_income-0-category")).to_be_visible()
        expect(page.locator("#id_expenses-0-category")).to_be_visible()
        page.get_by_role("button", name="Save fictional answers").click()
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 1")
        expect(page.locator("#questionnaire-save-state")).not_to_contain_text("Unsaved changes")
        page.reload()
        self.assertEqual(Decimal(page.locator("#id_income-0-value").input_value()), Decimal("40000.00"))

    def _review_family(self, page, expect, family_url, case_url):
        self._family_login(page, expect)
        family_response = page.goto(family_url)
        self.assertEqual(family_response.status, 200)
        self.assertEqual(family_response.header_value("referrer-policy"), "same-origin")
        for grade in ("Elementary", "Middle"):
            page.get_by_role("checkbox", name=f"Include {grade} Fictional", exact=True).check()
        page.get_by_role("button", name="Save selected students", exact=True).click()
        expect(page.locator("#selected-count")).to_have_text("2 selected")
        page.get_by_role("button", name="Remove Elementary", exact=True).click()
        expect(page.locator("#selected-count")).to_have_text("1 selected")
        page.get_by_role("checkbox", name="Include Elementary Fictional again", exact=True).check()
        page.get_by_role("button", name="Save selected students", exact=True).click()
        expect(page.locator("#selected-count")).to_have_text("2 selected")
        for width in (320, 390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"),
                            f"Family roster overflow at {width}px")
        page.get_by_role("checkbox", name="Affirm this collection clause for the fictional rehearsal.").check()
        consent_url = fixtures.ORIGIN + reverse("jireh_workspace_consent", args=self.scope)
        with page.expect_response(lambda response: response.url == consent_url and response.request.method == "POST") as recorded:
            page.get_by_role("button", name="Record fictional collection consent").click()
        self.assertEqual(recorded.value.status, 302)
        self.assertEqual(recorded.value.request.header_value("origin"), fixtures.ORIGIN)
        expect(page.locator("#collection-consent-status")).to_have_text("Fictional collection consent recorded")
        page.get_by_role("link", name="Open financial questionnaire").click()
        self._save_answers(page, expect)
        page.get_by_role("link", name="Return to annual application").click()
        page.get_by_role("link", name="Manage supporting documents").click()
        with page.expect_download() as sample:
            page.get_by_role("link", name="Original fictional PDF").click()
        path = sample.value.path()
        self.assertEqual(path.read_bytes(), _ALLOWED_FIXTURES[0])
        page.locator("#document-file").set_input_files(str(path))
        page.get_by_role("button", name="Save fictional document").click()
        expect(page.locator("#document-count")).to_have_text("1 listed")
        with page.expect_download() as saved:
            page.get_by_role("link", name="Download saved PDF").click()
        self.assertEqual(saved.value.path().read_bytes(), _ALLOWED_FIXTURES[0])
        page.get_by_role("link", name="Return to annual application").click()
        page.get_by_role("link", name="Review fictional application").click()
        expect(page.locator("#review-status")).to_have_text("Review required")
        page.get_by_role("checkbox", name="I reviewed this saved fictional application.").check()
        page.get_by_role("button", name="Confirm fictional review").click()
        expect(page.locator("#review-status")).to_have_text("Current fictional review confirmed")
        page.get_by_role("checkbox", name="Reaffirm the use clause for this fictional review.").check()
        page.get_by_role("checkbox", name="Attest to the accuracy of this fictional review.").check()
        page.get_by_role("button", name="Record fictional review consent").click()
        expect(page.locator("#review-consent-status")).to_have_text("Current fictional consent and accuracy recorded")
        page.get_by_role("checkbox", name="Share this confirmed fictional draft with your school’s financial aid director.").check()
        page.get_by_role("button", name="Hand off confirmed draft").click()
        expect(page.locator("#prepayment-handoff-status")).to_have_text("Current draft handed off")
        page.get_by_role("checkbox", name="Prepare this fictional $55 fee obligation without collecting payment.").check()
        page.get_by_role("button", name="Prepare fictional payment readiness").click()
        expect(page.locator("#pending-payment-status")).to_have_text("Fictional payment readiness recorded — unpaid")
        page.get_by_role("checkbox", name="Withdraw this unpaid fictional attempt.").check()
        page.get_by_role("button", name="Withdraw fictional payment readiness").click()
        expect(page.locator("#pending-payment-status")).to_contain_text("Previous attempt is no longer current.")
        expect(page.locator("#submission-state")).to_have_text("Application state: DRAFT")
        expect(page.locator("#submission-readiness-status")).to_have_text("Final submission unavailable")
        page.get_by_role("button", name="Request private contributor review").click()
        expect(page.get_by_text("Return to this page for your private review update.")).to_be_visible()
        self.assertEqual(page.goto(case_url).status, 403)
        page.goto(fixtures.ORIGIN + "/customer/")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)

    def test_family_document_navigation(self):
        from playwright.sync_api import expect, sync_playwright

        from .document_lifecycle import create_synthetic_document
        from .submission_contract import USE_CONSENT_VERSION
        from .synthetic_consent import record_collection_consent
        from .synthetic_document_views import _backend, _POLICY

        scope = dict(user=self.parent, school_id=self.school.pk,
                     household_id=self.household.pk, academic_year_id=self.year.pk)
        record_collection_consent(**scope, action_id=uuid4(),
                                  use_affirmed=True, use_version=USE_CONSENT_VERSION)
        for _ in range(26):
            create_synthetic_document(**scope, request_key=str(uuid4()), category="FICTIONAL_TAX",
                                      data=_ALLOWED_FIXTURES[0], policy=_POLICY, backend=_backend())
        url = fixtures.ORIGIN + reverse("jireh_workspace_documents", args=self.scope)
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._family_login(page, expect)
                self.assertEqual(page.goto(url).status, 200)
                expect(page.locator("#document-page-status")).to_have_text("Page 1 of 2 · 26 saved versions")
                expect(page.locator("[data-document-version]")).to_have_count(25)
                page.get_by_role("link", name="Next page", exact=True).click()
                expect(page.locator("#document-page-status")).to_have_text("Page 2 of 2 · 26 saved versions")
                expect(page.locator('[data-document-version="1"]')).to_be_visible()
                expect(page.locator("[data-document-version]")).to_have_count(1)
                with page.expect_download() as saved:
                    page.get_by_role("link", name="Download saved PDF").click()
                self.assertEqual(saved.value.path().read_bytes(), _ALLOWED_FIXTURES[0])
                page.get_by_role("link", name="Previous page", exact=True).click()
                expect(page.locator('[data-document-version="26"]')).to_be_visible()
                page.get_by_role("link", name="Next page", exact=True).click()
                page.get_by_role("button", name="Remove version 1", exact=True).click()
                expect(page.locator("#document-page-status")).to_have_text("Page 1 of 1 · 25 saved versions")
                expect(page.locator('[data-document-version="1"]')).to_have_count(0)
                self.assertEqual(page.goto(url + "?page=2").status, 404)
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    @override_settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=True)
    def test_signed_annual_plan_publication(self):
        from playwright.sync_api import expect, sync_playwright

        self.actor.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="configure_synthetic_aid_policy"))
        plan_path = reverse("jireh_workspace_school_plan", args=(self.school.pk, self.year.pk))
        url = fixtures.ORIGIN + plan_path
        case = fixtures.ORIGIN + reverse("jireh_customer_case", args=(self.school.pk, self.year.pk, self.draft.pk))
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._director_login(context, page, expect, case)
                self.assertEqual(page.goto(url).status, 200)
                page.set_viewport_size({"width": 320, "height": 900})
                expect(page.get_by_role("heading", name="Annual school plan")).to_be_visible()
                page.get_by_role("button", name="Add grade band").press("Enter")
                added = page.get_by_role("group", name="Additional grade band")
                added.get_by_label("Grade band code").fill("upper")
                added.get_by_label("Grade band name").fill("Upper school")
                added.get_by_label("Capacity").fill("90")
                added.get_by_label("Enrolled").fill("73")
                added.get_by_label("Tuition (USD)").fill("14605.25")
                page.get_by_label("Annual aid budget (USD)").fill("260000.00")
                page.get_by_role("checkbox", name="Publish these fictional planning values", exact=False).check()
                page.get_by_role("button", name="Publish annual plan", exact=True).click()
                expect(page.get_by_role("heading", name="Historical plan")).to_be_visible()
                expect(page.get_by_role("cell", name="Upper school")).to_be_visible()
                expect(page.get_by_text("$260,000.00", exact=True)).to_be_visible()
                page.get_by_role("link", name="Previous revision").click()
                expect(page.get_by_text("$250,000.00", exact=True)).to_be_visible()
                expect(page.get_by_role("cell", name="Upper school")).to_have_count(0)
                for width in (320, 390, 768, 1280, 1920):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                self.assertEqual(_database_readback(lambda: FictionalSchoolPlanRevision.objects.get(
                    academic_year=self.year, revision=2).as_plan().grade_bands[-1].tuition_cents), 1460525)
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def test_director_case_pagination(self):
        from playwright.sync_api import expect, sync_playwright

        for number in range(100):
            household = Household.objects.create(school=self.school, name=f"Page household {number}")
            AidApplication.objects.create(school=self.school, academic_year=self.year,
                                          household=household, created_by=self.parent)
        last = str(AidApplication.objects.for_school(self.school.pk).order_by("created_at", "pk").last().pk)
        queue = fixtures.ORIGIN + reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk))
        case = fixtures.ORIGIN + reverse("jireh_customer_case", args=(self.school.pk, self.year.pk, self.draft.pk))
        other = fixtures.ORIGIN + reverse("jireh_workspace_director", args=(self.other_school.pk, self.other_year.pk))
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._director_login(context, page, expect, case)
                self.assertEqual(page.goto(queue).status, 200)
                expect(page.locator("#case-page-status")).to_have_text("Page 1 of 2 · 101 matching records")
                expect(page.locator(".application-records tbody tr")).to_have_count(100)
                page.get_by_label("Application status", exact=True).select_option("DRAFT")
                page.get_by_role("button", name="Filter cases").click()
                page.get_by_role("link", name="Next page").click()
                expect(page.locator("#case-page-status")).to_have_text("Page 2 of 2 · 101 matching records")
                expect(page.locator(".application-records tbody tr")).to_have_count(1)
                expect(page.locator(".application-records")).to_contain_text(last)
                expect(page.get_by_label("Application status", exact=True)).to_have_value("DRAFT")
                page.get_by_role("link", name="Open case").click()
                expect(page.locator("#case-child-count")).to_have_text("0")
                page.goto(queue + "?page=2&status=DRAFT")
                for width in (320, 390, 768, 1280, 1920):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                page.get_by_role("link", name="Previous page").click()
                expect(page.locator(".application-records tbody tr")).to_have_count(100)
                page.get_by_label("Application reference (optional)").fill(last)
                page.get_by_role("button", name="Filter cases").click()
                expect(page.locator(".application-records tbody tr")).to_have_count(1)
                expect(page.locator(".application-records")).to_contain_text(last)
                self.assertEqual(page.goto(queue + "?page=0").status, 400)
                self.assertEqual(page.goto(other + "?page=2").status, 403)
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def test_family_to_director(self):
        from playwright.sync_api import expect, sync_playwright

        family_url = fixtures.ORIGIN + reverse("jireh_workspace_family", args=self.scope)
        case_args = (self.school.pk, self.year.pk, self.draft.pk)
        case_url = fixtures.ORIGIN + reverse("jireh_customer_case", args=case_args)
        case_page = fixtures.ORIGIN + reverse("jireh_workspace_case", args=case_args)
        other = fixtures.ORIGIN + reverse(
            "jireh_workspace_director", args=(self.other_school.pk, self.other_year.pk),
        )
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._review_family(page, expect, family_url, case_url)
                self.assertTrue(page.evaluate("window.isSecureContext"))
                self.assertEqual(_database_readback(lambda: SyntheticQuestionnaireDraft.objects.get(
                    application_id=self.draft.pk,
                ).revision), 1)
                self.assertEqual(_database_readback(SyntheticApplicationReview.objects.count), 1)
                self._director_login(context, page, expect, case_url)
                queue_url = fixtures.ORIGIN + reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk))
                self.assertEqual(page.goto(queue_url).status, 200)
                expect(page.get_by_role("heading", name="Director workload")).to_be_visible()
                for width in (320, 390, 768, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"),
                                    f"Director workload overflow at {width}px")
                self.assertEqual(page.goto(case_page).status, 200)
                expect(page.locator("#case-child-count")).to_have_text("2")
                panel = page.get_by_role("region", name="Fictional assessment evidence")
                expect(panel.get_by_text("Need estimate held pending contributor review.")).to_be_visible()
                expect(panel.locator("#director-prepayment-handoff")).to_have_text("No current fictional handoff")
                expect(page.get_by_role("button", name="Record fictional need decision")).to_have_count(0)
                page.get_by_label("Review decision").select_option("alternate_evidence_accepted")
                page.get_by_role("button", name="Record contributor decision").click()
                expect(page.get_by_text("Alternate evidence accepted", exact=True)).to_be_visible()
                expect(panel.get_by_text("$13,959.00", exact=True)).to_be_visible()
                expect(panel.locator("#director-prepayment-handoff")).to_have_text("Current fictional draft handed off")
                expect(panel.get_by_text("Questionnaire revision 1 · School plan revision 1", exact=True)).to_be_visible()
                expect(panel.get_by_text("Combined recommendation and award decision unavailable.", exact=True)).to_be_visible()
                decision_form = page.get_by_role("region", name="Record a fictional need decision")
                decision_form.get_by_label("Fictional need amount").fill("250.00")
                decision_form.get_by_role("checkbox").check()
                decision_form.get_by_role("button", name="Record fictional need decision").click()
                expect(page.locator("#signed-director-decision-amount")).to_have_text("$250.00")
                expect(page.locator("#signed-budget-allocated")).to_have_text("$250.00")
                expect(page.locator("#signed-budget-remaining")).to_have_text("$249,750.00")
                print("PASS: signed director records a nonbinding decision from the current handoff", flush=True)
                response = page.goto(case_url)
                self.assertEqual(response.status, 200)
                evidence = response.json()["financial_evidence"]
                self.assertEqual(evidence["questionnaire_revision"], 1)
                self.assertTrue(evidence["has_active_document_metadata"])
                self.assertTrue(evidence["has_confirmation_at_saved_revision"])
                self.assertEqual(evidence["need"]["status"], "available")
                self.assertEqual(evidence["need"]["unmet_tuition_cents"], 1_395_900)
                self.assertFalse(evidence["need"]["financial_verification_established"])
                self.assertEqual(evidence["combined_recommendation"], "unavailable")
                self.assertFalse(evidence["award_decision_available"])
                self.assertEqual(page.goto(other).status, 403)
                self.assertEqual(page.goto(family_url).status, 403)
                self.assertEqual(_database_readback(lambda: AidApplication.objects.values_list(
                    "status", flat=True,
                ).get(pk=self.draft.pk)), AidApplication.STATUS_DRAFT)
                self.assertEqual(_database_readback(FictionalNeedDecision.objects.count), 1)
                for model in (SyntheticAidOffer, SyntheticAidSubmission):
                    self.assertFalse(_database_readback(model.objects.exists))
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible()
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                expect(page.locator("#family-decision-amount")).to_have_text("$250.00")
                expect(page.get_by_role("heading", name="Fictional school-year aid budget")).to_have_count(0)
                page.get_by_role("link", name="Review fictional application").click()
                expect(page.get_by_text("Additional review completed.", exact=True)).to_be_visible()
                expect(page.get_by_text("Alternate evidence accepted", exact=True)).to_have_count(0)
                self.assertEqual(page.goto(case_page).status, 403)
                with self.settings(JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=True,
                                   JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=True):
                    self._submit_and_read_history(context, page, expect, family_url, case_url, case_page, queue_url)
                    with self.settings(JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE=True):
                        self._correct_and_read_versions(context, page, expect, family_url, case_url, case_page)
                        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=True):
                            self._assess_decide_and_read(context, page, expect, family_url, case_url, case_page, queue_url)
                self.assertFalse(errors, errors)
                print("PASS: authenticated family financial browser, saved PDF and review, signed director case readback", flush=True)
            finally:
                browser.close()

    def _submit_and_read_history(self, context, page, expect, family_url, case_url, case_page, queue_url):
        """Extend the accepted journey through one durable fixture-only submission."""
        def open_intake():
            now = timezone.now()
            SyntheticIntakeWindow.objects.create(academic_year_id=self.year.pk, version=1,
                opens_at=now - timedelta(minutes=1), closes_at=now + timedelta(hours=1))

        _database_readback(open_intake)
        page.goto(family_url)
        page.get_by_role("link", name="Open financial questionnaire").click()
        # The old unpaid attempt was permanently withdrawn. Saving a new
        # revision gives the family a new review; it does not revive that attempt.
        page.get_by_role("button", name="Save fictional answers").click()
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 2")
        page.get_by_role("link", name="Return to annual application").click()
        page.get_by_role("link", name="Review fictional application").click()
        _prepare_unpaid_submission(page, expect)

        def settle_fixture():
            attempt = SyntheticPendingPayment.objects.get(application_id=self.draft.pk, invalidated_at__isnull=True)
            record_fictional_payment_event(attempt_id=attempt.pk, event_key=uuid4(), kind="SETTLED",
                                           amount_cents=5500, currency="USD")

        # Trusted test setup is independent of HTTP. There is no browser writer
        # for settlement and no provider transaction in this acceptance profile.
        _database_readback(settle_fixture)
        page.reload()
        expect(page.locator("#submission-readiness-status")).to_have_text("Fictional submission ready")
        page.get_by_role("checkbox", name="Submit this reviewed fictional application and preserve its saved information.").check()
        page.get_by_role("button", name="Submit fictional application").click()
        expect(page.get_by_role("heading", name="Fictional submission receipt")).to_be_visible()
        receipt = page.locator("#submitted-receipt-id").inner_text()
        page.reload()
        expect(page.locator("#submitted-receipt-id")).to_have_text(receipt)
        expect(page.get_by_role("button", name="Confirm fictional review")).to_have_count(0)
        for width in (320, 768, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        page.goto(family_url)
        expect(page.locator("#draft-state")).to_have_text("SUBMITTED — read-only")
        expect(page.get_by_role("button", name="Remove Elementary", exact=True)).to_have_count(0)
        page.get_by_role("link", name="Read supporting documents").click()
        with page.expect_download() as document:
            page.get_by_role("link", name="Download saved PDF").click()
        self.assertEqual(document.value.path().read_bytes(), _ALLOWED_FIXTURES[0])
        expect(page.get_by_role("button", name="Save fictional document")).to_have_count(0)
        page.goto(fixtures.ORIGIN + "/customer/")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
        self._director_login(context, page, expect, case_url)
        self.assertEqual(page.goto(queue_url).status, 200)
        expect(page.locator("#draft-total")).to_have_text("0")
        self.assertEqual(page.goto(case_page).status, 200)
        expect(page.locator("#director-prepayment-handoff")).to_have_text("Historical submitted evidence")
        expect(page.locator("#case-child-count")).to_have_text("2")
        expect(page.locator("#submitted-receipt-id")).to_have_text(receipt)
        expect(page.get_by_role("button", name="Record fictional need decision")).to_have_count(0)
        self.assertEqual(page.goto(family_url).status, 403)
        self.assertEqual(_database_readback(SyntheticFinalSubmission.objects.count), 1)
        self.assertEqual(_database_readback(SyntheticFinalSubmissionAudit.objects.count), 1)
        self.assertEqual(_database_readback(FictionalNeedDecision.objects.count), 1)
        page.goto(fixtures.ORIGIN + "/customer/")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
        self._family_login(page, expect)
        self.assertEqual(page.goto(family_url).status, 200)
        expect(page.locator("#draft-state")).to_have_text("SUBMITTED — read-only")
        print("PASS: server-settled fictional submission, encrypted receipt reload, frozen family and director reads", flush=True)

    def _correct_and_read_versions(self, context, page, expect, family_url, case_url, case_page):
        """Review a new financial version without rewriting its original receipt."""
        def authorize_reviewer():
            self.actor.user_permissions.add(Permission.objects.get(
                content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
                codename="review_synthetic_submission_amendment",
            ))

        _database_readback(authorize_reviewer)
        page.get_by_role("link", name="Correction and withdrawal history", exact=True).click()
        page.get_by_role("checkbox", name="Affirm this collection clause for new fictional correction answers.").check()
        page.get_by_role("button", name="Affirm collection for corrections").click()
        page.locator('[data-questionnaire-go="income"]').click()
        page.locator("#id_income-0-value").fill("39000.00")
        page.get_by_role("button", name="Save correction proposal").click()
        expect(page.get_by_role("heading", name="Review saved correction proposal")).to_be_visible()
        page.get_by_label("Reason for this correction request (fictional only)").fill(
            "Correct the fictional annual employment amount after reviewing the saved evidence.")
        page.get_by_role("checkbox", name="I reviewed this exact saved correction proposal.").check()
        page.get_by_role("checkbox", name="Reaffirm the use clause for this correction request.").check()
        page.get_by_role("checkbox", name="Attest to the accuracy of this saved correction proposal.").check()
        page.get_by_role("button", name="Send correction request").click()
        expect(page.get_by_role("heading", name="Effective submitted version 1", exact=True)).to_be_visible()
        page.goto(fixtures.ORIGIN + "/customer/")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
        self._director_login(context, page, expect, case_url)
        self.assertEqual(page.goto(case_page).status, 200)
        page.get_by_role("link", name="Review submitted application requests").click()
        page.get_by_role("link", name="Correction request for version 1", exact=True).click()
        expect(page.get_by_role("heading", name="Review correction request", exact=True)).to_be_visible()
        page.get_by_label("Outcome:", exact=True).select_option("APPROVED")
        page.get_by_label("Reason for this review decision (fictional only)").fill(
            "Approved the exact fictional correction and retained its original evidence.")
        page.get_by_role("checkbox", name="I reviewed the exact request and confirm this decision.").check()
        page.get_by_role("button", name="Record amendment review").click()
        expect(page.get_by_text("Applied version 2", exact=True)).to_be_visible()
        page.reload()
        expect(page.get_by_text("Applied version 2", exact=True)).to_be_visible()
        page.goto(fixtures.ORIGIN + "/customer/")
        page.get_by_role("button", name="Sign out").click()
        expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
        self._family_login(page, expect)
        self.assertEqual(page.goto(family_url).status, 200)
        expect(page.get_by_role("heading", name="Effective submitted version 2", exact=True)).to_be_visible()
        page.get_by_role("link", name="Read current effective version", exact=True).click()
        expect(page.get_by_text("$39,000.00", exact=False)).to_be_visible()
        page.get_by_role("link", name="Read original version 1", exact=True).click()
        expect(page.get_by_role("heading", name="Original submitted version 1", exact=True)).to_be_visible()
        expect(page.get_by_text("$40,000.00", exact=False)).to_be_visible()
        for width in (320, 768, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        for model in (SyntheticFinalSubmission, SyntheticFinalSubmissionAudit, SyntheticPaymentEvent,
                      SyntheticAmendmentDecision, FictionalNeedDecision):
            self.assertEqual(_database_readback(model.objects.count), 1)
        print("PASS: separately authorized correction, approved effective version reload, preserved original and payment history", flush=True)


    def _prepare_submitted_aid_fixture(self):
        """Trusted fixture setup for the same approved v2; no browser financial inputs."""
        for codename, model in (
            ("configure_synthetic_aid_policy", "syntheticaidpolicyrevision"),
            ("assess_synthetic_submitted_aid", "syntheticsubmittedassessment"),
            ("decide_synthetic_student_aid", "syntheticstudentaiddecision"),
        ):
            self.actor.user_permissions.add(Permission.objects.get(
                content_type__app_label="financial_aid", content_type__model=model, codename=codename))
        source = read_effective_director_submission(user=self.actor, school_id=self.school.pk,
            academic_year_id=self.year.pk, application_id=self.draft.pk)
        self.assertEqual(source["version"], 2)
        self.assertFalse(source["withdrawn"])
        original, plan = source["original_submission"], source["plan"]
        configured = settings.JIREH_SAVED_NEED_FIXTURE
        self.assertEqual((configured.school_id, configured.household_id, configured.academic_year_id), self.scope)
        grades = dict(configured.grades)
        self.assertEqual(set(grades), {UUID(child["student_id"]) for child in source["children"]})
        self.assertEqual(set(grades.values()), {"elementary", "middle"})
        questionnaire_policy, _ = fictional_questionnaire_policy(original.application)
        planning = fictional_planning_context()
        calculated = calculate_saved_fictional_need(user=self.actor,
            catalog=json.loads((Path(__file__).resolve().parents[3] / "docs/questionnaire_v1_field_catalog.json").read_text()),
            key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY, fixture_scope=self.scope,
            context=SavedFictionalNeedContext(school_id=self.school.pk, academic_year_id=self.year.pk,
                application_id=self.draft.pk, questionnaire_revision=original.questionnaire_revision,
                plan_revision=plan.revision, grade_assignments=configured.grades,
                questionnaire_policy=questionnaire_policy, balance_date=date(2026, 6, 30),
                scenario_committed_aid_cents=0, scenario_proposed_aid_cents=0, **planning))
        # Concrete fixture allocations for this accepted $39,000 v2 scenario.
        # They are checked against calculated need/cost; no general split rule is introduced.
        allocations = {"elementary": (117500, 1057500), "middle": (0, 388400)}
        self.assertEqual(sum(row[0] for row in allocations.values()), calculated.cost.discount_cents)
        self.assertEqual(sum(row[1] for row in allocations.values()), calculated.regional_need.unmet_tuition_cents)
        rates = {band.code: band.tuition_cents for band in plan.as_plan().grade_bands}
        for grade, (discount, need) in allocations.items():
            self.assertLessEqual(need, rates[grade] - discount)
        # The explicit arithmetic/caps/nonneed amounts mirror SubmittedAidFixtureMixin.
        # All values are disposable test declarations, never default school policy.
        payload = {
            "schema": "synthetic-submitted-aid-policy-v1", "currency": "USD",
            "calculation_version": "synthetic-arithmetic-v1",
            "financial": {"reporting_year": 2026, "balance_date": "2026-06-30", "min_cents": 0,
                "max_cents": 100000000, "categories": {"income": ["EMPLOYMENT"], "assets": ["CASH"],
                    "liabilities": ["MORTGAGE"], "expenses": ["HOUSING"]}},
            "need": asdict(planning["regional_policy"]) | {"crosswalk_sha256": planning["crosswalk_sha256"]},
            "bucket_rules": {bucket.value: {"criterion_version": f"browser-{bucket.value}-v1",
                "basis_source": "DERIVED_REGIONAL_NEED_ALLOCATION" if bucket == AidBucket.NEED else "VERIFIED_FIXTURE_AMOUNT",
                "numerator": 1, "denominator": 1, "rounding": "HALF_UP", "maximum_basis_cents": 2000000,
                "maximum_recommendation_cents": 100000, "maximum_award_cents": 100000,
                "maximum_evidence_age_seconds": 3600} for bucket in AidBucket},
            "limits": {"student_review_ceiling_cents": 500000, "household_review_ceiling_cents": 500000,
                "student_award_cap_cents": 1000000, "household_award_cap_cents": 1000000},
            "stacking": {"cost_basis": "NET_TUITION", "mode": "SUM_WITHIN_COST", "allow_above_recommendation": True},
            "unresolved_evidence": "WITHHOLD_ALL", "budget_source": "PINNED_PLAN_ANNUAL_AID_BUDGET",
            "context_max_age_seconds": 3600, "assessment_max_age_seconds": 1800,
            "adjustments": {"allow_zero_release_from_historical_assessment": True},
            "permissions": {"configure": "configure_synthetic_aid_policy", "assess": "assess_synthetic_submitted_aid",
                "decide": "decide_synthetic_student_aid"},
        }
        policy = record_synthetic_aid_policy(user=self.actor, school_id=self.school.pk, academic_year_id=self.year.pk,
            plan_id=plan.pk, action_id=uuid4(), expected_revision=0, version="browser-submitted-aid-v1", policy_payload=payload)
        now = timezone.now() - timedelta(seconds=1)
        bases = {"need": None, "mission": 10000, "marketing": 0, "merit": 15000, "hardship": 20000}
        students = []
        selected = None
        for child in source["children"]:
            grade = grades[UUID(child["student_id"])]
            selection_id = UUID(child["selection_id"])
            discount, need = allocations[grade]
            buckets = tuple(SubmittedAidBucketEvidence(bucket=bucket.value,
                criterion_version=f"browser-{bucket.value}-v1", state="ready", source_id=uuid4(), source_revision=1,
                source_sha256=sha256(f"browser:{selection_id}:{bucket.value}:v2".encode()).hexdigest(),
                bound_submission_version=2, observed_at=now, verified_at=now, verified_by_user_id=self.actor.pk,
                document_ids=(), basis_cents=bases[bucket.value]) for bucket in AidBucket)
            students.append(SubmittedAidStudent(selection_id, grade, discount, need, buckets))
            if grade == "elementary":
                selected = selection_id
        fixture = SubmittedAidFixture(fixture_id=uuid4(), fixture_revision=1, school_id=self.school.pk,
            academic_year_id=self.year.pk, household_id=self.household.pk, application_id=self.draft.pk,
            submission_id=original.pk, source_version=2, policy_id=policy.pk, plan_id=plan.pk,
            context_source_id=uuid4(), context_source_revision=1, context_observed_at=now, context_verified_at=now,
            context_verified_by_user_id=self.actor.pk, authorized_member_ids=questionnaire_policy.member_ids,
            adults=planning["adults"], children=planning["children"], geography=planning["geography"],
            crosswalk=planning["crosswalk"], allowance_table=planning["allowance_table"], students=tuple(students))
        fingerprint = (str(original.pk), original.questionnaire_revision, str(plan.pk),
            sha256(bytes(original.questionnaire_ciphertext)).hexdigest(),
            sha256(json.dumps(source["answers"], sort_keys=True).encode()).hexdigest())
        return fixture, selected, fingerprint

    def _assess_decide_and_read(self, context, page, expect, family_url, case_url, case_page, queue_url):
        """Extend the same submitted correction journey with a separate recorded decision."""
        fixture, selection_id, fingerprint = _database_readback(self._prepare_submitted_aid_fixture)
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={fixture.fixture_id: fixture}):
            page.goto(fixtures.ORIGIN + "/customer/")
            page.get_by_role("button", name="Sign out").click()
            expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
            self._director_login(context, page, expect, case_url)
            self.assertEqual(page.goto(case_page).status, 200)
            panel = page.get_by_role("region", name="Submitted aid assessment and school decisions")
            panel.get_by_label("Saved school policy:", exact=True).select_option(str(fixture.policy_id))
            fixture_choice = f"{fixture.fixture_id}:{fixture.fixture_revision}:{sha256(canonical(fixture_json(fixture))).hexdigest()}"
            panel.get_by_label("Registered fictional evidence:", exact=True).select_option(fixture_choice)
            panel.get_by_role("checkbox", name="Record an assessment using this saved policy and registered evidence.", exact=True).check()
            panel.get_by_role("button", name="Record submitted assessment", exact=True).click()
            expect(page.get_by_role("heading", name="Saved submitted aid assessment", exact=True)).to_be_visible()
            zero = page.locator("table").first.locator("tbody tr").filter(has_text="Marketing/enrollment")
            expect(zero.get_by_role("cell", name="$0.00", exact=True)).to_be_visible()
            page.get_by_role("link", name="Return to application case", exact=True).click()
            need = page.locator(f'table[data-aid-student="{selection_id}"] tr[data-aid-bucket="need"]')
            need.get_by_role("link", name="Record decision", exact=True).click()
            page.get_by_label("Fictional school decision amount (USD):", exact=True).fill("100.00")
            page.get_by_label("Reason for this decision or adjustment (fictional only):", exact=True).fill(
                "FICTIONAL browser decision against the explicitly reviewed submitted v2 assessment.")
            page.get_by_role("checkbox", name="I reviewed this assessment and explicitly authorize the amount entered.", exact=True).check()
            page.get_by_role("button", name="Record fictional school decision", exact=True).click()
            expect(page.locator("#submitted-aid-approved-total")).to_have_text("$100.00")
            page.reload()
            expect(page.locator("#submitted-aid-approved-total")).to_have_text("$100.00")
            response = page.goto(case_url)
            self.assertEqual(response.status, 200)
            aid = response.json()["financial_evidence"]["submitted_aid"]
            self.assertEqual((aid["source_version"], aid["assessment"]["source_version"]), (2, 2))
            self.assertEqual(aid["approved_total_cents"], 10000)
            self.assertEqual(aid["recommended_total_cents"], 290000)
            self.assertEqual(page.goto(queue_url).status, 200)
            expect(page.locator("#submitted-aid-school-total")).to_have_text("$100.00")
            page.goto(fixtures.ORIGIN + "/customer/")
            page.get_by_role("button", name="Sign out").click()
            expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
            self._family_login(page, expect)
            self.assertEqual(page.goto(family_url).status, 200)
            expect(page.locator("#submitted-aid-approved-total")).to_have_text("$100.00")
            page.get_by_role("link", name="Read current effective version", exact=True).click()
            expect(page.get_by_role("heading", name="Effective submitted version 2", exact=True)).to_be_visible()
            expect(page.get_by_text("$39,000.00", exact=False)).to_be_visible()
            page.get_by_role("link", name="Read original version 1", exact=True).click()
            expect(page.get_by_role("heading", name="Original submitted version 1", exact=True)).to_be_visible()
            expect(page.get_by_text("$40,000.00", exact=False)).to_be_visible()

            def retained_source():
                source = read_effective_director_submission(user=self.actor, school_id=self.school.pk,
                    academic_year_id=self.year.pk, application_id=self.draft.pk)
                original = source["original_submission"]
                self.assertEqual(source["version"], 2)
                return (str(original.pk), original.questionnaire_revision, str(source["plan"].pk),
                    sha256(bytes(original.questionnaire_ciphertext)).hexdigest(),
                    sha256(json.dumps(source["answers"], sort_keys=True).encode()).hexdigest())

            self.assertEqual(_database_readback(retained_source), fingerprint)
            for model in (SyntheticFinalSubmission, SyntheticFinalSubmissionAudit, SyntheticPaymentEvent,
                          SyntheticAmendmentDecision, FictionalNeedDecision, SyntheticSubmittedAssessment,
                          SyntheticStudentAidDecision, SyntheticStudentAidDecisionAudit):
                self.assertEqual(_database_readback(model.objects.count), 1)
        print("PASS: explicit submitted-v2 assessment, independent student/bucket decision, matching family/case/school totals", flush=True)


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | submitted_fixtures._SETTINGS))
class ThreeStudentSubmittedAidBrowserAcceptance(
        submitted_fixtures.ThreeStudentFixtureMixin, SubmittedAidReaderFixture, TransactionTestCase):
    """Exercise the changed three-child workflow using the existing HTTPS harness."""

    _family_login = AuthenticatedFinancialBrowserAcceptance._family_login
    _director_login = AuthenticatedFinancialBrowserAcceptance._director_login

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.credential = DirectorWebAuthnCredential.objects.get(grant=self.grant, credential_id_digest=self.digest)

    def test_signed_first_policy_publication(self):
        from playwright.sync_api import expect, sync_playwright
        from .submitted_aid import publish_school_plan
        from .submitted_aid_policy import policy_digest

        year = AcademicYear.objects.create(school=self.school, name="Next fictional policy year",
            start_date=self.year.start_date + timedelta(days=366), end_date=self.year.end_date + timedelta(days=366))
        scope = dict(user=self.actor, school_id=self.school.pk, academic_year_id=year.pk)
        scopes = (*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, (self.school.pk, self.household.pk, year.pk))
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=scopes):
            plan = publish_school_plan(**scope, action_id=uuid4(), expected_revision=0, plan=self.plan.as_plan())
            url = fixtures.ORIGIN + reverse("jireh_workspace_school_policy", args=(self.school.pk, year.pk))
            history = fixtures.ORIGIN + reverse("jireh_workspace_school_policy_history", args=(self.school.pk, year.pk, 1))
            case = fixtures.ORIGIN + self.case_url()
            with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
                browser, context, page, errors = _financial_browser(playwright, port, pin)
                try:
                    self._director_login(context, page, expect, case)
                    self.assertEqual(page.goto(url).status, 200)
                    expect(page.get_by_role("heading", name="Publish the first policy")).to_be_visible()
                    expect(page.get_by_text("No policy has been published for this school year.")).to_be_visible()
                    for width in (320, 390, 768, 1280, 1920):
                        page.set_viewport_size({"width": width, "height": 900})
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                    page.get_by_label("Policy version:", exact=True).fill("browser-first-fictional-policy")
                    page.get_by_label("Reviewed policy JSON:", exact=True).fill(json.dumps(self.payload))
                    page.get_by_role("checkbox", name="Publish this reviewed fictional policy", exact=False).check()
                    page.get_by_role("button", name="Publish first policy", exact=True).press("Enter")
                    expect(page.locator("#school-policy-revision")).to_have_text("Revision 1 · browser-first-fictional-policy")
                    expect(page.get_by_role("heading", name="Pinned annual school plan")).to_be_visible()
                    expect(page.get_by_role("button", name="Publish first policy", exact=True)).to_have_count(0)
                    self.assertEqual(page.goto(history).status, 200)
                    expect(page.get_by_text("Historical policy — read-only.", exact=False)).to_be_visible()
                    expect(page.get_by_role("button", name="Publish policy revision", exact=True)).to_have_count(0)
                    row = _database_readback(lambda: SyntheticAidPolicyRevision.objects.get(academic_year=year))
                    self.assertEqual((row.revision, row.plan_id, row.created_by_id, row.policy_payload, row.policy_sha256),
                                     (1, plan.pk, self.actor.pk, self.payload, policy_digest(self.payload)))
                    question_url = fixtures.ORIGIN + reverse("jireh_workspace_school_questions",
                        args=(self.school.pk, year.pk))
                    self.assertEqual(page.goto(question_url).status, 200)
                    payload = {"questions": [{"question_key": "fictional-checklist",
                        "label": "Include fictional checklist?", "answer_type": "boolean", "enum_options": None},
                        {"question_key": "fictional-worksheet", "label": "Choose a fictional worksheet",
                         "answer_type": "enum", "enum_options": ["A", "B"],
                         "required_when": {"question_key": "fictional-checklist", "equals": False}}]}
                    page.get_by_label("Reviewed school question catalog JSON").fill(json.dumps(payload))
                    page.get_by_role("checkbox", name="Publish these reviewed synthetic questions", exact=False).check()
                    page.get_by_role("button", name="Publish question catalog", exact=True).press("Enter")
                    expect(page.get_by_role("heading", name="Historical question catalog")).to_be_visible()
                    expect(page.get_by_text("Include fictional checklist?", exact=True)).to_be_visible()
                    expect(page.get_by_text("Required when fictional-checklist equals False.", exact=True)).to_be_visible()
                    expect(page.get_by_text("Choose a fictional worksheet", exact=True)).to_be_visible()
                    expect(page.get_by_role("button", name="Publish question catalog", exact=True)).to_have_count(0)
                    self.assertEqual(errors, [])
                finally:
                    browser.close()

    def test_signed_director_award_cycles(self):
        from playwright.sync_api import expect, sync_playwright
        from .models import SyntheticDirectorAwardSessionEvent as Event

        args = (self.school.pk, self.year.pk)
        cycles_url = fixtures.ORIGIN + reverse("jireh_workspace_award_cycles", args=args)
        queue_url = fixtures.ORIGIN + reverse("jireh_workspace_director", args=args)
        case_url = fixtures.ORIGIN + self.case_url()
        assessment = self.assess()

        def start_cycle(page):
            page.get_by_role("button", name="Configure new cycle").click()
            expect(page.locator("#award-cycle-stage")).to_have_text("Configured")
            page.get_by_role("checkbox", name="Need", exact=True).check()
            page.get_by_role("button", name="Save categories").click()
            expect(page.locator("#award-cycle-stage")).to_have_text("Categories saved")
            return page.url

        def advance(page):
            page.get_by_role("checkbox", name="Confirm this exact fictional preview").check()
            page.get_by_role("button", name="Commit cycle", exact=True).click()
            expect(page.locator("#award-cycle-stage")).to_have_text("Committed")
            page.reload()
            expect(page.locator("#award-cycle-stage")).to_have_text("Committed")
            page.get_by_role("button", name="Verify recorded decisions").click()
            expect(page.locator("#award-cycle-stage")).to_have_text("Verified")
            page.reload()
            expect(page.locator("#award-cycle-stage")).to_have_text("Verified")

        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self.assertEqual(page.goto(cycles_url).status, 403)
                self._director_login(context, page, expect, case_url)
                page.goto(queue_url)
                page.get_by_role("link", name="Fictional award cycles").click()
                empty = start_cycle(page)
                page.get_by_role("button", name="Stage an empty cycle").click()
                page.get_by_role("button", name="Preview cycle", exact=True).click()
                expect(page.get_by_text("This is an empty cycle with zero decisions.")).to_be_visible()
                expect(page.locator("#award-cycle-stage")).to_have_text("Preview saved")

                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self.assertEqual(page.goto(empty).status, 403)
                self._director_login(context, page, expect, case_url)
                page.goto(cycles_url)
                page.get_by_role("link", name="Open cycle " + empty.rstrip("/").split("/")[-1]).click()
                expect(page.locator("#award-cycle-stage")).to_have_text("Preview saved")

                page.goto(cycles_url)
                positive = start_cycle(page)
                cycle_id = positive.rstrip("/").split("/")[-1]
                for selection, amount in zip(self.selections[:2], ("100.00", "0.00"), strict=True):
                    decision_url = fixtures.ORIGIN + self.decision_url(assessment, selection=selection.pk)
                    self.assertEqual(page.goto(decision_url).status, 200)
                    page.get_by_role("link", name="Stage this decision in an award cycle").click()
                    page.get_by_label("Award cycle").select_option(label="Award cycle " + cycle_id)
                    page.get_by_label("Decision amount (USD)").fill(amount)
                    page.get_by_label("Decision reason").fill("Fictional confidential cycle reason.")
                    page.get_by_role("button", name="Stage decision", exact=True).click()
                    expect(page.locator("#award-cycle-stage")).to_have_text("Decisions staged")

                page.get_by_role("button", name="Preview cycle", exact=True).click()
                expect(page.get_by_text("Projected recorded school total")).to_contain_text("$100.00")
                expect(page.get_by_text("Fictional confidential cycle reason.")).to_have_count(0)
                for width in (320, 768, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                advance(page)
                expect(page.get_by_text("Recorded decisions 2")).to_be_visible()

                self.assertEqual(page.goto(empty).status, 200)
                page.get_by_role("checkbox", name="Confirm this exact fictional preview").check()
                with page.expect_response(lambda response: response.url == empty
                                          and response.request.method == "POST") as stale:
                    page.get_by_role("button", name="Commit cycle", exact=True).click()
                self.assertEqual(stale.value.status, 409)
                self.assertEqual(page.goto(empty).status, 200)
                expect(page.locator("#award-cycle-stage")).to_have_text("Preview saved")
                page.get_by_role("button", name="Refresh preview").click()
                expect(page.get_by_text("Projected recorded school total")).to_contain_text("$100.00")
                advance(page)
                expect(page.get_by_text("Recorded decisions 0")).to_be_visible()
                self.assertEqual(errors, [])
            finally:
                browser.close()
        self.assertEqual(Event.objects.filter(stage=Event.COMMITTED).count(), 2)
        self.assertEqual(Event.objects.filter(stage=Event.VERIFIED).count(), 2)
        self.assertEqual(list(SyntheticStudentAidDecision.objects.order_by("amount_cents")
                              .values_list("amount_cents", flat=True)), [0, 10000])
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 2)

    @override_settings(JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE=True)
    def test_signed_information_request_text_exchange(self):
        from playwright.sync_api import expect, sync_playwright
        from .models import SyntheticInformationRequestEvent

        director_args = (self.school.pk, self.year.pk, self.draft.pk)
        family_args = (self.school.pk, self.household.pk, self.year.pk, self.draft.pk)
        director_index = fixtures.ORIGIN + reverse("jireh_director_information_requests", args=director_args)
        family_index = fixtures.ORIGIN + reverse("jireh_family_information_requests", args=family_args)
        case = fixtures.ORIGIN + self.case_url(page=True)
        family = fixtures.ORIGIN + self.family()
        self.actor.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            content_type__model="syntheticamendmentdecision", codename="review_synthetic_submission_amendment"))

        def logout(page):
            page.goto(fixtures.ORIGIN + "/customer/")
            page.get_by_role("button", name="Sign out").click()
            expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)

        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self.assertEqual(page.goto(director_index).status, 403)
                self._director_login(context, page, expect, case)
                self.assertEqual(page.goto(case).status, 200)
                page.get_by_role("link", name="Information requests", exact=True).click()
                page.get_by_label("Request for the family").fill("Synthetic request for more context.")
                page.get_by_role("button", name="Save draft request").click()
                expect(page.get_by_role("status")).to_have_text("Draft")
                director_detail = page.url
                logout(page)
                self._family_login(page, expect)
                self.assertEqual(page.goto(family).status, 200)
                page.get_by_role("link", name="Information requests", exact=True).click()
                expect(page.get_by_text("No requests are available.")).to_be_visible()
                self.assertEqual(page.goto(director_detail).status, 403)
                logout(page)
                self._director_login(context, page, expect, case)
                page.goto(director_detail)
                page.get_by_role("button", name="Publish to family portal").click()
                expect(page.get_by_role("status")).to_have_text("Published")
                logout(page)
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_index).status, 200)
                page.get_by_role("link", name="Open request", exact=False).click()
                expect(page.get_by_text("Synthetic request for more context.")).to_be_visible()
                page.get_by_label("Your response").fill("Synthetic family response.")
                page.get_by_role("button", name="Submit response").click()
                expect(page.get_by_role("status")).to_have_text("Response received")
                logout(page)
                self._director_login(context, page, expect, case)
                page.goto(director_detail)
                expect(page.get_by_text("Synthetic family response.")).to_be_visible()
                page.get_by_role("checkbox", name="I reviewed the exact response").check()
                page.get_by_role("button", name="Resume assessment review").click()
                page.reload()
                expect(page.get_by_role("status")).to_have_text("Response reviewed")
                self.assertEqual(errors, [])
            finally:
                browser.close()
        self.assertEqual(list(SyntheticInformationRequestEvent.objects.order_by("revision")
                              .values_list("stage", flat=True)), ["DRAFT", "PUBLISH", "RESPOND", "RESUME"])

    def test_three_student_assessment_and_decisions(self):
        from playwright.sync_api import expect, sync_playwright

        legacy = deepcopy(self.payload)
        legacy.update(schema="synthetic-submitted-aid-policy-v1", calculation_version="synthetic-arithmetic-v1")
        legacy.pop("household_costs")
        self.next_policy(legacy)
        family_url = fixtures.ORIGIN + self.family()
        case_url = fixtures.ORIGIN + self.case_url()
        case_page = fixtures.ORIGIN + self.case_url(page=True)
        queue_url = fixtures.ORIGIN + reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk))
        original_fingerprint = (tuple(self.original.selection_ids), sha256(bytes(self.original.questionnaire_ciphertext)).hexdigest())
        message = "Assessment is unavailable until the school records a cost policy covering every selected child."
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                expect(page.locator("#submitted-aid-policy-unavailable")).to_have_text(message)
                expect(page.locator("table[data-aid-student]")).to_have_count(3)
                self.assertEqual(page.goto(case_url).status, 403)
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._director_login(context, page, expect, case_url)
                self.assertEqual(page.goto(case_page).status, 200)
                expect(page.locator("#submitted-aid-policy-unavailable")).to_have_text(message)
                expect(page.get_by_role("button", name="Record submitted assessment", exact=True)).to_have_count(0)

                # Only trusted server-side test setup publishes the explicit school policy.
                _database_readback(lambda: self.next_policy(self.payload))
                page.reload()
                expect(page.locator("#submitted-aid-policy-unavailable")).to_have_count(0)
                panel = page.get_by_role("region", name="Submitted aid assessment and school decisions")
                panel.get_by_label("Saved school policy:", exact=True).select_option(str(self.policy_record.pk))
                fixture = self.aid_fixture
                choice = f"{fixture.fixture_id}:{fixture.fixture_revision}:{sha256(canonical(fixture_json(fixture))).hexdigest()}"
                panel.get_by_label("Registered fictional evidence:", exact=True).select_option(choice)
                panel.get_by_role("checkbox", name="Record an assessment using this saved policy and registered evidence.", exact=True).check()
                panel.get_by_role("button", name="Record submitted assessment", exact=True).click()
                expect(page.get_by_role("heading", name="Saved submitted aid assessment", exact=True)).to_be_visible()
                page.get_by_role("link", name="Return to application case", exact=True).click()
                expect(page.locator("table[data-aid-student]")).to_have_count(3)
                for selection in self.selections:
                    need = page.locator(f'table[data-aid-student="{selection.pk}"] tr[data-aid-bucket="need"]')
                    need.get_by_role("link", name="Record decision", exact=True).click()
                    page.get_by_label("Fictional school decision amount (USD):", exact=True).fill("100.00")
                    page.get_by_label("Reason for this decision or adjustment (fictional only):", exact=True).fill(
                        "FICTIONAL decision against the reviewed three-child assessment.")
                    page.get_by_role("checkbox", name="I reviewed this assessment and explicitly authorize the amount entered.", exact=True).check()
                    page.get_by_role("button", name="Record fictional school decision", exact=True).click()
                    expect(page.get_by_role("heading", name="Submitted aid assessment and school decisions")).to_be_visible()
                page.reload()
                expect(page.locator("#submitted-aid-approved-total")).to_have_text("$300.00")
                response = page.goto(case_url)
                self.assertEqual(response.status, 200)
                aid = response.json()["financial_evidence"]["submitted_aid"]
                self.assertEqual(len(aid["students"]), 3)
                self.assertEqual(aid["approved_total_cents"], 30000)
                self.assertEqual(aid["recommended_total_cents"], 435000)
                self.assertEqual(len(aid["history"]), 3)
                self.assertEqual(page.goto(queue_url).status, 200)
                expect(page.locator("#submitted-aid-school-total")).to_have_text("$300.00")
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                page.reload()
                expect(page.locator("#submitted-aid-approved-total")).to_have_text("$300.00")
                expect(page.locator("table[data-aid-student]")).to_have_count(3)
                self.assertEqual(errors, [])
            finally:
                browser.close()

        self.original.refresh_from_db()
        self.assertEqual((tuple(self.original.selection_ids), sha256(bytes(self.original.questionnaire_ciphertext)).hexdigest()),
                         original_fingerprint)
        self.assertEqual(list(SyntheticPaymentEvent.objects.values_list("amount_cents", flat=True)), [5500])
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticSubmittedAssessment.objects.get().result_payload["schema"], "synthetic-submitted-assessment-v2")
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 3)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 3)
        print("PASS: three-child policy admission, explicit assessment, one annual fee, and matching reloaded decisions", flush=True)

@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | submitted_fixtures._SETTINGS | {
    "JIREH_SYNTHETIC_DETAILED_POLICY_ACCEPTANCE": True,
    "JIREH_SYNTHETIC_DETAILED_SUBMISSION_ACCEPTANCE": True,
    "JIREH_SYNTHETIC_DETAILED_AWARD_ACCEPTANCE": True,
}))
class DetailedFinancialBrowserAcceptance(
        submitted_fixtures.ThreeStudentFixtureMixin, SubmittedAidReaderFixture, TransactionTestCase):
    """Exercise a new detailed household, not a converted or prefilled legacy questionnaire."""

    _family_login = AuthenticatedFinancialBrowserAcceptance._family_login
    _director_login = AuthenticatedFinancialBrowserAcceptance._director_login
    staged_detailed_payload = submitted_fixtures.SubmittedAidTests.staged_detailed_payload

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.credential = DirectorWebAuthnCredential.objects.get(grant=self.grant, credential_id_digest=self.digest)
        self.next_policy(self.staged_detailed_payload())
        self.household = Household.objects.create(school=self.school, name="Detailed browser fictional household")
        HouseholdAccess.objects.create(household=self.household, user=self.parent)
        self.scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                          academic_year_id=self.year.pk)
        self.ids = (self.school.pk, self.household.pk, self.year.pk)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(
            *settings.JIREH_FINANCIAL_FIXTURE_SCOPES, self.ids,
        )))
        from .services import get_or_create_annual_draft

        self.draft = get_or_create_annual_draft(**self.scope)
        self.student_links = []
        for grade in ("Elementary", "Middle", "High"):
            student = Student.objects.create(school=self.school, first_name=grade, last_name="Detailed")
            link = link_student_to_household(school_id=self.school.pk, household_id=self.household.pk,
                                            student_id=student.pk)
            self.student_links.append(str(link.pk))
        self.actor.user_permissions.add(Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
            codename="review_synthetic_submission_amendment",
        ))

    def _enter_detailed_answers(self, page, expect):
        expect(page.locator("#questionnaire-form")).to_have_attribute("data-detailed-only", "yes")
        expect(page.locator("#questionnaire-legacy-mode")).to_have_count(0)
        expect(page.locator("#id_income-TOTAL_FORMS")).to_have_count(0)
        for _ in range(4):
            page.get_by_role("button", name="Add household member", exact=True).click()
        for index in range(5):
            adult = index < 2
            page.locator(f"#id_household-{index}-role").select_option("ADULT" if adult else "STUDENT")
            page.locator(f"#id_household-{index}-relationship").select_option(
                "PARENT_GUARDIAN" if index == 0 else "SPOUSE_PARTNER" if adult else "CHILD_DEPENDENT")
            page.locator(f"#id_household-{index}-resides_in_household").select_option("yes")
            page.locator(f"#id_household-{index}-financial_contributor").select_option("yes" if adult else "no")
            if not adult:
                page.locator(f"#id_household-{index}-student_link_id").select_option(self.student_links[index - 2])
        page.locator("#id_household-5-DELETE").check()
        page.get_by_role("button", name="Save and continue", exact=True).click()
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 1")
        expect(page.locator("#questionnaire-progress")).to_contain_text("Household circumstances")
        for flag in ("has_businesses", "has_properties", "has_vehicles", "has_education_costs", "income_changed"):
            page.locator(f"#id_profile_circumstances-{flag}").select_option("NO")
        page.locator("#id_profile_circumstances-sources_distinct").select_option("YES")
        for step in ("profile_businesses", "profile_properties", "profile_vehicles", "profile_education"):
            expect(page.locator(f'[data-questionnaire-go="{step}"]')).to_have_count(0)
        page.locator('[data-questionnaire-go="profile_housing"]').click()
        page.locator("#id_profile_housing-tenure").select_option("RENT")
        page.locator("#id_profile_housing-rent_monthly").fill("1250.00")
        page.locator('[data-questionnaire-go="profile_income"]').click()
        page.locator("#id_profile_income-wages").fill("40000.00")
        page.locator("#id_profile_income-interest_dividends").fill("0.00")
        page.locator("#id_profile_income-complete").select_option("YES")
        for group in ("assets", "debts", "expenses"):
            page.locator(f'[data-questionnaire-go="profile_{group}"]').click()
            page.locator(f"#id_profile_{group}-complete").select_option("YES")
        expect(page.locator("#questionnaire-save-state")).to_contain_text("Unsaved changes")
        page.get_by_role("button", name="Save fictional answers", exact=True).click()
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 2")
        page.reload()
        expect(page.locator("#id_household-TOTAL_FORMS")).to_have_value("5")
        page.locator('[data-questionnaire-go="profile_income"]').click()
        expect(page.locator("#id_profile_income-wages")).to_have_value("40000.00")
        expect(page.locator("#id_profile_income-interest_dividends")).to_have_value("0.00")
        for width in (320, 390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"),
                            f"Detailed questionnaire overflow at {width}px")
        print("PASS: authenticated five-person detailed roster, explicit removal, guided save and resume", flush=True)

    def _settle_and_register(self):
        from .models import AidApplicationStudent
        from .submitted_aid_policy import published_detailed_source_digest
        from .synthetic_final_submission import snapshot_evidence

        original = SyntheticFinalSubmission.objects.get(application=self.draft)
        evidence = snapshot_evidence(original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        members = evidence["answers"]["household"]["members"]
        self.assertEqual(len(members), 5)
        self.assertEqual(evidence["answers"]["financial_profile"]["income"]["wages"], 4000000)
        self.assertEqual(evidence["answers"]["financial_profile"]["income"]["interest_dividends"], 0)
        self.assertEqual(set(self.student_links), {row["student_link_id"] for row in members if row["role"] == "STUDENT"})
        selections = list(AidApplicationStudent.objects.active().filter(application=self.draft).order_by("pk"))
        fixture = replace(self.aid_fixture, fixture_id=uuid4(), household_id=self.household.pk,
            application_id=self.draft.pk, submission_id=original.pk, policy_id=self.policy_record.pk,
            authorized_member_ids=tuple(row["member_id"] for row in members),
            students=tuple(replace(student, selection_id=selection.pk)
                           for student, selection in zip(self.aid_fixture.students, selections, strict=True)))
        source = published_detailed_source_digest(payload=self.policy_record.policy_payload, fixture=fixture, evidence=evidence)
        fixture = replace(fixture, students=tuple(replace(student, buckets=tuple(
            replace(bucket, source_sha256=source, document_ids=tuple(UUID(value) for value in original.document_ids))
            if bucket.bucket == "need" else bucket for bucket in student.buckets)) for student in fixture.students))
        return original, fixture

    def test_detailed_family_to_director_and_correction(self):
        from playwright.sync_api import expect, sync_playwright

        family_url = fixtures.ORIGIN + self.family()
        case_url = fixtures.ORIGIN + self.case_url()
        case_page = fixtures.ORIGIN + self.case_url(page=True)
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                page.locator("#student-select-all").check()
                page.get_by_role("button", name="Save selected students", exact=True).click()
                expect(page.locator("#selected-count")).to_have_text("3 selected")
                page.get_by_role("checkbox", name="Affirm this collection clause for the fictional rehearsal.").check()
                page.get_by_role("button", name="Record fictional collection consent").click()
                page.get_by_role("link", name="Open financial questionnaire").click()
                self._enter_detailed_answers(page, expect)
                page.get_by_role("link", name="Return to annual application").click()
                page.get_by_role("link", name="Manage supporting documents").click()
                with page.expect_download() as sample:
                    page.get_by_role("link", name="Original fictional PDF").click()
                path = sample.value.path()
                self.assertEqual(path.read_bytes(), _ALLOWED_FIXTURES[0])
                page.locator("#document-file").set_input_files(str(path))
                page.get_by_role("button", name="Save fictional document").click()
                expect(page.locator("#document-count")).to_have_text("1 listed")
                with page.expect_download() as residence_sample:
                    page.get_by_role("link", name="Fictional Monroeville residence PDF").click()
                residence_path = residence_sample.value.path()
                self.assertIn(b"ZIP 15146", residence_path.read_bytes())
                page.locator("#document-file").set_input_files(str(residence_path))
                page.get_by_role("button", name="Save fictional document").click()
                expect(page.locator("#document-count")).to_have_text("2 listed")
                page.get_by_role("link", name="Return to annual application").click()
                page.get_by_role("link", name="Review fictional application").click()
                expect(page.locator("#review-status")).to_have_text("Review required")
                expect(page.get_by_text("$40,000.00", exact=True)).to_be_visible()
                _prepare_unpaid_submission(page, expect)

                def settle():
                    attempt = SyntheticPendingPayment.objects.get(application=self.draft, invalidated_at__isnull=True)
                    record_fictional_payment_event(attempt_id=attempt.pk, event_key=uuid4(), kind="SETTLED",
                                                   amount_cents=5500, currency="USD")

                _database_readback(settle)
                page.reload()
                expect(page.locator("#submission-readiness-status")).to_have_text("Fictional submission ready")
                page.get_by_role("checkbox", name="Submit this reviewed fictional application and preserve its saved information.").check()
                page.get_by_role("button", name="Submit fictional application").click()
                expect(page.get_by_role("heading", name="Fictional submission receipt")).to_be_visible()
                receipt = page.locator("#submitted-receipt-id").inner_text()
                page.reload()
                expect(page.locator("#submitted-receipt-id")).to_have_text(receipt)
                original, fixture = _database_readback(self._settle_and_register)
                original_hash = sha256(bytes(original.questionnaire_ciphertext)).hexdigest()
                self.use_fixture(fixture)
                self.assertEqual(page.goto(case_page).status, 403)
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._director_login(context, page, expect, case_url)
                self.assertEqual(page.goto(case_page).status, 200)
                panel = page.get_by_role("region", name="Submitted aid assessment and school decisions")
                panel.get_by_label("Saved school policy:", exact=True).select_option(str(self.policy_record.pk))
                choice = f"{fixture.fixture_id}:{fixture.fixture_revision}:{sha256(canonical(fixture_json(fixture))).hexdigest()}"
                panel.get_by_label("Registered fictional evidence:", exact=True).select_option(choice)
                panel.get_by_role("checkbox", name="Record an assessment using this saved policy and registered evidence.", exact=True).check()
                panel.get_by_role("button", name="Record submitted assessment", exact=True).click()
                expect(page.get_by_role("heading", name="Saved submitted aid assessment", exact=True)).to_be_visible()
                page.get_by_role("link", name="Return to application case", exact=True).click()
                expect(page.locator("table[data-aid-student]")).to_have_count(3)
                need = page.locator(f'table[data-aid-student="{fixture.students[0].selection_id}"] tr[data-aid-bucket="need"]')
                need.get_by_role("link", name="Record decision", exact=True).click()
                page.get_by_label("Fictional school decision amount (USD):", exact=True).fill("100.00")
                page.get_by_label("Reason for this decision or adjustment (fictional only):", exact=True).fill("Fictional detailed award.")
                page.get_by_role("checkbox", name="I reviewed this assessment and explicitly authorize the amount entered.", exact=True).check()
                page.get_by_role("button", name="Record fictional school decision", exact=True).click()
                expect(page.locator("#submitted-aid-approved-total")).to_have_text("$100.00")
                self.assertEqual(page.goto(family_url).status, 403)
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                expect(page.locator("#submitted-aid-approved-total")).to_have_text("$100.00")
                page.get_by_role("link", name="Correction and withdrawal history", exact=True).click()
                page.get_by_role("checkbox", name="Affirm this collection clause for new fictional correction answers.").check()
                page.get_by_role("button", name="Affirm collection for corrections").click()
                page.locator('[data-questionnaire-go="profile_income"]').click()
                page.locator("#id_profile_income-wages").fill("39000.00")
                page.locator('[data-questionnaire-go="profile_housing"]').click()
                page.get_by_label("Residential ZIP code").fill("15146")
                page.get_by_role("button", name="Save correction proposal").click()
                expect(page.get_by_text("$39,000.00", exact=True)).to_be_visible()
                page.get_by_label("Reason for this correction request (fictional only)").fill("Correct the fictional wage amount.")
                for label in ("I reviewed this exact saved correction proposal.",
                              "Reaffirm the use clause for this correction request.",
                              "Attest to the accuracy of this saved correction proposal."):
                    page.get_by_role("checkbox", name=label).check()
                page.get_by_role("button", name="Send correction request").click()
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._director_login(context, page, expect, case_url)
                self.assertEqual(page.goto(case_page).status, 200)
                page.get_by_role("link", name="Review submitted application requests").click()
                page.get_by_role("link", name="Correction request for version 1", exact=True).click()
                expect(page.get_by_text("$39,000.00", exact=True)).to_be_visible()
                page.get_by_label("Outcome:", exact=True).select_option("APPROVED")
                page.get_by_label("Reason for this review decision (fictional only)").fill("Approved exact fictional correction.")
                page.get_by_role("checkbox", name="I reviewed the exact request and confirm this decision.").check()
                page.get_by_role("button", name="Record amendment review").click()
                expect(page.get_by_text("Applied version 2", exact=True)).to_be_visible()
                self.assertEqual(page.goto(case_page).status, 200)
                expect(page.get_by_text("ZIP 15146 · Applicant-reported", exact=True)).to_be_visible()
                with page.expect_download() as director_document:
                    page.get_by_role("link", name="Download the submitted fictional residence PDF").click()
                self.assertEqual(director_document.value.path().read_bytes(), residence_path.read_bytes())
                page.get_by_role("checkbox", name="I confirm the submitted fictional residence PDF supports this ZIP.").check()
                page.get_by_role("button", name="Record fictional residence review").click()
                page.reload()
                expect(page.get_by_text("ZIP 15146 · Supported by the fictional residence document", exact=True)).to_be_visible()
                expect(page.locator("#submitted-aid-policy-unavailable")).to_contain_text("approved geographic")
                expect(page.get_by_role("button", name="Record submitted assessment")).to_have_count(0)
                for width in (390, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                    evidence_dir = Path("artifacts/synthetic-demo")
                    if evidence_dir.is_dir():
                        page.screenshot(path=evidence_dir / f"submitted-residence-review-{width}.png", full_page=True)
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible(timeout=15000)
                self._family_login(page, expect)
                self.assertEqual(page.goto(family_url).status, 200)
                page.get_by_role("link", name="Read current effective version", exact=True).click()
                expect(page.get_by_text("$39,000.00", exact=True)).to_be_visible()
                page.get_by_role("link", name="Read original version 1", exact=True).click()
                expect(page.get_by_text("$40,000.00", exact=True)).to_be_visible()
                self.assertEqual(errors, [])
            finally:
                browser.close()

        original.refresh_from_db()
        self.assertEqual(sha256(bytes(original.questionnaire_ciphertext)).hexdigest(), original_hash)
        self.assertEqual(original.settlement.amount_cents, 5500)
        self.assertEqual(SyntheticFinalSubmission.objects.filter(application=self.draft).count(), 1)
        self.assertEqual(SyntheticSubmittedAssessment.objects.get(submission=original).result_payload["schema"],
                         "synthetic-submitted-assessment-v3")
        self.assertEqual(SyntheticStudentAidDecision.objects.filter(submission=original).count(), 1)
        self.assertEqual(SyntheticAmendmentDecision.objects.filter(request__submission=original).count(), 1)
        review = read_submitted_residence_review(user=self.actor, school_id=self.school.pk,
            academic_year_id=self.year.pk, application_id=self.draft.pk, source_version=2)
        self.assertEqual(review.submission_id, original.pk)
        self.assertEqual(review.amendment.applied_version, 2)
        print("PASS: detailed signed family to director, one fictional fee, V3 assessment and award, approved correction and scoped residence review", flush=True)


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | TAX_INCOME_SETTINGS))
class TaxReviewBrowserAcceptance(TaxIncomeFixture, SubmittedAidReaderFixture, TransactionTestCase):
    """Verify exact tax evidence through the signed director browser workflow."""

    _family_login = AuthenticatedFinancialBrowserAcceptance._family_login
    _director_login = AuthenticatedFinancialBrowserAcceptance._director_login
    filing_status = "SEPARATE"
    reported_agi = 4849000
    include_payment_review = True

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.credential = DirectorWebAuthnCredential.objects.get(grant=self.grant, credential_id_digest=self.digest)

    def test_signed_director_records_and_reloads_tax_discrepancy(self):
        from playwright.sync_api import expect, sync_playwright

        case_url = fixtures.ORIGIN + self.case_url(page=True)
        review_url = fixtures.ORIGIN + self.aid_url("tax_review")
        document_url = fixtures.ORIGIN + self.aid_url("tax_document", self.tax_rows[0].pk)
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, context, page, errors = _financial_browser(playwright, port, pin)
            try:
                self._family_login(page, expect)
                self.assertEqual(page.goto(review_url).status, 403)
                self.assertEqual(page.goto(document_url).status, 403)
                page.goto(fixtures.ORIGIN + "/customer/")
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Family sign-in")).to_be_visible()

                self._director_login(context, page, expect, case_url)
                self.assertEqual(page.goto(case_url).status, 200)
                page.get_by_role("link", name="Review fictional tax documents").click()
                expect(page.get_by_role("heading", name="Fictional tax review for 2025")).to_be_visible()
                with page.expect_download() as file:
                    page.get_by_role("link", name="Download Form 1040", exact=True).first.click()
                self.assertIn(b"JIREH FICTIONAL 2025 Form 1040", file.value.path().read_bytes())
                page.get_by_role("checkbox", name="I reviewed the complete fictional tax document set",
                                 exact=False).check()
                page.get_by_role("button", name="Compare and record tax review").click()
                expect(page.get_by_role("heading", name="Discrepancies found")).to_be_visible()
                expect(page.get_by_role("table")).to_have_count(2)
                agi = page.get_by_role("row").filter(has_text="Form 1040 adjusted gross income")
                expect(agi.first).to_contain_text("Discrepancy")
                expect(agi.last).to_contain_text("Match")
                withholding = page.get_by_role("row").filter(has_text="W-2 box 2 total")
                expect(withholding).to_have_count(2)
                expect(withholding.first).to_contain_text("Match")
                expect(withholding.last).to_contain_text("Match")
                owed = page.get_by_role("row").filter(has_text="Form 1040 amount owed")
                expect(owed.last).to_contain_text("$200.00")
                self.assertTrue(page.url.endswith(self.aid_url("tax_review")))
                page.reload()
                expect(page.get_by_role("heading", name="Discrepancies found")).to_be_visible()
                self.assertEqual(_database_readback(SyntheticTaxWageReview.objects.count), 1)
                self.assertEqual(_database_readback(SyntheticSubmittedAssessment.objects.count), 0)
                self.assertEqual(_database_readback(SyntheticStudentAidDecision.objects.count), 0)
                page.set_viewport_size({"width": 320, "height": 900})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                self.assertEqual(errors, [])
            finally:
                browser.close()


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | submitted_fixtures._SETTINGS | {
    "JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE": True,
}))
class InformationRequestBrowserAcceptance(SubmittedAidReaderFixture, TransactionTestCase):
    """Real HTTPS family login and director WebAuthn through reviewed response."""

    _family_login = AuthenticatedFinancialBrowserAcceptance._family_login
    _director_login = AuthenticatedFinancialBrowserAcceptance._director_login

    def setUp(self):
        from .test_information_request_storage import verified_notice_contact

        self.setUpTestData()
        super().setUp()
        self.credential = DirectorWebAuthnCredential.objects.get(grant=self.grant, credential_id_digest=self.digest)
        self.actor.user_permissions.add(Permission.objects.get(codename="review_synthetic_submission_amendment"))
        verified_notice_contact(self.parent)

    def test_signed_correspondence_and_assessment_resumption(self):
        from playwright.sync_api import expect, sync_playwright

        from .models import SyntheticInformationRequestEvent

        origin = fixtures.ORIGIN
        case_url = origin + self.case_url(page=True)
        family_url = origin + reverse("jireh_workspace_family", args=(self.school.pk, self.household.pk, self.year.pk))
        queue_url = origin + reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk))
        director_url = origin + reverse("jireh_director_information_requests",
                                        args=(self.school.pk, self.year.pk, self.draft.pk))
        text = "Explain this fictional difference. <b>Portal text only</b>"
        answer = "Here is the fictional supporting explanation."
        with _https_server(fixtures.RP) as (port, pin, _), sync_playwright() as playwright:
            browser, director, page, errors = _financial_browser(playwright, port, pin)
            family = browser.new_context(service_workers="block")
            family.route("**/*", lambda route: route.continue_()
                         if route.request.url.startswith(origin + "/") else route.abort())
            try:
                recipient = family.new_page()
                self._family_login(recipient, expect)
                self.assertEqual(recipient.goto(director_url).status, 403)
                self._director_login(director, page, expect, case_url)
                page.goto(case_url)
                page.get_by_role("link", name="Information requests").click()
                expect(page.get_by_role("heading", name="Information requests")).to_be_visible(timeout=5000)
                page.locator('[data-correspondence-action="draft"]').get_by_label("Request").fill(text, timeout=5000)
                page.get_by_role("button", name="Save draft request").click()
                expect(page.get_by_text(text, exact=True)).to_be_visible()
                detail_url = page.url
                recipient.goto(family_url)
                recipient.get_by_role("link", name="Information requests").click()
                expect(recipient.get_by_text("No requests are available.")).to_be_visible()
                family_list = recipient.url
                request_id = detail_url.rstrip("/").rsplit("/", 1)[1]
                self.assertEqual(recipient.goto(family_list + request_id + "/").status, 404)

                page.get_by_role("button", name="Publish to family portal").click()
                expect(page.get_by_role("status")).to_have_text("Published")
                page.get_by_role("button", name="Queue synthetic notification").click()
                expect(page.get_by_text("Synthetic notification status: SMTP_ACCEPTED")).to_be_visible()
                page.get_by_role("button", name="Reconcile synthetic notification").click()
                expect(page.get_by_text("Synthetic notification status: CONFIRMED")).to_be_visible()
                page.goto(queue_url)
                expect(page.get_by_role("link", name="Waiting for family response")).to_be_visible()
                page.goto(case_url)
                expect(page.get_by_text("Review the family’s response in correspondence", exact=False)).to_be_visible()

                recipient.goto(family_list)
                recipient.get_by_role("link", name="Open request 1").click()
                expect(recipient.get_by_text(text, exact=True)).to_be_visible()
                self.assertEqual(recipient.locator(".correspondence-text b").count(), 0)
                recipient.locator('[data-correspondence-action="respond"]').get_by_label("Response").fill(answer)
                recipient.get_by_label("Supplemental synthetic PDF").set_input_files({
                    "name": "synthetic.pdf", "mimeType": "application/pdf", "buffer": _ALLOWED_FIXTURES[0],
                })
                recipient.get_by_role("button", name="Submit response").click()
                expect(recipient.get_by_role("status")).to_have_text("Response received")
                page.goto(queue_url)
                page.get_by_role("link", name="Response ready for school review").click()
                page.get_by_role("link", name="Open request 1").click()
                expect(page.get_by_text(answer)).to_be_visible()
                with page.expect_download() as download:
                    page.get_by_role("link", name="Download supplemental document").click()
                self.assertEqual(download.value.path().read_bytes(), _ALLOWED_FIXTURES[0])
                page.get_by_role("checkbox", name="I reviewed the exact response", exact=False).check()
                page.get_by_role("button", name="Resume assessment review").click()
                expect(page.get_by_role("status")).to_have_text("Response reviewed")
                page.goto(case_url)
                page.get_by_label("Saved school policy:").select_option(str(self.policy_record.pk))
                page.get_by_label("Registered fictional evidence:").select_option(index=1)
                page.get_by_role("checkbox", name="Record an assessment using this saved policy").check()
                page.get_by_role("button", name="Record submitted assessment").click()
                expect(page.get_by_role("heading", name="Saved submitted aid assessment")).to_be_visible()
                self.assertEqual(_database_readback(SyntheticSubmittedAssessment.objects.count), 1)
                self.assertEqual(_database_readback(SyntheticInformationRequestEvent.objects.count), 7)
                self.assertEqual(_database_readback(SyntheticPaymentEvent.objects.count), 1)
                self.assertEqual(errors, [])
                print(f"PASS: Chromium {browser.version}, signed correspondence, verified synthetic notice, "
                      "supplemental PDF, queue review, resumed assessment, one synthetic fee", flush=True)
            finally:
                family.close()
                browser.close()
