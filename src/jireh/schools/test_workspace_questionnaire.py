"""Acceptance for household-scoped fictional questionnaire contributors."""
import json
import secrets
from datetime import date
from urllib.parse import urlencode
from uuid import uuid5

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from jireh.financial_aid.models import SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent
from jireh.financial_aid.services import get_or_create_annual_draft
from jireh.financial_aid.synthetic_questionnaire_storage import (
    _aad, read_fictional_questionnaire,
)
from .demo_seed import DEMO_SCHOOL_B_CODE, seed_synthetic_browser_demo
from .grant_admin import revoke_household_access
from .models import AcademicYear, Household, HouseholdAccess, School, Student
from .services import link_student_to_household


_KEY = secrets.token_bytes(32)


@override_settings(
    ROOT_URLCONF="jireh.schools.customer_workspace_urls",
    JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=_KEY,
    TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True}],
)
class WorkspaceQuestionnaireContributorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        fixture = seed_synthetic_browser_demo()
        cls.parent = fixture["parent"]
        cls.director = fixture["director_a"]
        cls.other_parent = get_user_model().objects.create_user(username="fictional-questionnaire-other-parent")
        other = Household.objects.create(school=fixture["school_a"], name="Separate fictional household")
        HouseholdAccess.objects.create(household=other, user=cls.other_parent)
        cls.ids = dict(school_id=fixture["school_a"].pk, household_id=fixture["household_a"].pk,
                       academic_year_id=fixture["year_a"].pk)
        cls.other_ids = dict(cls.ids, household_id=other.pk)
        cls.child = Student.objects.get(school_id=cls.ids["school_id"], first_name="Jordan")
        link_student_to_household(school_id=cls.other_ids["school_id"], household_id=other.pk,
                                  student_id=cls.child.pk)
        cls.draft = get_or_create_annual_draft(user=cls.parent, **cls.ids)
        get_or_create_annual_draft(user=cls.other_parent, **cls.other_ids)

    def setUp(self):
        self.url = reverse("jireh_workspace_questionnaire", kwargs=self.ids)
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.parent)

    def _form(self, page, section="income", index=0):
        group = next(group for group in page.context["questionnaire_groups"]
                     if group["section"] == section)
        return group["formset"].forms[index]

    def _choices(self, page, section="income"):
        fields = self._form(page, section).fields
        self.assertIn("member", fields)
        return [value for value, _ in fields["member"].choices]

    def _post(self, member, revision=0, previous_rows=0, *, csrf=True, balances=False, school_fields=None):
        payload = {"revision": revision}
        for section in ("income", "assets", "liabilities", "expenses"):
            payload[f"{section}-TOTAL_FORMS"] = int(section == "income")
            payload[f"{section}-INITIAL_FORMS"] = previous_rows if section == "income" else 0
        payload.update({
            "income-0-category": "EMPLOYMENT", "income-0-value": "765.43",
            "income-0-period_start": "2026-01-01", "income-0-period_end": "2026-12-31",
            "income-0-member": member,
        })
        if balances:
            for section, category in (("assets", "CASH"), ("liabilities", "MORTGAGE")):
                payload.update({
                    f"{section}-TOTAL_FORMS": 1,
                    f"{section}-0-category": category,
                    f"{section}-0-value": "50.00",
                    f"{section}-0-as_of_date": "2026-06-30",
                    f"{section}-0-member": member,
                })
        if school_fields:
            payload.update(school_fields)
        headers = {"HTTP_ORIGIN": "https://testserver"}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.client.cookies["csrftoken"].value
        return self.client.post(self.url, urlencode(payload, doseq=True),
                                content_type="application/x-www-form-urlencoded", secure=True, **headers)

    def _read(self):
        return read_fictional_questionnaire(user=self.parent, **self.ids, key=_KEY)

    @override_settings(JIREH_DETAILED_PROFILE_REHEARSAL=True)
    def test_new_draft_can_save_only_detailed_answers_without_legacy_rows(self):
        page = self.client.get(self.url, secure=True)
        self.assertEqual(page.context["profile_default_mode"], "detailed")
        payload = {"revision": 0}
        for group in page.context["questionnaire_groups"]:
            prefix = group["section"]
            payload[f"{prefix}-TOTAL_FORMS"] = 0
            payload[f"{prefix}-INITIAL_FORMS"] = 0
        for group in page.context["profile_groups"]:
            if "form" in group:
                payload.update({field.html_name: "" for field in group["form"]})
            else:
                prefix = group["prefix"]
                payload[f"{prefix}-TOTAL_FORMS"] = 0
                payload[f"{prefix}-INITIAL_FORMS"] = 0
        payload.update({"profile_housing-tenure": "RENT", "profile_housing-rent_monthly": "1750",
                        "profile_housing-residential_zip5": "01001",
                        "profile_income-wages": "40000", "profile_income-complete": "YES",
                        "profile_circumstances-has_vehicles": "NO",
                        "profile_circumstances-sources_distinct": "YES"})
        headers = {"HTTP_ORIGIN": "https://testserver",
                   "HTTP_X_CSRFTOKEN": self.client.cookies["csrftoken"].value}

        def post(values):
            return self.client.post(self.url, urlencode(values, doseq=True),
                                    content_type="application/x-www-form-urlencoded", secure=True, **headers)

        for bad_step in ("https://example.invalid/", "../", "income"):
            self.assertEqual(post({**payload, "resume_step": bad_step}).status_code, 400)
        self.assertEqual(self._read()[0], 0)
        for invalid_zip in ("1001", "01001-1234", "٠١٠٠١", " 01001"):
            self.assertEqual(post({**payload, "profile_housing-residential_zip5": invalid_zip}).status_code, 400)
            self.assertEqual(self._read()[0], 0)
        response = post({**payload, "resume_step": "profile_income"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.url + "#questionnaire-resume-profile_income")
        revision, answers = self._read()
        self.assertEqual(revision, 1)
        self.assertEqual(set(answers), {"financial_profile"})
        profile = answers["financial_profile"]
        self.assertEqual(profile["housing"]["rent_monthly"], 175000)
        self.assertEqual(profile["housing"]["residential_zip5"], "01001")
        resumed = self.client.get(self.url, secure=True)
        self.assertContains(resumed, 'value="01001"')
        self.assertEqual(profile["income"]["wages"], 4000000)
        self.assertEqual(profile["income"]["complete"], "YES")
        self.assertNotIn("business", profile["income"])
        self.assertEqual(post(payload).status_code, 409)
        invalid = {**payload, "revision": 1}
        del invalid["profile_housing-rent_monthly"]
        self.assertEqual(post(invalid).status_code, 400)
        self.assertEqual(self._read(), (revision, answers))
        with override_settings(JIREH_DETAILED_PROFILE_REHEARSAL=False):
            self.assertEqual(post({**payload, "revision": 1}).status_code, 400)
        self.assertEqual(self._read(), (revision, answers))

    def test_existing_contributor_reads_back_and_can_be_corrected(self):
        legacy = str(uuid5(self.draft.pk, "fictional-contributor-v1"))
        # Reproduce the pre-binding encrypted format, rather than using the
        # current writer (which must bind new snapshots to their exact policy).
        answers = {"income": [{"category": "EMPLOYMENT", "amount": 12345,
                               "period_start": "2026-01-01", "period_end": "2026-12-31",
                               "contributor_id": legacy}]}
        nonce = secrets.token_bytes(12)
        ciphertext = nonce + AESGCM(_KEY).encrypt(
            nonce, json.dumps(answers).encode("utf-8"), _aad(self.draft, 1))
        row = SyntheticQuestionnaireDraft.objects.create(
            application=self.draft, revision=1, ciphertext=ciphertext)
        SyntheticQuestionnaireEvent.objects.create(
            questionnaire=row, actor_user=self.parent, revision=1)
        page = self.client.get(self.url, secure=True)
        self.assertContains(page, "Saved revision: 1")
        primary, secondary = self._choices(page)
        self.assertEqual(primary, legacy)
        self.assertEqual(self._form(page)["member"].value(), primary)
        self.assertEqual(self._choices(page, "assets"), [primary, secondary])
        self.assertEqual(self._choices(page, "liabilities"), [primary, secondary])
        self.assertNotIn("member", self._form(page, "expenses").fields)
        self.assertEqual(self._post(secondary, revision=1, previous_rows=1, balances=True).status_code, 302)
        page = self.client.get(self.url, secure=True)
        for section in ("income", "assets", "liabilities"):
            self.assertEqual(self._form(page, section)["member"].value(), secondary)
        revision, saved = self._read()
        self.assertEqual((revision, saved["income"][0]["contributor_id"]), (2, secondary))
        self.assertEqual(saved["assets"][0]["owner_member_id"], secondary)
        self.assertEqual(saved["liabilities"][0]["responsible_member_id"], secondary)
        self.assertEqual(self._post(primary, revision=1, previous_rows=1).status_code, 409)
        self.assertEqual(self._read(), (revision, saved))
        self.assertNotIn(secondary.encode(), bytes(SyntheticQuestionnaireDraft.objects.get().ciphertext))
        self.assertEqual(list(SyntheticQuestionnaireEvent.objects.order_by("revision")
                              .values_list("revision", flat=True)), [1, 2])

    def test_shared_student_confers_no_page_or_contributor_access(self):
        page = self.client.get(self.url, secure=True)
        own = self._choices(page)
        other_url = reverse("jireh_workspace_questionnaire", kwargs=self.other_ids)
        self.assertEqual(self.client.get(other_url, secure=True).status_code, 404)
        other_client = Client()
        other_client.force_login(self.other_parent)
        other_choices = self._choices(other_client.get(other_url, secure=True))
        self.assertFalse(set(own) & set(other_choices))
        for member in (other_choices[0], str(self.child.pk), "", "forged"):
            with self.subTest(member=member):
                self.assertContains(self._post(member), "Correct the highlighted fictional rows.", status_code=400)
        self.assertEqual(self._read(), (0, {}))
        self.assertFalse(SyntheticQuestionnaireEvent.objects.exists())

    def test_unreferenced_balance_dates_remain_editable_outside_reporting_year(self):
        member = self._choices(self.client.get(self.url, secure=True))[0]
        dates = {"assets-0-as_of_date": "2025-12-31", "liabilities-0-as_of_date": "2024-12-31"}
        self.assertEqual(self._post(member, balances=True, school_fields=dates).status_code, 302)
        self.assertEqual(self._post(member, revision=1, previous_rows=1, balances=True,
                                    school_fields=dates | {"assets-INITIAL_FORMS": 1,
                                                          "liabilities-INITIAL_FORMS": 1}).status_code, 302)
        revision, answers = self._read()
        self.assertEqual(revision, 2)
        self.assertEqual(answers["assets"][0]["as_of_date"], "2025-12-31")
        self.assertEqual(answers["liabilities"][0]["as_of_date"], "2024-12-31")

    def test_csrf_and_revoked_grant_deny_contributor_writes(self):
        secondary = self._choices(self.client.get(self.url, secure=True))[1]
        self.assertEqual(self._post(secondary, csrf=False).status_code, 403)
        revoke_household_access(actor=self.director, school_id=self.ids["school_id"],
                                household_id=self.ids["household_id"], subject_user_id=self.parent.pk)
        self.assertEqual(self.client.get(self.url, secure=True).status_code, 404)
        self.assertEqual(self._post(secondary).status_code, 404)
        self.assertFalse(SyntheticQuestionnaireDraft.objects.exists())

    def test_optional_school_questions_save_typed_values_and_reject_untrusted_input(self):
        page = self.client.get(self.url, secure=True)
        self.assertContains(page, "Include the example checklist?")
        self.assertContains(page, "Worksheet C")
        primary = self._choices(page)[0]
        fields = {
            "school-question-example-checklist": "no",
            "school-question-example-checklist-version": "v1",
            "school-question-example-worksheet": "Worksheet C",
            "school-question-example-worksheet-version": "v2",
        }
        for invalid in (
            {"school-question-example-checklist": ["yes", "no"]},
            {"school-question-example-worksheet-version": "v1"},
            {"school-question-example-worksheet-version": " v2 "},
            {"school-question-unknown": "untrusted"},
            {"school-definition-id": "untrusted"},
            {"school_questions": "untrusted"},
            {"school-question-example-worksheet": "Worksheet A"},
            {"revision": ["4", "0"]},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self._post(primary, school_fields=fields | invalid).status_code, 400)
        self.assertEqual(self._read(), (0, {}))
        self.assertEqual(self._post(primary, school_fields=fields).status_code, 302)
        revision, saved = self._read()
        self.assertEqual(revision, 1)
        self.assertEqual([row["answer"] for row in saved["school_questions"]], [False, "Worksheet C"])
        self.assertNotIn(b"Worksheet C", bytes(SyntheticQuestionnaireDraft.objects.get().ciphertext))
        self.assertEqual(self._post(primary, school_fields=fields | {
            "school-question-example-checklist": "yes",
        }).status_code, 409)
        self.assertEqual(self._read(), (revision, saved))
        self.assertEqual(self._post(primary, revision=1, previous_rows=1).status_code, 302)
        self.assertEqual(self._read()[1]["school_questions"], saved["school_questions"])
        other = Client()
        other.force_login(self.other_parent)
        other_url = reverse("jireh_workspace_questionnaire", kwargs=self.ids)
        self.assertEqual(other.get(other_url, secure=True).status_code, 404)

    def test_authorized_other_school_and_year_cannot_post_the_demo_questions(self):
        year = AcademicYear.objects.create(
            school_id=self.ids["school_id"], name="2027-28",
            start_date=date(2027, 8, 1), end_date=date(2028, 6, 30),
        )
        school = School.objects.get(code=DEMO_SCHOOL_B_CODE)
        household = Household.objects.get(school=school)
        HouseholdAccess.objects.create(household=household, user=self.parent)
        scopes = (
            dict(self.ids, academic_year_id=year.pk),
            dict(school_id=school.pk, household_id=household.pk,
                 academic_year_id=AcademicYear.objects.get(school=school).pk),
        )
        for scope in scopes:
            with self.subTest(scope=scope):
                get_or_create_annual_draft(user=self.parent, **scope)
                self.url = reverse("jireh_workspace_questionnaire", kwargs=scope)
                page = self.client.get(self.url, secure=True)
                self.assertNotContains(page, "Include the example checklist?", status_code=200)
                self.assertEqual(self._post(self._choices(page)[0], school_fields={
                    "school-question-example-checklist": "yes",
                    "school-question-example-checklist-version": "v1",
                }).status_code, 400)
        self.assertFalse(SyntheticQuestionnaireDraft.objects.exists())

    @override_settings(ROOT_URLCONF="jireh.runtime.customer_financial_portal_urls")
    def test_submitted_detailed_readback_preserves_reported_values_on_each_review_surface(self):
        from django.template.loader import render_to_string
        from jireh.financial_aid.detailed_financial_profile import PROFILE_VERSION
        from .workspace_amendments import _proposal_sections

        # Readback uses saved evidence only: do not resolve new financial values,
        # infer missing expenses as zero, or multiply a monthly rent by twelve.
        answers = {"financial_profile": {
            "version": PROFILE_VERSION, "reporting_year": 2026,
            "housing": {"tenure": "RENT", "rent_monthly": 175000},
            "income": {"wages": 4000000, "interest_dividends": 0},
            "expenses": {"medical": 12345},
        }}
        sections = _proposal_sections(answers, self.draft)
        context = {"submitted": True, "household": self.draft.household,
                   "year": self.draft.academic_year, "school": self.draft.school,
                   "application_id": self.draft.pk}
        cases = (
            {"mode": "questionnaire", "submitted_sections": sections},
            {"mode": "review", "review": {"sections": sections}},
            {"mode": "amendment_proposal", "proposal_sections": sections},
            {"mode": "amendment_request", "request_sections": sections},
        )
        for case in cases:
            with self.subTest(mode=case["mode"]):
                rendered = render_to_string("jireh/customer_workspace.html", context | case)
                for expected in ("Monthly rent (USD)", "$1,750.00", "$40,000.00",
                                 "$0.00", "$123.45"):
                    self.assertIn(expected, rendered)
                self.assertNotIn("$21,000.00", rendered)
                self.assertNotIn("No saved rows.", rendered)
        self.assertEqual(_proposal_sections({}, self.draft),
                         [{"name": section, "rows": []}
                          for section in ("Income", "Assets", "Liabilities", "Expenses")])

