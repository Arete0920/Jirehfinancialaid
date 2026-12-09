#!/usr/bin/env python3
"""Optional real-browser acceptance and screenshot/video capture for local demo.

Requires separately installed Playwright and Chromium. Run locally, never on
production or with a real school. No repository integration dependencies added.
"""
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


BASE = "http://127.0.0.1:8765"
ROOT = Path(__file__).resolve().parents[1]


def wait_for_demo(proc):
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError("Synthetic demo server terminated before readiness")
        try:
            with urllib.request.urlopen(BASE + "/local-demo/", timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(0.2)
    raise RuntimeError("Synthetic demo server did not become ready on loopback")


def verify_customer_workspace(sync_playwright, expect, output, runner):
    """Use a fresh disposable database, independent of the guided demo."""
    proc = subprocess.Popen(runner, cwd=ROOT)
    try:
        wait_for_demo(proc)
        # The older loopback-only fixture page already exposes its generated
        # throwaway password. Read it here solely for generic sign-in testing.
        # The customer workspace never includes fixture credentials.
        import json
        import re
        with urllib.request.urlopen(BASE + "/local-demo/", timeout=5) as response:
            fixture = response.read().decode("utf-8")
        match = re.search(r'const PASSWORD = "([^"]+)";', fixture)
        if match is None:
            raise RuntimeError("Disposable fixture credential unavailable")
        password = json.loads('"' + match.group(1) + '"')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()

            def assert_metric_layout(label):
                original = page.viewport_size
                for width in (320, 390, 768, 1280):
                    page.set_viewport_size({"width": width, "height": 900})
                    assert page.locator(".metric strong").count() > 0
                    assert page.locator(".metric strong").evaluate_all("""elements => elements.every(el => {
                        const card = el.closest('.metric');
                        const box = card.getBoundingClientRect();
                        const style = getComputedStyle(card);
                        const range = document.createRange();
                        range.selectNodeContents(el);
                        return [...range.getClientRects()].every(r =>
                            r.left >= box.left + parseFloat(style.paddingLeft) - 1 &&
                            r.right <= box.right - parseFloat(style.paddingRight) + 1);
                    })"""), f"{label}: metric overflow at {width}px"
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                        f"{label}: document overflow at {width}px"
                    )
                    if width in (320, 1280):
                        page.screenshot(path=str(output / f"{label}-{width}.png"), full_page=True)
                page.set_viewport_size(original)
                print(f"RESPONSIVE {label}: 4 viewport checks PASS", flush=True)

            def sign_in(username, *, via_presenter=True):
                if via_presenter:
                    # Exercise the actual presenter bridge, without a second login.
                    page.get_by_role("link", name="Return to presenter guide", exact=True).click()
                    family_link = page.get_by_role("link", name="Open family financial workspace")
                    director_link = page.get_by_role("link", name="Open director financial workspace")
                    expect(family_link).not_to_be_visible()
                    expect(director_link).not_to_be_visible()
                    persona, link, other = {
                        "local-demo-family": ("Family applicant Bennett Family", family_link, director_link),
                        "local-demo-director-a": ("Providence Christian Academy Financial aid director", director_link, family_link),
                        "local-demo-director-b": ("Covenant Christian Academy Financial aid director", director_link, family_link),
                    }[username]
                    page.get_by_role("button", name=persona, exact=True).click()
                    expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
                    expect(other).not_to_be_visible()
                    link.click()
                    expect(page.get_by_role("heading", name="Sign in")).to_have_count(0)
                else:
                    # Retain the original generic sign-in form acceptance.
                    page.goto(BASE + "/workspace/")
                    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
                    page.get_by_label("Username").fill(username)
                    page.get_by_label("Password").fill(password)
                    page.get_by_role("button", name="Sign in", exact=True).click()
                expect(page.get_by_role("heading", name="Your workspace")).to_be_visible()

            def sign_out():
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("heading", name="Sign in")).to_be_visible()

            sign_in("local-demo-family", via_presenter=False)
            expect(page.get_by_role("heading", name="Family applications")).to_be_visible()
            expect(page.get_by_role("heading", name="School director")).to_have_count(0)
            page.get_by_role("link", name=re.compile("Bennett Family")).click()
            family_url = page.url
            expect(page.locator("#draft-state")).to_have_text("No draft exists for this year.")

            def phantom_create(route):
                if route.request.method == "POST":
                    route.fulfill(status=200, content_type="application/json",
                                  body='{"id":"fictional-phantom","status":"DRAFT"}')
                else:
                    route.continue_()

            page.route("**/workspace/family/**/draft/", phantom_create)
            with page.expect_navigation():
                page.get_by_role("button", name="Create annual draft").click()
            expect(page.locator("#draft-state")).to_have_text("No draft exists for this year.")
            page.unroute("**/workspace/family/**/draft/", phantom_create)
            page.get_by_role("button", name="Create annual draft").click()
            expect(page.locator("#draft-state")).to_have_text("DRAFT — saved")
            save_students = page.get_by_role("button", name="Save selected students", exact=True)
            expect(save_students).to_be_disabled()
            all_students = page.get_by_role("checkbox", name="Select all available students")
            jordan = page.get_by_role("checkbox", name="Include Jordan Bennett", exact=True)
            taylor = page.get_by_role("checkbox", name="Include Taylor Bennett", exact=True)
            jordan.check()
            expect(taylor).not_to_be_checked()
            expect(all_students).not_to_be_checked()
            all_students.check()
            expect(jordan).to_be_checked()
            expect(page.get_by_role("checkbox", name="Include Taylor Bennett", exact=True)).to_be_checked()
            expect(page.locator("#selected-count")).to_have_text("0 selected")
            for width in (320, 390, 768, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), f"Student picker overflow at {width}px"
            page.screenshot(path=str(output / "customer-workspace-student-picker.png"), full_page=True)
            with page.expect_response(lambda res: res.url.endswith("/students/include/") and res.request.method == "POST") as included:
                save_students.click()
            assert included.value.status == 200
            expect(page.locator("#selected-count")).to_have_text("2 selected")
            page.reload()
            expect(page.locator("#selected-count")).to_have_text("2 selected")
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                family_nav = page.get_by_role("navigation", name="Family application sections")
                expect(family_nav).to_be_visible()
                assert family_nav.evaluate("el => [...el.querySelectorAll('a')].every(a => document.getElementById(a.hash.slice(1)))")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(output / f"family-application-workspace-{width}.png"), full_page=True)
            page.screenshot(path=str(output / "customer-workspace-family.png"), full_page=True)
            with page.expect_response(lambda res: res.url.endswith("/questionnaire/") and res.request.method == "GET") as loaded:
                page.get_by_role("link", name="Open financial questionnaire").click()
            assert loaded.value.headers.get("referrer-policy") == "same-origin"
            questionnaire_url = page.url
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 0")
            expect(page.locator("#questionnaire-progress")).to_contain_text("Section 1 of")
            position = page.locator("#questionnaire-section-position")
            expect(position).to_be_visible()
            expect(position).to_have_js_property("value", 1)
            assert position.evaluate("el => el.max > 1")
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                expect(page.locator(".buyer-questionnaire-layout")).to_have_class("buyer-questionnaire-layout is-guided")
                expect(page.locator("#questionnaire-save-heading")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(output / f"financial-interview-{width}.png"), full_page=True)
            expect(page.locator("#questionnaire-detailed-mode")).to_have_attribute("aria-pressed", "true")
            page.locator("#questionnaire-legacy-mode").click()
            page.locator('[data-questionnaire-go="income"]').click()
            expect(page.locator("#id_income-0-category")).to_be_visible()
            page.locator("#id_income-0-category").select_option("EMPLOYMENT")
            page.locator("#id_income-0-value").fill("1234.56")
            page.locator("#id_income-0-period_start").fill("2026-01-01")
            page.locator("#id_income-0-period_end").fill("2026-12-31")
            page.get_by_role("button", name="Add income row").click()
            page.locator("#id_income-1-category").select_option("SUPPORT")
            page.locator("#id_income-1-value").fill("100")
            page.locator("#id_income-1-period_start").fill("2026-01-01")
            page.locator("#id_income-1-period_end").fill("2026-12-31")
            page.locator('[data-questionnaire-go="assets"]').click()
            page.locator("#id_assets-0-category").select_option("CASH")
            page.locator("#id_assets-0-value").fill("500")
            page.locator("#id_assets-0-as_of_date").fill("2026-06-30")
            page.locator('[data-questionnaire-go="liabilities"]').click()
            page.locator("#id_liabilities-0-category").select_option("MORTGAGE")
            page.locator("#id_liabilities-0-value").fill("900")
            page.locator("#id_liabilities-0-as_of_date").fill("2026-06-30")
            page.locator('[data-questionnaire-go="expenses"]').click()
            page.locator("#id_expenses-0-category").select_option("HOUSING")
            page.locator("#id_expenses-0-value").fill("200")
            page.locator("#id_expenses-0-period_start").fill("2026-01-01")
            page.locator("#id_expenses-0-period_end").fill("2026-01-31")
            page.locator('[data-questionnaire-go="school"]').click()
            page.get_by_label("Include the example checklist?").select_option("no")
            expect(page.locator("#questionnaire-save-state")).to_contain_text("Unsaved changes")
            expect(page.locator("#questionnaire-save-state")).to_have_attribute("data-save-state", "unsaved")
            with page.expect_response(lambda res: res.url == questionnaire_url and res.request.method == "POST") as written:
                page.get_by_role("button", name="Save fictional answers").click()
            assert written.value.status == 302, f"Questionnaire save HTTP {written.value.status}"
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 1")
            expect(page.locator("#questionnaire-save-state")).to_have_attribute("data-save-state", "unchanged")
            page.reload()
            expect(page.locator("#id_income-0-value")).to_have_value("1234.56")
            expect(page.locator("#id_income-1-category")).to_have_value("SUPPORT")
            expect(page.locator("#id_assets-0-category")).to_have_value("CASH")
            expect(page.locator("#id_liabilities-0-category")).to_have_value("MORTGAGE")
            expect(page.locator("#id_expenses-0-category")).to_have_value("HOUSING")
            expect(page.get_by_label("Include the example checklist?")).to_have_value("no")
            page.locator('[data-questionnaire-go="income"]').click()
            page.locator("#id_income-0-value").fill("765.43")
            page.locator("#id_income-1-DELETE").check()
            page.get_by_role("button", name="Save fictional answers").click()
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 2")
            expect(page.locator("#id_income-0-value")).to_have_value("765.43")
            expect(page.locator("#id_income-1-category")).to_have_value("")
            page.screenshot(path=str(output / "customer-workspace-questionnaire.png"), full_page=True)
            page.get_by_role("link", name="Return to annual application").click()
            page.get_by_role("link", name="Manage supporting documents").click()
            documents_url = page.url
            expect(page.locator("#document-count")).to_have_text("0 listed")
            expect(page.locator(".buyer-upload #document-file")).to_be_visible()

            def select_and_save_sample(label, expected_count):
                with page.expect_download() as downloaded:
                    page.get_by_role("link", name=label).click()
                path = downloaded.value.path()
                original_bytes = path.read_bytes()
                page.locator("#document-file").set_input_files(str(path))
                with page.expect_response(lambda res: res.url.endswith("/documents/upload/") and res.request.method == "POST") as uploaded:
                    page.get_by_role("button", name="Save fictional document").click()
                assert uploaded.value.status == 200, f"Document upload HTTP {uploaded.value.status}"
                expect(page.locator("#document-count")).to_have_text(f"{expected_count} listed")
                return original_bytes

            original = select_and_save_sample("Original fictional PDF", 1)
            original_row = page.locator('[data-document-version="1"]')
            original_read_url = BASE + original_row.get_by_role("link", name="Download saved PDF").get_attribute("href")
            assert page.request.get(original_read_url).body() == original
            corrected = select_and_save_sample("Corrected fictional PDF", 2)
            assert corrected != original
            corrected_row = page.locator('[data-document-version="2"]')
            corrected_read_url = BASE + corrected_row.get_by_role("link", name="Download saved PDF").get_attribute("href")
            with page.expect_download() as saved_download:
                corrected_row.get_by_role("link", name="Download saved PDF").click()
            assert saved_download.value.path().read_bytes() == corrected
            page.get_by_role("button", name="Remove version 1").click()
            expect(page.locator("#document-count")).to_have_text("1 listed")
            assert page.request.get(original_read_url).status == 404
            page.reload()
            expect(page.locator('[data-document-version="2"]')).to_be_visible()
            expect(page.locator('[data-document-version="2"] .buyer-document-status')).to_have_text("Saved")
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                doc_nav = page.get_by_role("navigation", name="Document workflow")
                expect(doc_nav).to_be_visible()
                assert doc_nav.evaluate("el => [...el.querySelectorAll('a')].every(a => document.getElementById(a.hash.slice(1)))")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(output / f"family-document-center-{width}.png"), full_page=True)
            page.screenshot(path=str(output / "customer-workspace-documents.png"), full_page=True)
            page.get_by_role("link", name="Return to annual application").click()
            page.get_by_role("link", name="Review fictional application").click()
            expect(page.locator("#review-status")).to_have_text("Review required")
            expect(page.locator(".buyer-review-summary")).to_have_attribute("data-review-state", "review-required")
            expect(page.locator("#submission-state")).to_have_text("Application state: DRAFT")
            expect(page.locator("#submission-fee")).to_have_text("Annual household fee at submission: $55.00 USD")
            expect(page.locator('[data-submission-blocker="submission_review_confirmation_required"]')).to_be_visible()
            expect(page.locator("#submission-readiness-status")).to_have_text("Final submission unavailable")
            page.get_by_role("checkbox", name="I reviewed this saved fictional application.").check()
            page.get_by_role("button", name="Confirm fictional review").click()
            expect(page.locator("#review-status")).to_have_text("Current fictional review confirmed")
            expect(page.locator(".buyer-review-summary")).to_have_attribute("data-review-state", "confirmed")
            expect(page.locator('[data-submission-blocker="submission_review_confirmation_required"]')).to_have_count(0)
            expect(page.locator('[data-submission-blocker="submission_disclosure_not_approved"]')).to_be_visible()
            expect(page.locator('[data-submission-blocker="submission_payment_unreconciled"]')).to_be_visible()
            expect(page.locator("#submission-readiness-status")).to_have_text("Final submission unavailable")
            page.screenshot(path=str(output / "customer-workspace-review.png"), full_page=True)
            review_url = page.url
            page.goto(questionnaire_url)
            page.locator('[data-questionnaire-go="school"]').click()
            page.get_by_label("Include the example checklist?").select_option("yes")
            page.get_by_role("button", name="Save fictional answers").click()
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 3")
            page.goto(review_url)
            expect(page.locator("#review-status")).to_have_text("Review required")
            expect(page.locator("#submission-revision")).to_have_text("Reviewed financial revision: 3")
            expect(page.locator('[data-submission-blocker="submission_review_confirmation_required"]')).to_be_visible()
            expect(page.locator('[data-submission-blocker="submission_payment_unreconciled"]')).to_be_visible()
            expect(page.get_by_text("Include the example checklist? · Yes · v1", exact=True)).to_be_visible()
            page.get_by_role("checkbox", name="I reviewed this saved fictional application.").check()
            page.get_by_role("button", name="Confirm fictional review").click()
            expect(page.locator("#review-status")).to_have_text("Current fictional review confirmed")
            sign_out()
            assert page.request.get(review_url).status == 403
            assert page.request.get(documents_url).status == 403
            assert page.request.get(corrected_read_url).status == 403
            assert page.request.get(family_url).status == 403
            assert page.request.get(questionnaire_url).status == 403

            sign_in("local-demo-director-a")
            expect(page.get_by_role("heading", name="Family applications")).to_have_count(0)
            page.get_by_role("link", name=re.compile("Providence Christian Academy")).click()
            director_a_url = page.url
            expect(page.locator("#draft-total")).to_have_text("1")
            expect(page.locator("#household-total")).to_have_text("1")
            expect(page.locator("#child-total")).to_have_text("2")
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                expect(page.get_by_role("navigation", name="Director dashboard sections")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert page.locator(".buyer-admin-nav").evaluate("el => getComputedStyle(el).position") == ("sticky" if width == 1280 else "static")
                page.screenshot(path=str(output / f"director-command-center-{width}.png"), full_page=True)
            page.get_by_role("link", name="Draft cases", exact=True).click()
            expect(page.get_by_role("link", name="Draft cases", exact=True)).to_have_attribute("aria-current", "page")
            expect(page.locator("#case-status-filter")).to_have_value("DRAFT")
            page.get_by_role("link", name="Submitted cases", exact=True).click()
            expect(page.locator("#case-status-filter")).to_have_value("SUBMITTED")
            expect(page.get_by_role("link", name="Open case")).to_have_count(0)
            page.get_by_role("link", name="All cases", exact=True).click()
            page.screenshot(path=str(output / "customer-workspace-director.png"), full_page=True)
            page.get_by_role("link", name="Open case").click()
            case_url = page.url
            expect(page.locator("#case-child-count")).to_have_text("2")
            expect(page.locator("#director-evidence-revision")).to_have_text("Saved questionnaire revision: 3")
            expect(page.locator("#director-document-status")).to_have_text("Supporting document metadata present")
            expect(page.locator("#director-review-history")).to_have_text("Historical confirmation at saved revision")
            evidence = page.get_by_role("table", name="Assessment evidence by category")
            expect(evidence.locator("tbody tr")).to_have_count(5)
            expect(evidence.get_by_text("Policy pending")).to_have_count(4)
            expect(page.locator("#assessment-open-seats")).to_have_text("65 open seats")
            expect(page.locator("#enrollment-preview-maximum")).to_have_text("$1,000.00")
            expect(page.locator("#assessment-combined-status")).to_contain_text("Combined recommendation unavailable")
            expect(page.locator("#director-example-total")).to_have_count(0)
            print("ASSESSMENT EVIDENCE: saved need and four unresolved categories: PASS", flush=True)
            expect(page.locator("#saved-need-unmet")).to_have_text("$23,825.00")
            expect(page.locator("#saved-need-revisions")).to_contain_text("Questionnaire revision 3")
            expect(page.locator("#director-receipt-status")).to_have_text("No fictional receipt recorded")
            expect(page.get_by_role("button", name="Record fictional $250 need offer")).to_have_count(0)
            for width in (390, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                nav = page.get_by_role("navigation", name="Application review sections")
                expect(nav).to_be_visible()
                assert nav.evaluate("el => [...el.querySelectorAll('a')].filter(a => a.getAttribute('href').startsWith('#')).every(a => document.getElementById(a.hash.slice(1)))")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(output / f"director-case-workspace-{width}.png"), full_page=True)
            page.screenshot(path=str(output / "customer-workspace-director-case.png"), full_page=True)
            assert page.request.get(family_url).status == 404
            assert page.request.get(questionnaire_url).status == 404
            assert page.request.get(documents_url).status == 404
            assert page.request.get(review_url).status == 404
            assert page.request.get(corrected_read_url).status == 404

            page.goto(BASE + "/local-demo/director-summary/")
            page.get_by_role("link", name="Open fictional tuition and aid planning").click()
            planning_url = page.url
            region = page.get_by_role("region", name="Regional tuition need")
            expect(region.get_by_role("link", name="HUD FY 2027")).to_be_visible()
            expect(region.get_by_text("$13,959.00", exact=True)).to_be_visible()
            page.get_by_label("Proposed award in dollars").fill("2500.00")
            page.get_by_label("Aid category").select_option(label="Enrollment")
            page.get_by_role("button", name="Project award").click()
            expect(region.get_by_text("$13,959.00", exact=True)).to_be_visible()
            expect(page.get_by_text("$22,325.00", exact=True)).to_be_visible()
            expect(page.get_by_text("$247,500.00", exact=True)).to_be_visible()
            page.screenshot(path=str(output / "director-regional-planning.png"), full_page=True)
            page.get_by_role("link", name="Back to director workload").click()
            expect(page.get_by_text("$0.00", exact=True)).to_be_visible()
            page.goto(director_a_url)
            sign_out()

            sign_in("local-demo-director-b")
            page.get_by_role("link", name=re.compile("Covenant Christian Academy")).click()
            expect(page.locator("#draft-total")).to_have_text("0")
            assert page.request.get(director_a_url).status == 404
            assert page.request.get(case_url).status == 404
            assert page.request.get(corrected_read_url).status == 404
            assert page.request.get(planning_url).status == 404
            sign_out()

            sign_in("local-demo-family")
            page.goto(family_url)
            expect(page.locator("#selected-count")).to_have_text("2 selected")
            assert page.request.get(director_a_url).status == 404
            assert page.request.get(planning_url).status == 404
            page.goto(questionnaire_url)
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 3")
            expect(page.locator("#id_income-0-value")).to_have_value("765.43")
            expect(page.get_by_label("Include the example checklist?")).to_have_value("yes")
            page.goto(review_url)
            expect(page.locator("#review-status")).to_have_text("Current fictional review confirmed")
            page.goto(documents_url)
            expect(page.locator("#document-count")).to_have_text("1 listed")
            assert page.request.get(corrected_read_url).body() == corrected
            page.goto(review_url)
            page.get_by_role("button", name="Request private contributor review").click()
            expect(page.locator('[data-submission-blocker="submission_additional_review_pending"]')).to_have_text(
                "Additional review is pending.",
            )
            sign_out()
            sign_in("local-demo-director-a")
            page.goto(case_url)
            expect(page.get_by_role("heading", name="Private contributor review")).to_be_visible()
            expect(page.get_by_text("Additional review is pending.", exact=True)).to_be_visible()
            expect(page.locator("#saved-need-status")).to_be_visible()
            expect(page.locator("#saved-need-unmet")).to_have_count(0)
            page.get_by_label("Review decision").select_option("alternate_evidence_accepted")
            page.get_by_role("button", name="Record contributor decision").click()
            expect(page.get_by_text("Alternate evidence accepted", exact=True)).to_be_visible()
            sign_out()
            sign_in("local-demo-family")
            page.goto(review_url)
            expect(page.locator("#contributor-review-status")).to_have_text("Additional review completed.")
            expect(page.locator('[data-submission-blocker="submission_additional_review_pending"]')).to_have_count(0)
            expect(page.locator('[data-submission-blocker="submission_payment_unreconciled"]')).to_be_visible()
            expect(page.get_by_text("Alternate evidence accepted", exact=True)).to_have_count(0)
            sign_out()
            print("CONTRIBUTOR REVIEW: private request, director decision and neutral family readback: PASS", flush=True)
            sign_in("local-demo-family")
            page.goto(questionnaire_url)
            page.locator('[data-questionnaire-go="income"]').click()
            page.locator("#id_income-0-value").fill("40000")
            page.get_by_role("button", name="Save fictional answers").click()
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 4")
            sign_out()
            sign_in("local-demo-director-a")
            page.goto(case_url)
            expect(page.locator("#saved-need-unmet")).to_have_text("$13,959.00")
            expect(page.locator("#saved-need-revisions")).to_contain_text("Questionnaire revision 4")
            page.screenshot(path=str(output / "director-saved-need.png"), full_page=True)
            page.get_by_role("checkbox", name="I reviewed the seeded fictional evidence.").check()
            with page.expect_response(lambda res: res.url.endswith("/income-evidence/") and res.request.method == "POST") as review:
                page.get_by_role("button", name="Record fictional income evidence").click()
            assert review.value.status == 302
            expect(page.locator("#income-evidence-baseline")).to_have_text("$13,959.00")
            expect(page.locator("#income-evidence-adjusted")).to_have_text("$18,959.00")
            expect(page.locator("#saved-need-unmet")).to_have_text("$13,959.00")
            page.screenshot(path=str(output / "director-income-evidence.png"), full_page=True)
            print("CHANGED INCOME: recorded seeded evidence and compared both estimates: PASS", flush=True)
            page.get_by_label("Scenario committed aid in dollars").fill("10000")
            page.get_by_label("Proposed need aid in dollars").fill("2500")
            with page.expect_response(lambda res: res.url.endswith("/need-projection/") and res.request.method == "POST") as projected:
                page.get_by_role("button", name="Project fictional need aid").click()
            assert projected.value.status == 200, f"Need projection HTTP {projected.value.status}"
            expect(page.locator("#projection-household-balance")).to_have_text("$22,325.00")
            expect(page.locator("#projection-remaining-budget")).to_have_text("$237,500.00")
            expect(page.get_by_text("No funds have been allocated.", exact=False)).to_be_visible()
            page.screenshot(path=str(output / "director-saved-need-projection.png"), full_page=True)
            assert_metric_layout("need-projection")
            page.get_by_role("link", name="Return to application review").click()
            expect(page.locator("#director-receipt-status")).to_have_text("No fictional receipt recorded")
            sign_out()
            print("SAVED NEED: changed persisted income drives the director calculation: PASS", flush=True)
            sign_in("local-demo-family")
            page.goto(review_url)
            page.get_by_role("checkbox", name="I reviewed this saved fictional application.").check()
            page.get_by_role("button", name="Confirm fictional review").click()
            expect(page.locator("#review-status")).to_have_text("Current fictional review confirmed")
            page.get_by_role("checkbox", name="Record only a fictional rehearsal receipt.").check()
            page.get_by_role("button", name="Record fictional rehearsal receipt").click()
            expect(page.locator("#rehearsal-receipt-status")).to_have_text("Fictional rehearsal receipt recorded")
            expect(page.locator("#submission-readiness-status")).to_have_text("Final submission unavailable")
            sign_out()
            sign_in("local-demo-director-a")
            page.goto(case_url)
            for amount in ("2500", "2000"):
                page.get_by_label("Fictional need decision dollars").fill(amount)
                page.get_by_role("checkbox", name="Record a nonbinding fictional decision.").check()
                with page.expect_response(lambda res: res.url.endswith("/need-decision/") and res.request.method == "POST") as decided:
                    page.get_by_role("button", name="Record fictional need decision").click()
                assert decided.value.status == 302
            expect(page.get_by_role("table", name="Fictional need decision history").locator("tbody tr")).to_have_count(2)
            page.screenshot(path=str(output / "director-need-decision-history.png"), full_page=True)
            page.goto(director_a_url)
            expect(page.locator("#decision-budget-allocated")).to_have_text("$2,000.00")
            expect(page.locator("#decision-budget-remaining")).to_have_text("$248,000.00")
            assert_metric_layout("decision-budget")
            expect(page.locator("#fictional-offer-total")).to_have_text("0")
            sign_out()
            sign_in("local-demo-family")
            page.goto(family_url)
            expect(page.locator("#family-decision-amount")).to_have_text("$2,000.00")
            assert page.request.get(case_url).status == 404
            page.screenshot(path=str(output / "family-need-decision.png"), full_page=True)
            sign_out()
            print("NEED DECISIONS: explicit fictional receipt, append-only director adjustment, reconciled budget and family readback: PASS", flush=True)
            # Detailed intake invalidates the earlier review; it must not
            # produce a legacy financial estimate.
            sign_in("local-demo-family")
            page.goto(questionnaire_url)
            page.locator("#questionnaire-detailed-mode").click()
            page.locator('[data-questionnaire-go="profile_circumstances"]').click()
            for field, value in (
                ("has_properties", "NO"), ("has_vehicles", "YES"), ("has_education_costs", "YES"),
                ("has_businesses", "YES"),
                ("income_changed", "NO"), ("sources_distinct", "YES"),
            ):
                page.locator(f"#id_profile_circumstances-{field}").select_option(value)
            page.locator('[data-questionnaire-go="profile_income"]').click()
            page.locator("#id_profile_income-wages").fill("35000")
            page.locator("#id_profile_income-complete").select_option("YES")
            expect(page.locator('[data-questionnaire-go="profile_properties"]')).to_have_count(0)
            expect(page.locator("#id_profile_income-business")).not_to_be_visible()
            page.locator('[data-questionnaire-go="profile_businesses"]').click()
            page.locator("#id_profile_businesses-0-reference").fill("Sample firm")
            page.locator("#id_profile_businesses-0-business_type").select_option("PARTNERSHIP")
            page.locator("#id_profile_businesses-0-ownership_percent").fill("50")
            page.locator("#id_profile_businesses-0-income_annual").fill("5000")
            page.locator("#id_profile_businesses-0-net_equity").fill("3000")
            page.locator("#id_profile_businesses-0-balance_date").fill("2026-06-30")
            page.locator('[data-questionnaire-go="profile_assets"]').click()
            page.locator("#id_profile_assets-checking").fill("10000")
            page.locator("#id_profile_assets-balance_date").fill("2026-06-30")
            page.locator("#id_profile_assets-complete").select_option("YES")
            page.locator('[data-questionnaire-go="profile_debts"]').click()
            page.locator("#id_profile_debts-credit_cards").fill("1000")
            page.locator("#id_profile_debts-balance_date").fill("2026-06-30")
            page.locator("#id_profile_debts-complete").select_option("YES")
            page.locator('[data-questionnaire-go="profile_housing"]').click()
            expect(page.locator("#id_profile_housing-market_value")).not_to_be_visible()
            page.locator("#id_profile_housing-tenure").select_option("RENT")
            expect(page.locator("#id_profile_housing-rent_monthly")).to_be_visible()
            expect(page.locator("#id_profile_housing-mortgage_monthly")).not_to_be_visible()
            page.locator("#id_profile_housing-rent_monthly").fill("1750")
            page.locator("#id_profile_housing-utilities_in_rent").select_option("NO")
            page.locator('[data-questionnaire-go="profile_vehicles"]').click()
            page.locator("#id_profile_vehicles-0-ownership").select_option("FINANCED")
            page.locator("#id_profile_vehicles-0-make_model").fill("Sample sedan")
            page.locator("#id_profile_vehicles-0-model_year").fill("2021")
            page.locator("#id_profile_vehicles-0-market_value").fill("12000")
            page.locator("#id_profile_vehicles-0-loan_balance").fill("5000")
            page.locator("#id_profile_vehicles-0-balance_date").fill("2026-06-30")
            page.locator("#id_profile_vehicles-0-payment_monthly").fill("250")
            page.get_by_role("button", name="Add vehicle", exact=True).click()
            page.locator("#id_profile_vehicles-1-ownership").select_option("LEASED")
            expect(page.locator("#id_profile_vehicles-1-market_value")).not_to_be_visible()
            page.locator("#id_profile_vehicles-1-make_model").fill("Sample wagon")
            page.locator("#id_profile_vehicles-1-model_year").fill("2024")
            page.locator("#id_profile_vehicles-1-payment_monthly").fill("300")
            # Leave a changed repeatable field focused and click another
            # section directly. A blur event must not destroy the clicked nav.
            page.locator('[data-questionnaire-go="profile_expenses"]').click()
            expect(page.locator("#questionnaire-progress")).to_contain_text("Household expenses")
            expect(page.locator("#id_profile_expenses-electricity")).to_be_visible()
            page.locator("#expense-converter summary").click()
            page.locator("#expense-converter-category").select_option("id_profile_expenses-electricity")
            page.locator("#expense-converter-monthly").fill("100.25")
            page.locator("#expense-converter-apply").click()
            expect(page.locator("#id_profile_expenses-electricity")).to_have_value("1203.00")
            page.locator("#expense-converter-monthly").fill("200")
            page.locator("#expense-converter-apply").click()
            expect(page.locator("#id_profile_expenses-electricity")).to_have_value("1203.00")
            expect(page.locator("#expense-converter-result")).to_contain_text("Clear it first")
            page.locator("#id_profile_expenses-medical").fill("0")
            page.locator('[data-questionnaire-go="profile_education"]').click()
            page.locator("#id_profile_education-0-dependent_label").fill("Sample dependent")
            page.locator("#id_profile_education-0-school_level").select_option("K12")
            page.locator("#id_profile_education-0-tuition").fill("4000")
            page.locator("#id_profile_education-0-scholarships").fill("500")
            page.locator("#id_profile_education-0-student_income").fill("0")
            page.locator('[data-questionnaire-go="profile_housing"]').click()
            expect(page.locator("#questionnaire-progress")).to_contain_text("Housing")
            page.get_by_role("button", name="Save and continue", exact=True).click()
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 5")
            expect(page.locator("#questionnaire-progress")).to_contain_text("Vehicles")
            page.reload()
            expect(page.locator("#questionnaire-progress")).to_contain_text("Vehicles")
            expect(page.locator("#questionnaire-detailed-mode")).to_have_attribute("aria-pressed", "true")
            page.locator('[data-questionnaire-go="profile_housing"]').click()
            expect(page.locator("#id_profile_housing-rent_monthly")).to_have_value("1750.00")
            page.screenshot(path=str(output / "detailed-housing.png"), full_page=True)
            page.locator('[data-questionnaire-go="profile_vehicles"]').click()
            expect(page.locator("#id_profile_vehicles-1-make_model")).to_have_value("Sample wagon")
            page.screenshot(path=str(output / "detailed-vehicles.png"), full_page=True)
            page.goto(review_url)
            expect(page.get_by_role("heading", name="Saved detailed financial answers — not assessed")).to_be_visible()
            expect(page.get_by_text("$1,750.00", exact=True)).to_be_visible()
            expect(page.get_by_text("Sample wagon", exact=True)).to_be_visible()
            expect(page.get_by_text("Sample firm", exact=True)).to_be_visible()
            expect(page.get_by_text("$1,203.00", exact=True)).to_be_visible()
            expect(page.locator("#detailed-document-checklist")).to_contain_text("Business tax return")
            expect(page.locator("#detailed-document-checklist")).to_contain_text("Rental agreement")
            expect(page.get_by_role("button", name="Confirm fictional review")).to_have_count(0)
            expect(page.locator("#submission-readiness-status")).to_have_text("Final submission unavailable")
            page.screenshot(path=str(output / "detailed-profile-review.png"), full_page=True)
            sign_out()
            sign_in("local-demo-director-a")
            page.goto(case_url)
            expect(page.locator("#saved-need-unmet")).to_have_count(0)
            expect(page.locator("#detailed-need-income")).to_have_text("$40,000.00")
            expect(page.locator("#detailed-need-unmet")).to_have_text("$13,959.00")
            expect(page.get_by_role("button", name="Record fictional need decision")).to_have_count(0)
            page.screenshot(path=str(output / "detailed-need-preview.png"), full_page=True)
            assert page.request.get(questionnaire_url).status == 404
            sign_out()
            sign_in("local-demo-family")
            page.goto(questionnaire_url + "#questionnaire-resume-profile_housing")
            zip_field = page.get_by_label("Residential ZIP code")
            expect(zip_field).to_have_value("")
            zip_field.fill("15146")
            page.get_by_role("button", name="Save and continue", exact=True).click()
            expect(page.locator("#questionnaire-revision")).to_have_text("Saved revision: 6")
            page.reload()
            page.locator('[data-questionnaire-go="profile_housing"]').click()
            expect(zip_field).to_have_value("15146")
            page.goto(review_url)
            expect(page.get_by_text("15146", exact=True)).to_be_visible()
            sign_out()
            sign_in("local-demo-director-a")
            page.goto(case_url)
            expect(page.locator("#detailed-residence-reference")).to_contain_text("Reported ZIP 15146")
            expect(page.get_by_text("2 bedrooms · $1,520.00 per month", exact=True)).to_be_visible()
            expect(page.locator("#detailed-need-unmet")).to_have_count(0)
            assert page.request.get(questionnaire_url).status == 404
            for width in (320, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.locator("#detailed-need-preview").screenshot(
                    path=str(output / f"zip5-housing-reference-{width}.png"))
            sign_out()
            sign_in("local-demo-director-b")
            assert page.request.get(case_url).status == 404
            sign_out()
            print("ZIP5: family save/resume, director HUD reference, and school isolation: PASS", flush=True)
            print("DETAILED INTAKE: conditional housing, two vehicles, education, saved readback and assessment hold: PASS", flush=True)
            context.close()
            browser.close()
        print("CUSTOMER WORKSPACE: sign-in, saved draft, financial correction, selected PDF upload, versioned readback/removal, director readback, cross-school denial and logout: PASS", flush=True)
        print("DIRECTOR PLANNING: regional need, separate award projection, unchanged saved offers and scope denials: PASS", flush=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main():
    try:
        from playwright.sync_api import sync_playwright, expect
    except ImportError:
        raise SystemExit(
            "Playwright not installed. Install it separately and install Chromium; "
            "do not change Jireh runtime requirements."
        )

    output = ROOT / "artifacts" / "synthetic-demo"
    output.mkdir(parents=True, exist_ok=True)
    runner = [sys.executable, str(ROOT / "scripts" / "run_local_browser_demo.py")]
    proc = subprocess.Popen(runner, cwd=ROOT)
    try:
        wait_for_demo(proc)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                record_video_dir=str(output),
            )
            page = context.new_page()
            page.goto(BASE + "/local-demo/", wait_until="networkidle")
            expect(page.get_by_text("SAMPLE DATA · NOT LIVE", exact=True)).to_be_visible()
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Choose a persona")
            roles = page.get_by_role("group", name="Choose a demonstration role")
            expect(roles.get_by_role("button")).to_have_count(4)
            for label in ("Family applicant Bennett Family",
                          "Providence Christian Academy Financial aid director",
                          "Covenant Christian Academy Financial aid director",
                          "Arete platform operator School operations"):
                expect(roles.get_by_role("button", name=label, exact=True)).to_have_attribute("aria-pressed", "false")
            for width in (320, 390, 768, 1024, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                assert roles.evaluate("""(group, columns) => {
                    const cards = [...group.querySelectorAll('button')].map(el => el.getBoundingClientRect());
                    const first = cards[0];
                    return cards.every((card, index) => {
                        const row = Math.floor(index / columns), col = index % columns;
                        return Math.abs(card.width - first.width) < 1 &&
                            Math.abs(card.height - first.height) < 1 &&
                            Math.abs(card.left - cards[col].left) < 1 &&
                            Math.abs(card.top - cards[row * columns].top) < 1 &&
                            card.right <= group.getBoundingClientRect().right + 1;
                    }) && (columns === 1 || cards[1].left > first.left);
                }""", 1 if width <= 420 else 2), f"Unbalanced role cards at {width}px"
            page.set_viewport_size({"width": 1280, "height": 900})
            page.screenshot(path=str(output / "persona-selection.png"), full_page=True)
            expect(page.locator("#presenter-activity")).not_to_have_attribute("open", "")

            def open_verification(selector):
                details = page.locator(selector)
                if not details.evaluate("(element) => element.open"):
                    details.locator("summary").click()
                expect(details).to_have_attribute("open", "")

            # The presenter guide is a manual checklist, not an authorization or
            # progress mechanism. Opening it must not select a persona.
            guide = page.locator("#presenter-guide")
            guide.locator("summary").click()
            expect(guide).to_have_attribute("open", "")
            expect(guide.get_by_role("list", name="Presenter checklist").get_by_role("listitem")).to_have_count(8)
            expect(page.locator("#authstatus")).to_have_text("Signed out")
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Choose a persona")
            page.screenshot(path=str(output / "manual-presenter-guide.png"), full_page=True)
            guide.locator("summary").click()

            def summary_status(path):
                return page.evaluate("""async path => {
                    const response = await fetch(path, {
                        credentials: "same-origin", cache: "no-store"
                    });
                    return response.status;
                }""", path)

            director_url = "/local-demo/director-summary/"
            operations_url = "/local-demo/platform-operations/"
            assert summary_status(director_url) == 403, "Anonymous director report exposed"
            assert summary_status(operations_url) == 403, "Anonymous operator report exposed"

            def verify_director_report(school_name, expected, filename):
                page.get_by_role("link", name="View verified school workload").click()
                expect(page.get_by_role("heading", name="Director workload")).to_be_visible()
                expect(page.get_by_text(school_name, exact=True)).to_be_visible()
                expect(page.get_by_text("Not a live financial-aid report.")).to_be_visible()
                labels = (
                    "Draft household applications",
                    "Distinct draft households",
                    "Selected household-child links",
                    "Fictional receipts",
                    "Fictional offered-aid records",
                    "Fictional offer face value",
                )
                for label, value in zip(labels, expected, strict=True):
                    card = page.locator(".card").filter(
                        has=page.get_by_role("heading", name=label, exact=True)
                    )
                    expect(card.locator(".number")).to_have_text(value)
                page.screenshot(path=str(output / filename), full_page=True)
                page.get_by_role("link", name="Return to the fictional family walkthrough").click()

            page.get_by_role("button", name="Family applicant Bennett Family").click()
            expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
            expect(page.locator("#school-name")).to_have_text("Providence Christian Academy")
            expect(roles.get_by_role("button", name="Family applicant Bennett Family", exact=True)).to_have_attribute("aria-pressed", "true")
            expect(roles.get_by_role("button", name="Covenant Christian Academy Financial aid director", exact=True)).to_have_attribute("aria-pressed", "false")
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("View household")
            # CROWN saved-record truth: a successful POST is not proof that
            # the annual draft was persisted. A fictional forged response must
            # never unlock child selection or duplicate POST retries.
            forged_body = '{"id":"00000000-0000-4000-8000-000000000001","status":"DRAFT"}'
            def phantom_draft(route):
                if route.request.method == "POST":
                    route.fulfill(status=200, content_type="application/json", body=forged_body)
                else:
                    route.continue_()
            page.route("**/aid-application/draft/", phantom_draft)
            page.get_by_role("button", name="Create / resume annual draft").click()
            expect(page.locator("#draft-status")).to_have_text("Verification required")
            expect(page.get_by_role("button", name="Create / resume annual draft")).to_be_disabled()
            expect(page.locator("#events")).to_contain_text("independent saved-record verification")
            expect(page.locator("#presenter-activity")).to_have_attribute("open", "")
            # A separate GET confirms no annual draft was created. Only then
            # may the family attempt the actual write again.
            page.unroute("**/aid-application/draft/", phantom_draft)
            page.get_by_role("button", name="Refresh household").click()
            expect(page.locator("#draft-status")).to_have_text("Not created")
            expect(page.get_by_role("button", name="Create / resume annual draft")).to_be_enabled()

            # HTTP 503 after dispatch is ambiguous: the server might have
            # committed. The page may not enable an immediate duplicate POST.
            def uncertain_write(route):
                if route.request.method == "POST":
                    route.fulfill(status=503, content_type="application/json",
                                  body='{"detail":"Unavailable."}')
                else:
                    route.continue_()
            page.route("**/aid-application/draft/", uncertain_write)
            page.get_by_role("button", name="Create / resume annual draft").click()
            expect(page.locator("#draft-status")).to_have_text("Verification required")
            expect(page.get_by_role("button", name="Create / resume annual draft")).to_be_disabled()
            page.unroute("**/aid-application/draft/", uncertain_write)
            page.get_by_role("button", name="Refresh household").click()
            expect(page.locator("#draft-status")).to_have_text("Not created")
            expect(page.get_by_role("button", name="Create / resume annual draft")).to_be_enabled()

            page.get_by_role("button", name="Create / resume annual draft").click()
            expect(page.locator("#draft-status")).to_have_text("DRAFT")
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Create annual draft")
            for selected_count in range(2):
                page.locator("#children button").filter(has_text="Select child").first.click()
                # Wait for each async POST and UI refresh before the next click.
                expect(
                    page.locator("#children button").filter(has_text="Selected")
                ).to_have_count(selected_count + 1)
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Select children")
            # Test-only family financial shapes are validated, never stored.
            preview_result = page.get_by_role("status", name="Fictional questionnaire result")
            preview_button = page.get_by_role("button", name="Validate fictional questionnaire")
            preview_button.click()
            expect(preview_result).to_have_text(
                "Fictional income, assets and liabilities validated; no answers saved. Questionnaire incomplete."
            )
            page.get_by_label("Example scenario").select_option("fictional_moderate")
            expect(preview_result).to_be_empty()
            preview_button.click()
            expect(preview_result).to_contain_text("no answers saved")
            # Real local AES-GCM storage of a server-owned fictional PDF,
            # scoped to the family draft; never a user-provided document.
            add_document = page.get_by_role("button", name="Add fictional sample PDF")
            read_document = page.get_by_role("button", name="Read encrypted sample PDF")
            remove_document = page.get_by_role("button", name="Delete fictional sample PDF")
            document_result = page.get_by_role("status", name="Fictional document result")
            expect(add_document).to_be_enabled()
            expect(read_document).to_be_disabled()
            add_document.click()
            expect(document_result).to_contain_text(
                "Encrypted fictional sample created and independently verified."
            )
            expect(read_document).to_be_enabled()
            read_document.click()
            expect(document_result).to_contain_text("Encrypted fictional sample read and verified.")
            page.screenshot(path=str(output / "fictional-encrypted-document.png"), full_page=True)
            remove_document.click()
            expect(document_result).to_contain_text("Fictional encrypted sample deleted")
            expect(read_document).to_be_disabled()
            expect(add_document).to_be_enabled()
            # Wait for the new session, not stale text from the previous persona.
            page.get_by_role("button", name="Family applicant Bennett Family").click()
            expect(page.locator("#family")).to_be_visible()
            expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
            expect(page.locator("#draft-status")).to_have_text("DRAFT")
            expect(page.locator("#children button").filter(has_text="Selected")).to_have_count(2)
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Select children")
            expect(page.locator("#family-verification")).not_to_have_attribute("open", "")
            open_verification("#family-verification")
            open_verification("#presenter-activity")
            page.get_by_role("button", name="Verify Covenant Christian Academy access is denied").click()
            expect(page.locator("#events")).to_contain_text("PASS: School B family draft denied (404)")
            page.get_by_role("button", name="Verify CSRF protection").click()
            expect(page.locator("#events")).to_contain_text("PASS: Missing CSRF header rejected (403)")
            page.locator("#synthetic-attestation").check()
            receipt_button = page.get_by_role("button", name="Record fictional receipt")
            receipt_status = page.locator("#synthetic-family-result")
            def phantom_receipt(route):
                if route.request.method == "POST":
                    route.fulfill(status=200, content_type="application/json", body=(
                        '{"application_id":"00000000-0000-4000-8000-000000000001",'
                        '"receipt_id":"00000000-0000-4000-8000-000000000002",'
                        '"consent_version":"synthetic-demo-v1","status":"SYNTHETIC_RECEIPT"}'
                    ))
                else:
                    route.continue_()
            page.route("**/synthetic/receipt/", phantom_receipt)
            receipt_button.click()
            expect(receipt_status).to_contain_text("Receipt verification required")
            expect(receipt_button).to_be_disabled()
            page.unroute("**/synthetic/receipt/", phantom_receipt)
            page.get_by_role("button", name="Refresh household").click()
            expect(receipt_button).to_be_enabled()
            def ambiguous_receipt(route):
                if route.request.method == "POST":
                    route.fulfill(status=503, content_type="application/json",
                                  body='{"detail":"Unavailable."}')
                else:
                    route.continue_()
            page.route("**/synthetic/receipt/", ambiguous_receipt)
            receipt_button.click()
            expect(receipt_status).to_contain_text("Receipt verification required")
            expect(receipt_button).to_be_disabled()
            page.unroute("**/synthetic/receipt/", ambiguous_receipt)
            page.get_by_role("button", name="Refresh household").click()
            expect(receipt_button).to_be_enabled()
            receipt_button.click()
            expect(receipt_status).to_contain_text(
                "Fictional receipt independently verified"
            )
            expect(receipt_button).to_be_disabled()
            expect(page.locator('.step[aria-current="step"]')).to_contain_text(
                "Fictional receipt"
            )
            page.wait_for_timeout(900)  # readable owner-preview pacing
            page.screenshot(path=str(output / "family-journey.png"), full_page=True)

            # Exercise PR #84's actual read-only workload API from Chromium.
            # Browser fetch preserves the current persona's session cookies.
            config = page.evaluate("""async () => {
                const response = await fetch("/local-demo/config/", {credentials: "same-origin"});
                if (!response.ok) throw new Error("Synthetic config unavailable");
                return response.json();
            }""")
            school_a, school_b = config["school_a"], config["school_b"]
            def workload(school):
                url = (
                    f"/api/v1/schools/{school['id']}/academic-years/"
                    f"{school['year_id']}/aid-applications/draft-workload/"
                )
                return page.evaluate("""async url => {
                    const response = await fetch(url, {credentials: "same-origin"});
                    return {
                        status: response.status,
                        cacheControl: response.headers.get("Cache-Control") || "",
                        data: await response.json()
                    };
                }""", url)

            family_workload = workload(school_a)
            assert family_workload["status"] == 404, "Family must not see staff workload"
            assert family_workload["data"] == {"detail": "Not found."}
            assert summary_status(director_url) == 404, "Family saw a director report"
            assert summary_status(operations_url) == 403, "Family saw an operator report"

            page.get_by_role("button", name="Providence Christian Academy Financial aid director").click()
            expect(page.locator("#application-count")).to_have_text("1")
            school_a_workload = workload(school_a)
            assert school_a_workload["status"] == 200, "Authorized director workload denied"
            assert school_a_workload["data"] == {
                "school_id": school_a["id"],
                "academic_year_id": school_a["year_id"],
                "draft_application_records": 1,
                "distinct_draft_households": 1,
                "selected_household_student_links": 2,
                "application_unit": "household_application_not_student",
                "selection_unit": "household_student_link_not_distinct_student",
                "financial_submissions_or_awards_included": False,
            }, "Director workload count/units differ from saved synthetic drafts"
            assert "no-store" in school_a_workload["cacheControl"].lower()
            assert workload(school_b)["status"] == 404, "Director A saw School B workload"
            print("CHROMIUM WORKLOAD A: family denied, director scoped, count 1/1/2, cross-school denied", flush=True)
            assert summary_status(operations_url) == 403, "Director saw an operator report"
            verify_director_report(
                "Providence Christian Academy", ("1", "1", "2", "1", "0", "$0.00"),
                "director-workload-before-offer.png",
            )

            # Returning to the walkthrough clears browser state, not the
            # authenticated server session. A failed logout must not permit
            # another login or expose any stale persona panel.
            assert summary_status(director_url) == 200
            login_posts = []
            def observe_login(route):
                if route.request.method == "POST":
                    login_posts.append(True)
                route.continue_()

            def unavailable_logout(route):
                route.fulfill(status=503, content_type="application/json",
                              body='{"detail":"Unavailable."}')

            page.route("**/test-auth/login/", observe_login)
            page.route("**/test-auth/logout/", unavailable_logout)
            page.get_by_role("button", name="Providence Christian Academy Financial aid director").click()
            expect(page.locator("#authstatus")).to_have_text("Session not verified")
            expect(page.locator("#director")).to_be_hidden()
            expect(page.locator("#family")).to_be_hidden()
            expect(page.locator("#operator")).to_be_hidden()
            assert not login_posts, "Sign-in attempted despite unverified logout"
            page.unroute("**/test-auth/logout/", unavailable_logout)
            page.unroute("**/test-auth/login/", observe_login)
            page.get_by_role("button", name="Providence Christian Academy Financial aid director").click()
            expect(page.locator("#application-count")).to_have_text("1")
            page.get_by_role("button", name="View selected children").click()
            expect(page.locator("#case-detail")).to_contain_text("selected children: 2")
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Director review")
            assessment_button = page.get_by_role("button", name="Preview fictional assessment")
            assessment_result = page.get_by_role("status", name="Fictional assessment result")
            assessment_buckets = page.get_by_role("list", name="Fictional bucket recommendations")

            def missing_assessment_total(route):
                response = route.fetch()
                assert response.ok, "Expected a valid assessment before altering the response"
                payload = response.json()
                del payload["total_recommendation_cents"]
                route.fulfill(response=response, json=payload)

            assessment_path = "**/synthetic/assessment/*/"
            page.route(assessment_path, missing_assessment_total)
            assessment_button.click()
            expect(assessment_result).to_have_text("Fictional assessment unavailable.")
            expect(assessment_buckets).to_be_hidden()
            page.unroute(assessment_path, missing_assessment_total)
            assessment_button.click()
            expect(assessment_result).to_contain_text("Fictional preview total: $92.00")
            expect(assessment_buckets).to_contain_text("hardship: $50.00 (test cap applied)")
            page.get_by_label("Fictional scenario").select_option("fictional_moderate")
            expect(assessment_result).to_be_empty()
            assessment_button.click()
            expect(assessment_result).to_contain_text("Fictional preview total: $159.67")
            offer_button = page.get_by_role("button", name="Record fictional $250 need offer")
            def phantom_offer(route):
                if route.request.method == "POST":
                    route.fulfill(status=200, content_type="application/json", body=(
                        '{"application_id":"00000000-0000-4000-8000-000000000001",'
                        '"student_id":"00000000-0000-4000-8000-000000000002",'
                        '"bucket":"need","amount_cents":25000,"status":"SYNTHETIC_OFFERED"}'
                    ))
                else:
                    route.continue_()
            page.route("**/synthetic/offers/*/", phantom_offer)
            offer_button.click()
            expect(page.locator("#case-detail")).to_contain_text(
                "Offer verification required"
            )
            expect(offer_button).to_be_disabled()
            page.unroute("**/synthetic/offers/*/", phantom_offer)
            page.get_by_role("button", name="View selected children").click()
            offer_button = page.get_by_role("button", name="Record fictional $250 need offer")
            expect(offer_button).to_be_enabled()
            def ambiguous_offer(route):
                if route.request.method == "POST":
                    route.fulfill(status=503, content_type="application/json",
                                  body='{"detail":"Unavailable."}')
                else:
                    route.continue_()
            page.route("**/synthetic/offers/*/", ambiguous_offer)
            offer_button.click()
            expect(page.locator("#case-detail")).to_contain_text("Offer verification required")
            expect(offer_button).to_be_disabled()
            page.unroute("**/synthetic/offers/*/", ambiguous_offer)
            page.get_by_role("button", name="View selected children").click()
            offer_button = page.get_by_role("button", name="Record fictional $250 need offer")
            expect(offer_button).to_be_enabled()
            offer_button.click()
            expect(page.locator("#case-detail")).to_contain_text(
                "Fictional $250 need offer independently verified"
            )
            expect(page.locator('.step[aria-current="step"]')).to_contain_text(
                "Fictional $250 offer"
            )
            page.wait_for_timeout(900)  # readable owner-preview pacing
            open_verification("#director-verification")
            page.get_by_role("button", name="Verify other school is denied").click()
            expect(page.locator("#events")).to_contain_text(
                "PASS: Another school's director inventory denied (404)"
            )
            page.screenshot(path=str(output / "director-journey.png"), full_page=True)
            verify_director_report(
                "Providence Christian Academy", ("1", "1", "2", "1", "1", "$250.00"),
                "director-workload-after-offer.png",
            )
            page.get_by_role("button", name="Family applicant Bennett Family").click()
            expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
            page.get_by_role("button", name="Read fictional offered aid").click()
            offer_status = page.get_by_role("status", name="Fictional offered aid result")
            expect(offer_status).to_contain_text(
                "Fictional offered aid: $250.00 need"
            )
            expect(offer_status).to_contain_text(
                "not a payment or binding award"
            )
            expect(page.locator('.step[aria-current="step"]')).to_contain_text(
                "Fictional $250 offer"
            )
            page.wait_for_timeout(900)  # readable owner-preview pacing
            page.screenshot(path=str(output / "family-offer-readback.png"), full_page=True)

            page.get_by_role("button", name="Covenant Christian Academy Financial aid director").click()
            expect(page.locator("#application-count")).to_have_text("0")
            expect(page.locator("#synthetic-offer-result")).to_be_empty()
            school_b_workload = workload(school_b)
            assert school_b_workload["status"] == 200, "School B director workload denied"
            assert school_b_workload["data"]["draft_application_records"] == 0
            assert school_b_workload["data"]["distinct_draft_households"] == 0
            assert school_b_workload["data"]["selected_household_student_links"] == 0
            assert school_b_workload["data"]["financial_submissions_or_awards_included"] is False
            assert workload(school_a)["status"] == 404, "Director B saw School A workload"
            print("CHROMIUM WORKLOAD B: empty school 0/0/0, cross-school denied", flush=True)
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Director review")
            open_verification("#director-verification")
            page.get_by_role("button", name="Verify other school is denied").click()
            expect(page.locator("#events")).to_contain_text(
                "PASS: Another school's director inventory denied (404)"
            )
            page.screenshot(path=str(output / "other-school-journey.png"), full_page=True)
            verify_director_report(
                "Covenant Christian Academy", ("0", "0", "0", "0", "0", "$0.00"),
                "director-workload-school-b.png",
            )
            page.get_by_role("button", name="Arete platform operator School operations").click()
            expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
            expect(page.locator("#operator")).to_be_visible()
            expect(page.get_by_role("link", name="Open family financial workspace")).not_to_be_visible()
            expect(page.get_by_role("link", name="Open director financial workspace")).not_to_be_visible()
            assert summary_status(director_url) == 404, "Operator saw a school director report"
            page.locator("#operator-summary-link").click()
            expect(page.get_by_role("heading", name="School readiness overview")).to_be_visible()
            expect(page.locator('table[aria-label="Saved synthetic school inventory"] tbody tr')).to_have_count(2)
            expect(page.get_by_text("Not a provisioning system.")).to_be_visible()
            expect(page.get_by_text("Providence Christian Academy")).to_be_visible()
            expect(page.get_by_text("Covenant Christian Academy")).to_be_visible()
            inventory = page.get_by_role("table", name="Saved synthetic school inventory")
            for school_name in ("Providence Christian Academy", "Covenant Christian Academy"):
                row = inventory.get_by_role("row").filter(has_text=school_name)
                expect(row.get_by_role("cell", name="2026-27", exact=True)).to_be_visible()
                expect(row.get_by_role("cell", name="Fictional seed only", exact=True)).to_be_visible()
                expect(row.get_by_role("cell", name="Not configured", exact=True)).to_be_visible()
            expect(page.get_by_role("heading", name="School preparation status")).to_be_visible()
            expect(page.get_by_text("No preparation receipts have been recorded.")).to_be_visible()
            preparation = page.get_by_role("table", name="Saved fictional preparation status")
            expect(preparation.locator("tbody tr")).to_have_count(5)
            expect(preparation.locator("tbody td")).to_have_text(["0"] * 5)
            page.screenshot(path=str(output / "platform-operations-preview.png"), full_page=True)
            print("CHROMIUM OPERATIONS: two saved fictional schools; no receipts or provisioning", flush=True)
            page.get_by_role("link", name="Return to the fictional walkthrough").click()
            pending_receipts = []
            receipt_readback = "**/synthetic/receipt/read/"

            def hold_receipt(route):
                pending_receipts.append(route)

            page.route(receipt_readback, hold_receipt)
            with page.expect_request(receipt_readback):
                page.get_by_role("button", name="Family applicant Bennett Family").click()
                expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
            page.get_by_role("button", name="Read fictional offered aid").click()
            saved_offer = page.get_by_text("Fictional offered aid: $250.00 need")
            expect(saved_offer).to_be_visible()
            assert len(pending_receipts) == 1, "Expected one pending receipt readback"
            pending_receipts.pop().continue_()
            page.unroute(receipt_readback, hold_receipt)
            expect(page.locator("#synthetic-family-result")).to_have_text(
                "Fictional receipt independently verified. Application remains DRAFT."
            )
            expect(saved_offer).to_be_visible()
            expect(page.locator('.step[aria-current="step"]')).to_contain_text("Fictional $250 offer")
            print("CHROMIUM NAVIGATION: failed logout denies sign-in; dashboard and operator return verified", flush=True)
            context.close()
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    verify_customer_workspace(sync_playwright, expect, output, runner)
    print("Browser demo passed. Synthetic-only screenshots and video:", output)


if __name__ == "__main__":
    main()
