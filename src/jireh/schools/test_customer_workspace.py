"""HTTPS-mode HTTP acceptance for the generic workspace; never a live service."""
import json
import secrets
from urllib.parse import urlencode
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from jireh.financial_aid.models import (
    AidApplication, AidApplicationStudent, AidAuditEvent, SyntheticQuestionnaireDraft,
    SyntheticQuestionnaireEvent, SyntheticAidOffer, SyntheticAidSubmission,
)
from jireh.financial_aid.synthetic_submission import record_synthetic_demo_submission
from jireh.schools.demo_seed import DEMO_PASSWORD, seed_synthetic_browser_demo
from jireh.schools.grant_admin import revoke_household_access
from jireh.schools.models import Household, HouseholdAccess, Student
from jireh.schools.services import link_student_to_household


@override_settings(
    ROOT_URLCONF="jireh.schools.customer_workspace_urls",
    JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_KEY=secrets.token_bytes(32),
    TEMPLATES=[{
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [], "APP_DIRS": True, "OPTIONS": {},
    }],
)
class CustomerWorkspaceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.fixture = seed_synthetic_browser_demo()
        cls.separate = Household.objects.create(
            school=cls.fixture["school_a"], name="Separate household",
        )
        cls.other_parent = get_user_model().objects.create_user(username="other-parent")
        HouseholdAccess.objects.create(household=cls.separate, user=cls.other_parent)
        cls.child = Student.objects.get(
            school=cls.fixture["school_a"], first_name="Jordan",
        )
        link_student_to_household(
            school_id=cls.child.school_id, household_id=cls.separate.pk,
            student_id=cls.child.pk,
        )
        cls.scope = (
            cls.fixture["school_a"].pk, cls.fixture["household_a"].pk,
            cls.fixture["year_a"].pk,
        )

    def _client(self, key):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.fixture[key])
        return client

    def _get(self, client, name, *args):
        return client.get(reverse(name, args=args), secure=True)

    def _post(self, client, name, *args, csrf=True):
        headers = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value} if csrf else {}
        return client.post(reverse(name, args=args), secure=True,
                           HTTP_REFERER="https://testserver/workspace/", **headers)

    def test_generic_login_logout_and_private_headers(self):
        client = Client(enforce_csrf_checks=True)
        page = self._get(client, "jireh_workspace")
        self.assertContains(page, "Sign in")
        self.assertContains(page, "Sample data — fictional records only.")
        self.assertContains(page, "This is not a live customer service.")
        self.assertNotContains(page, "Estrella")
        self.assertNotContains(page, "Return to presenter guide")
        self.assertNotContains(page, DEMO_PASSWORD)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'none'", page["Content-Security-Policy"])
        login = reverse("jireh_workspace_login")
        response = client.post(
            login, data=json.dumps({
                "username": self.fixture["parent"].username,
                "password": DEMO_PASSWORD,
            }), content_type="application/json", secure=True,
            HTTP_REFERER="https://testserver/workspace/",
            HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(self._get(client, "jireh_workspace"), "Bennett Family")
        self.assertEqual(self._post(client, "jireh_workspace_logout").status_code, 200)
        self.assertEqual(self._get(client, "jireh_workspace_family", *self.scope).status_code, 403)

    def test_family_draft_and_director_readback(self):
        family = self._client("parent")
        page = self._get(family, "jireh_workspace_family", *self.scope)
        self.assertContains(page, "No draft exists")
        self.assertContains(page, 'aria-label="Family application sections"')
        self.assertNotContains(page, 'href="#family-finance-panel">Financial information</a>')
        self.assertNotContains(page, 'href="#family-documents-panel">Documents</a>')
        self.assertNotContains(page, 'href="#family-review-panel">Review and consent</a>')
        self.assertContains(page, 'href="#application-status-panel">Get started</a>')
        self.assertContains(page, "Sample data — fictional records only.")
        self.assertContains(page, "Real financial data, documents, final submission, binding awards and payments are prohibited.")
        self.assertNotContains(page, "Estrella")
        self.assertEqual(AidApplication.objects.count(), 0)
        self.assertEqual(self._post(family, "jireh_workspace_draft", *self.scope,
                                    csrf=False).status_code, 403)
        draft = self._post(family, "jireh_workspace_draft", *self.scope)
        self.assertEqual(draft.status_code, 200)
        self.assertEqual(self._post(family, "jireh_workspace_draft", *self.scope).json(),
                         draft.json())
        self.assertEqual(AidApplication.objects.count(), 1)
        saved = self._get(family, "jireh_workspace_family", *self.scope)
        self.assertContains(saved, 'href="#children-included">Go to student selection</a>')
        self.assertContains(saved, 'href="#family-finance-panel">Financial information</a>')
        self.assertContains(saved, 'href="#family-documents-panel">Documents</a>')
        with self.settings(JIREH_SYNTHETIC_DOCUMENTS_ONLY=False,
                           JIREH_SYNTHETIC_APPLICATION_REVIEW=False):
            restricted = self._get(family, "jireh_workspace_family", *self.scope)
            self.assertNotContains(restricted, 'href="#family-documents-panel">Documents</a>')
            self.assertNotContains(restricted, 'href="#family-review-panel">Review and consent</a>')
        for child in Student.objects.filter(school_id=self.scope[0]):
            self.assertEqual(self._post(
                family, "jireh_workspace_select", *self.scope, child.pk,
            ).status_code, 200)
        self.assertContains(self._get(family, "jireh_workspace_family", *self.scope),
                            "2 selected")
        self.assertEqual(AidApplicationStudent.objects.count(), 2)
        director = self._client("director_a")
        page = self._get(director, "jireh_workspace_director", self.scope[0], self.scope[2])
        self.assertContains(page, draft.json()["id"])
        self.assertContains(page, 'id="child-total">2</strong>')
        self.assertContains(page, 'aria-label="Director dashboard sections"')
        self.assertContains(page, 'href="?status=DRAFT#application-records-heading"')
        self.assertContains(page, 'href="?status=SUBMITTED#application-records-heading"')
        self.assertNotContains(page, "Bennett Family")
        case = self._get(director, "jireh_workspace_case",
                         self.scope[0], self.scope[2], draft.json()["id"])
        self.assertContains(case, 'id="case-child-count">2</strong>')
        self.assertContains(case, 'aria-label="Application review sections"')
        self.assertContains(case, 'href="#director-case-overview">Case overview</a>')
        self.assertLess(page.content.index(b'id="director-draft-activity"'),
                        page.content.index(b'id="application-records-heading"'))
        self.assertLess(case.content.index(b'id="director-case-overview"'),
                        case.content.index(b'aria-label="Application review sections"'))

    def test_director_case_navigation_and_filter_readback(self):
        for number in range(101):
            household = Household.objects.create(school_id=self.scope[0], name=f"Page household {number}")
            AidApplication.objects.create(school_id=self.scope[0], academic_year_id=self.scope[2],
                                          household=household, created_by=self.fixture["parent"])
        director = self._client("director_a")
        url = reverse("jireh_workspace_director", args=(self.scope[0], self.scope[2]))
        page = director.get(url, secure=True)
        self.assertContains(page, "Page 1 of 2")
        self.assertContains(page, "Next page")
        last = AidApplication.objects.for_school(self.scope[0]).order_by("created_at", "pk").last()
        self.assertNotContains(page, str(last.pk))
        second = director.get(url, {"page": 2, "status": "DRAFT"}, secure=True)
        self.assertContains(second, "Page 2 of 2")
        self.assertContains(second, 'href="?status=DRAFT#application-records-heading" aria-current="page"')
        self.assertNotContains(second, "Page household")
        self.assertContains(second, "Previous page")
        self.assertContains(second, str(last.pk))
        self.assertNotContains(second, "Next page")
        filtered = director.get(url, {"reference": str(last.pk)}, secure=True)
        self.assertContains(filtered, "Page 1 of 1")
        self.assertContains(filtered, str(last.pk))
        self.assertNotContains(filtered, '#application-records-heading" aria-current="page"')
        self.assertEqual(director.get(url, {"page": 3}, secure=True).status_code, 404)
        self.assertEqual(self._client("parent").get(url, {"page": 2}, secure=True).status_code, 404)

    def _batch_setup(self):
        family = self._client("parent")
        self._get(family, "jireh_workspace_family", *self.scope)
        self.assertEqual(self._post(family, "jireh_workspace_draft", *self.scope).status_code, 200)
        url = reverse("jireh_workspace_family", args=self.scope) + "students/include/"
        return family, url

    def _batch_post(self, family, url, students, *, csrf=True):
        headers = {"HTTP_X_CSRFTOKEN": family.cookies["csrftoken"].value} if csrf else {}
        return family.post(url, {"student": students}, secure=True,
                           HTTP_REFERER="https://testserver/workspace/", **headers)

    def test_batch_include_three_children_and_idempotent_retry(self):
        family, url = self._batch_setup()
        third = Student.objects.create(school_id=self.scope[0], first_name="Morgan", last_name="Sample")
        link_student_to_household(school_id=self.scope[0], household_id=self.scope[1], student_id=third.pk)
        ids = [str(student.pk) for student in (self.fixture["student_a1"], self.fixture["student_a2"], third)]
        self.assertContains(self._get(family, "jireh_workspace_family", *self.scope), url)
        for _ in range(2):
            self.assertEqual(self._batch_post(family, url, ids).status_code, 200)
        self.assertEqual(AidApplication.objects.count(), 1)
        self.assertEqual(set(str(pk) for pk in AidApplicationStudent.objects.active().values_list(
            "household_student__student_id", flat=True)), set(ids))
        self.assertEqual(AidAuditEvent.objects.filter(action=AidAuditEvent.ACTION_STUDENT_SELECTED).count(), 3)
        self.assertContains(self._get(family, "jireh_workspace_family", *self.scope), "3 selected")
        questionnaire = self._get(family, "jireh_workspace_questionnaire", *self.scope)
        self.assertContains(questionnaire, "Student selection for aid is separate from household member declarations.")

    def test_batch_rejects_invalid_cross_school_and_revoked_requests_without_partial_writes(self):
        family, url = self._batch_setup()
        child = str(self.child.pk)
        other = str(Student.objects.get(school=self.fixture["school_b"]).pk)
        for values, status in (([], 400), ([child, child], 400), ([child, "bad-id"], 400),
                               ([child, other], 404)):
            with self.subTest(values=values):
                self.assertEqual(self._batch_post(family, url, values).status_code, status)
                self.assertFalse(AidApplicationStudent.objects.exists())
                self.assertFalse(AidAuditEvent.objects.filter(action=AidAuditEvent.ACTION_STUDENT_SELECTED).exists())
        self.assertEqual(self._batch_post(family, url, [child], csrf=False).status_code, 403)
        director = self._client("director_a")
        self._get(director, "jireh_workspace")
        self.assertEqual(self._batch_post(director, url, [child]).status_code, 404)
        revoke_household_access(actor=self.fixture["director_a"], school_id=self.scope[0],
                                household_id=self.scope[1], subject_user_id=self.fixture["parent"].pk)
        self.assertEqual(self._batch_post(family, url, [child]).status_code, 404)
        self.assertFalse(AidApplicationStudent.objects.exists())

    def test_batch_reselect_requires_exact_history_and_respects_receipt_lock(self):
        family, url = self._batch_setup()
        child, sibling = str(self.child.pk), str(self.fixture["student_a2"].pk)
        self.assertEqual(self._batch_post(family, url, [child]).status_code, 200)
        first = AidApplicationStudent.objects.get()
        self.assertEqual(self._post(family, "jireh_workspace_remove", *self.scope, first.pk).status_code, 200)
        self.assertEqual(self._batch_post(family, url, [sibling, child]).status_code, 409)
        self.assertEqual(AidApplicationStudent.objects.count(), 1)
        self.assertFalse(AidApplicationStudent.objects.active().exists())
        command = f"{child}:{first.pk}"
        for _ in range(2):
            self.assertEqual(self._batch_post(family, url, [sibling, command]).status_code, 200)
        self.assertEqual(AidApplicationStudent.objects.active().count(), 2)
        self.assertEqual(AidApplicationStudent.objects.count(), 3)
        record_synthetic_demo_submission(user=self.fixture["parent"], school_id=self.scope[0],
                                         household_id=self.scope[1], academic_year_id=self.scope[2],
                                         accuracy_attested=True)
        self.assertEqual(self._batch_post(family, url, [child]).status_code, 409)
        self.assertNotContains(self._get(family, "jireh_workspace_family", *self.scope), url)
        self.assertEqual(AidApplicationStudent.objects.count(), 3)

    def test_home_lists_explicit_grants_only(self):
        family = self._client("parent")
        page = self._get(family, "jireh_workspace")
        self.assertContains(page, "Bennett Family")
        self.assertNotContains(page, "Separate household")
        self.assertNotContains(page, "Covenant Christian Academy")
        self.assertNotContains(page, "School director</h2>")
        director = self._client("director_b")
        page = self._get(director, "jireh_workspace")
        self.assertContains(page, "Covenant Christian Academy")
        self.assertNotContains(page, "Providence Christian Academy")
        self.assertNotContains(page, "Bennett Family")

    def test_cross_school_same_child_and_role_denials(self):
        family = self._client("parent")
        self._get(family, "jireh_workspace")
        separate = (self.scope[0], self.separate.pk, self.scope[2])
        for scope in (
            separate,
            (self.fixture["school_b"].pk, self.fixture["household_b"].pk,
             self.fixture["year_b"].pk),
            (self.scope[0], self.scope[1], self.fixture["year_b"].pk),
        ):
            result = self._get(family, "jireh_workspace_family", *scope)
            self.assertEqual(result.status_code, 404)
            self.assertIn("no-store", result["Cache-Control"])
            self.assertEqual(self._post(family, "jireh_workspace_draft", *scope).status_code, 404)
        self.assertEqual(AidApplication.objects.count(), 0)
        self.assertEqual(self._get(family, "jireh_workspace_director",
                                   self.scope[0], self.scope[2]).status_code, 404)
        for role in ("director_a", "operator"):
            self.assertEqual(self._get(self._client(role), "jireh_workspace_family",
                                       *self.scope).status_code, 404)
        self.assertEqual(self._get(self._client("director_b"), "jireh_workspace_director",
                                   self.scope[0], self.scope[2]).status_code, 404)

    def test_revocation_denies_existing_session_and_mutation(self):
        family = self._client("parent")
        self._get(family, "jireh_workspace")
        revoke_household_access(
            actor=self.fixture["director_a"], school_id=self.scope[0],
            household_id=self.scope[1], subject_user_id=self.fixture["parent"].pk,
        )
        self.assertNotContains(self._get(family, "jireh_workspace"), "Bennett Family")
        self.assertEqual(self._get(family, "jireh_workspace_family", *self.scope).status_code, 404)
        self.assertEqual(self._post(family, "jireh_workspace_draft", *self.scope).status_code, 404)
        self.assertEqual(AidApplication.objects.count(), 0)

    def test_guard_requires_https_and_explicit_disposable_opt_in(self):
        self.assertEqual(self.client.get("/workspace/").status_code, 404)
        with override_settings(JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=False):
            self.assertEqual(self.client.get("/workspace/", secure=True).status_code, 404)
        with patch.dict("os.environ", {"DJANGO_SETTINGS_MODULE": "jireh.runtime.settings"}):
            self.assertEqual(self.client.get("/workspace/", secure=True).status_code, 404)
        with override_settings(ROOT_URLCONF="jireh.runtime.urls"):
            self.assertEqual(self.client.get("/workspace/", secure=True).status_code, 404)
            self.assertEqual(self.client.get("/workspace/sign-in/", secure=True).status_code, 404)

    def test_no_fixture_or_financial_mutation_routes_in_allowlist(self):
        for path in ("/local-demo/", "/test-auth/login/", "/api/v1/",
                     "/workspace/submit/", "/workspace/pay/", "/workspace/awards/"):
            self.assertEqual(self.client.get(path, secure=True).status_code, 404)

    def _questionnaire_payload(self, revision=0, amount="1234.56", initial=0, *, member):
        data = {"revision": str(revision)}
        for section in ("income", "assets", "liabilities", "expenses"):
            data[f"{section}-TOTAL_FORMS"] = "1"
            data[f"{section}-INITIAL_FORMS"] = str(initial if section == "income" else 0)
            if section != "expenses":
                data[f"{section}-0-member"] = member
        data.update({
            "income-0-category": "EMPLOYMENT", "income-0-value": amount,
            "income-0-period_start": "2026-01-01", "income-0-period_end": "2026-12-31",
        })
        return data

    def _questionnaire_post(self, client, data, scope=None, csrf=True):
        headers = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value} if csrf else {}
        return client.post(
            reverse("jireh_workspace_questionnaire", args=scope or self.scope),
            data=urlencode(data), content_type="application/x-www-form-urlencoded",
            secure=True, HTTP_REFERER="https://testserver/workspace/", **headers,
        )

    def _start_questionnaire(self):
        family = self._client("parent")
        self._get(family, "jireh_workspace_family", *self.scope)
        self.assertEqual(self._post(family, "jireh_workspace_draft", *self.scope).status_code, 200)
        page = self._get(family, "jireh_workspace_questionnaire", *self.scope)
        self.assertContains(page, "Saved revision: 0")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["Referrer-Policy"], "same-origin")
        income = next(group for group in page.context["questionnaire_groups"]
                      if group["section"] == "income")
        return family, income["formset"].forms[0]["member"].value()

    def test_questionnaire_http_save_resume_correct_delete(self):
        from django.conf import settings
        from jireh.financial_aid.synthetic_questionnaire_storage import read_fictional_questionnaire

        family, member = self._start_questionnaire()
        initial = self._questionnaire_payload(member=member)
        self.assertEqual(self._questionnaire_post(family, initial).status_code, 302)
        self.assertContains(self._get(family, "jireh_workspace_questionnaire", *self.scope),
                            'value="1234.56"')
        self.assertEqual(self._questionnaire_post(family, initial).status_code, 409)
        scope = dict(user=self.fixture["parent"], school_id=self.scope[0],
                     household_id=self.scope[1], academic_year_id=self.scope[2],
                     key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        revision, saved = read_fictional_questionnaire(**scope)
        self.assertEqual((revision, saved["income"][0]["amount"]), (1, 123456))
        truncated = self._questionnaire_payload(1, initial=0, member=member)
        truncated["income-TOTAL_FORMS"] = "0"
        self.assertEqual(self._questionnaire_post(family, truncated).status_code, 400)
        self.assertEqual(read_fictional_questionnaire(**scope), (revision, saved))
        corrected = self._questionnaire_payload(1, "765.43", initial=1, member=member)
        self.assertEqual(self._questionnaire_post(family, corrected).status_code, 302)
        self.assertContains(self._get(family, "jireh_workspace_questionnaire", *self.scope),
                            'value="765.43"')
        removed = self._questionnaire_payload(2, "765.43", initial=1, member=member)
        removed["income-0-DELETE"] = "on"
        self.assertEqual(self._questionnaire_post(family, removed).status_code, 302)
        self.assertEqual(read_fictional_questionnaire(**scope), (3, {}))
        self.assertEqual(SyntheticQuestionnaireEvent.objects.count(), 3)
        self.assertEqual(AidApplication.objects.get().status, AidApplication.STATUS_DRAFT)

    def test_questionnaire_invalid_csrf_scope_and_revocation_are_nonmutating(self):
        family, member = self._start_questionnaire()
        data = self._questionnaire_payload(member=member)
        self.assertEqual(self._questionnaire_post(family, data, csrf=False).status_code, 403)
        for origin in ("null", "https://unrelated.invalid"):
            with self.subTest(origin=origin):
                response = family.post(
                    reverse("jireh_workspace_questionnaire", args=self.scope),
                    data=urlencode(data), content_type="application/x-www-form-urlencoded",
                    secure=True, HTTP_ORIGIN=origin,
                    HTTP_X_CSRFTOKEN=family.cookies["csrftoken"].value,
                )
                self.assertEqual(response.status_code, 403)
        invalid = self._questionnaire_payload(amount="1.001", member=member)
        self.assertEqual(self._questionnaire_post(family, invalid).status_code, 400)
        invalid = self._questionnaire_payload(member=member)
        invalid["income-0-period_start"] = "2025-01-01"
        self.assertEqual(self._questionnaire_post(family, invalid).status_code, 400)
        self.assertEqual(SyntheticQuestionnaireDraft.objects.count(), 0)
        self.assertEqual(self._questionnaire_post(family, data).status_code, 302)
        for scope in (
            (self.scope[0], self.separate.pk, self.scope[2]),
            (self.fixture["school_b"].pk, self.fixture["household_b"].pk,
             self.fixture["year_b"].pk),
            (self.scope[0], self.scope[1], self.fixture["year_b"].pk),
        ):
            self.assertEqual(self._get(family, "jireh_workspace_questionnaire", *scope).status_code, 404)
            self.assertEqual(self._questionnaire_post(family, data, scope=scope).status_code, 404)
        for role in ("director_a", "director_b", "operator"):
            client = self._client(role)
            self._get(client, "jireh_workspace")
            self.assertEqual(self._get(client, "jireh_workspace_questionnaire", *self.scope).status_code, 404)
            self.assertEqual(self._questionnaire_post(client, data).status_code, 404)
        with override_settings(JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=False):
            self.assertEqual(self._get(family, "jireh_workspace_questionnaire", *self.scope).status_code, 403)
        revoke_household_access(
            actor=self.fixture["director_a"], school_id=self.scope[0],
            household_id=self.scope[1], subject_user_id=self.fixture["parent"].pk,
        )
        self.assertEqual(self._get(family, "jireh_workspace_questionnaire", *self.scope).status_code, 404)
        self.assertEqual(self._questionnaire_post(family, data).status_code, 404)
        self.assertEqual(SyntheticQuestionnaireDraft.objects.get().revision, 1)
        self.assertEqual(SyntheticQuestionnaireEvent.objects.count(), 1)


    def test_director_case_uses_saved_evidence_and_existing_fictional_offer_workflow(self):
        family, member = self._start_questionnaire()
        self.assertEqual(self._questionnaire_post(
            family, self._questionnaire_payload(member=member),
        ).status_code, 302)
        self._get(family, "jireh_workspace_family", *self.scope)
        self.assertEqual(self._post(family, "jireh_workspace_select", *self.scope, self.child.pk).status_code, 200)
        app = AidApplication.objects.get(household_id=self.scope[1])
        case_scope = (self.scope[0], self.scope[2], app.pk)
        director = self._client("director_a")
        case = self._get(director, "jireh_workspace_case", *case_scope)
        self.assertContains(case, "Saved questionnaire revision: 1")
        self.assertContains(case, "No saved confirmation")
        self.assertContains(case, "No fictional receipt recorded")
        self.assertNotContains(case, "Example total: $92.00")
        self.assertNotContains(case, "Fictional assessment evidence")
        self.assertNotContains(case, "1234.56")
        self.assertNotContains(case, "Record fictional $250 need offer")
        url = reverse("jireh_workspace_case_offer", args=(*case_scope, self.child.pk))
        headers = {
            "HTTP_X_CSRFTOKEN": director.cookies["csrftoken"].value,
            "HTTP_REFERER": "https://testserver/workspace/",
        }
        self.assertEqual(director.post(
            url, data=b"", content_type="application/octet-stream", secure=True, **headers,
        ).status_code, 409)
        record_synthetic_demo_submission(
            user=self.fixture["parent"], school_id=self.scope[0],
            household_id=self.scope[1], academic_year_id=self.scope[2],
            accuracy_attested=True,
        )
        self.assertContains(self._get(director, "jireh_workspace_case", *case_scope),
                            "Record fictional $250 need offer")
        self.assertEqual(director.post(url, secure=True, data=b"",
                         content_type="application/octet-stream").status_code, 403)
        for _ in range(2):
            response = director.post(url, data=b"", content_type="application/octet-stream",
                                     secure=True, **headers)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(SyntheticAidSubmission.objects.count(), 1)
        self.assertEqual(SyntheticAidOffer.objects.count(), 1)
        saved = self._get(director, "jireh_workspace_case", *case_scope)
        self.assertContains(saved, "Saved fictional need offer: $250.00")
        self.assertNotContains(saved, "Record fictional $250 need offer")
        report = self._get(director, "jireh_workspace_director", self.scope[0], self.scope[2])
        self.assertContains(report, 'id="fictional-receipt-total">1</strong>')
        self.assertContains(report, 'id="fictional-offer-total">1</strong>')
        self.assertContains(report, 'id="fictional-offer-value">$250.00</strong>')
        for role in ("parent", "director_b", "operator"):
            self.assertEqual(self._get(self._client(role), "jireh_workspace_case", *case_scope).status_code, 404)
        with override_settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=False):
            disabled = self._get(director, "jireh_workspace_case", *case_scope)
            self.assertNotContains(disabled, "Fictional decisions")
            self.assertEqual(director.post(url, data=b"", content_type="application/octet-stream",
                                         secure=True, **headers).status_code, 404)
        app.refresh_from_db()
        self.assertEqual(app.status, AidApplication.STATUS_DRAFT)
