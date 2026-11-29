"""Opt-in browser acceptance of the existing fixture-only financial profile."""
import base64
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth.models import Permission

from cryptography.hazmat.primitives import serialization
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jireh.schools.demo_seed import DEMO_SCHOOL_A_CODE
from jireh.schools.models import Student
from jireh.schools.operator_browser_acceptance import _database_readback, _https_server
from jireh.schools.saved_need_workspace import SavedNeedFixture
from jireh.schools.services import link_student_to_household
from . import test_customer_director_sessions as fixtures
from . import test_customer_financial_portal as financial
from .annual_school_plan import FICTIONAL_15145_PLAN
from .models import (
    AidApplication, FictionalNeedDecision, SyntheticAidOffer, SyntheticAidSubmission,
    SyntheticAmendmentDecision, SyntheticPaymentEvent,
    SyntheticApplicationReview, SyntheticFinalSubmission, SyntheticFinalSubmissionAudit,
    SyntheticIntakeWindow, SyntheticPendingPayment, SyntheticQuestionnaireDraft,
)
from .school_plan_revisions import record_fictional_school_plan
from .synthetic_document_views import _ALLOWED_FIXTURES
from .synthetic_settlement import record_fictional_payment_event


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
        for section, category in (("income", "EMPLOYMENT"), ("assets", "CASH"),
                                  ("liabilities", "MORTGAGE"), ("expenses", "HOUSING")):
            page.locator(f"#id_{section}-0-category").select_option(category)
            page.locator(f"#id_{section}-0-value").fill("40000.00" if section == "income" else "0.00")
            if section in ("income", "expenses"):
                page.locator(f"#id_{section}-0-period_start").fill("2026-01-01")
                page.locator(f"#id_{section}-0-period_end").fill(
                    "2026-12-31" if section == "income" else "2026-01-31",
                )
            else:
                page.locator(f"#id_{section}-0-as_of_date").fill("2026-06-30")
        page.get_by_role("button", name="Save fictional answers").click()
        expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 1")
        page.reload()
        self.assertEqual(Decimal(page.locator("#id_income-0-value").input_value()), Decimal("40000.00"))

    def _review_family(self, page, expect, family_url, case_url):
        self._family_login(page, expect)
        family_response = page.goto(family_url)
        self.assertEqual(family_response.status, 200)
        self.assertEqual(family_response.header_value("referrer-policy"), "same-origin")
        for grade in ("Elementary", "Middle"):
            page.get_by_role("button", name=f"Include {grade}").click()
            expect(page.get_by_text(f"{1 if grade == 'Elementary' else 2} selected", exact=True)).to_be_visible()
        page.get_by_role("button", name="Remove Elementary", exact=True).click()
        expect(page.locator("#selected-count")).to_have_text("1 selected")
        page.get_by_role("button", name="Include Elementary again", exact=True).click()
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
