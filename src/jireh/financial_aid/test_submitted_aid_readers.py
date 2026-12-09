"""Signed HTTP readers keep submitted recommendations and decisions distinct."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import OperationalError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from fido2.cose import ES256
from fido2.webauthn import AttestedCredentialData

from jireh.schools.models import AcademicYear, DirectorWebAuthnCredential, Household, HouseholdAccess, SchoolStaffAccess
from jireh.schools.grant_admin import revoke_household_access
from jireh.schools.services import link_student_to_household
from . import test_customer_director_sessions as sessions
from . import test_customer_financial_portal as financial
from . import test_final_submission_readers as final_readers
from . import test_submitted_aid as core
from .models import (
    FictionalNeedDecision, FictionalSchoolPlanRevision, SyntheticAidOffer, SyntheticAidPolicyRevision, SyntheticPaymentEvent, SyntheticStudentAidDecision,
    SyntheticStudentAidDecisionAudit, SyntheticSubmittedAssessment,
    SyntheticQuestionnaireDraft, SyntheticQuestionnaireEvent,
)
from .services import get_or_create_annual_draft, select_student_for_draft
from .submission_contract import USE_CONSENT_VERSION
from .submitted_aid import SubmittedAidError, record_synthetic_aid_policy
from .submitted_aid_policy import canonical, fixture_json
from .synthetic_amendments import request_withdrawal, review_amendment_request
from .synthetic_consent import record_collection_consent
from .synthetic_questionnaire_storage import _aad, read_fictional_questionnaire


class SubmittedAidReaderFixture(core.SubmittedAidFixtureMixin):
    get = final_readers.FinalSubmissionReaderTests.get
    post = final_readers.FinalSubmissionReaderTests.post
    token = final_readers.FinalSubmissionReaderTests.token
    route = final_readers.FinalSubmissionReaderTests.route
    password = final_readers.FinalSubmissionReaderTests.password
    begin = final_readers.FinalSubmissionReaderTests.begin
    signed = final_readers.FinalSubmissionReaderTests.signed
    verified = final_readers.FinalSubmissionReaderTests.verified
    login_family = final_readers.FinalSubmissionReaderTests.login_family
    family = final_readers.FinalSubmissionReaderTests.family
    csrf = final_readers.FinalSubmissionReaderTests.csrf
    case_url = final_readers.FinalSubmissionReaderTests.case_url

    def setUp(self):
        super().setUp()
        self.school, self.year, self.household = (self.fixture[name] for name in ("school_a", "year_a", "household_a"))
        self.other_school, self.other_year = self.fixture["school_b"], self.fixture["year_b"]
        self.actor, self.parent = self.fixture["director_a"], self.fixture["parent"]
        for user in (self.actor, self.parent):
            user.set_password(sessions.PASSWORD)
            user.save(update_fields=["password"])
        self.grant = SchoolStaffAccess.objects.get(user=self.actor, school=self.school, role="AID_DIRECTOR")
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.digest = sha256(sessions.CREDENTIAL_ID).hexdigest()
        DirectorWebAuthnCredential.objects.create(grant=self.grant, credential_id_digest=self.digest,
            rp_id=sessions.RP, enrollment_verified_at=timezone.now(), credential_data=bytes(
                AttestedCredentialData.create(bytes(16), sessions.CREDENTIAL_ID, ES256.from_cryptography_key(self.key.public_key()))))
        self.director_client = Client(enforce_csrf_checks=True)
        self.verified(self.director_client)
        self.family_client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.login_family(self.family_client).status_code, 200)

    def aid_url(self, name, *extra, school=None, year=None, application=None):
        return reverse("jireh_workspace_" + name, args=((school or self.school).pk,
            (year or self.year).pk, application or self.draft.pk, *extra))

    def html_post(self, url, payload, *, client=None, csrf=True):
        client = client or self.director_client
        headers = {"HTTP_HOST": sessions.RP, "HTTP_ORIGIN": sessions.ORIGIN}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf(client) if client is self.family_client else self.token(client)
        return client.post(url, urlencode(payload, doseq=True), content_type="application/x-www-form-urlencoded",
                           secure=True, **headers)

    def assessment_fields(self, *, fixture=None, **changes):
        fixture = fixture or self.aid_fixture
        token = f"{fixture.fixture_id}:{fixture.fixture_revision}:{sha256(canonical(fixture_json(fixture))).hexdigest()}"
        return {"action_id": str(uuid4()), "expected_source_version": 1, "policy_id": str(self.policy_record.pk),
                "fixture_id": token, "confirmed": "yes", **changes}

    def http_assessment(self, **changes):
        response = self.html_post(self.aid_url("record_submitted_assessment"), self.assessment_fields(**changes))
        self.assertEqual(response.status_code, 302, response.content)
        row = SyntheticSubmittedAssessment.objects.latest("created_at")
        self.assertEqual(response.url, self.aid_url("submitted_assessment", row.pk))
        return row

    def decision_fields(self, assessment, *, bucket="need", revision=0, amount="400.00", **changes):
        return {"action_id": str(uuid4()), "assessment_id": str(assessment.pk), "selection_id": str(self.selection.pk),
                "bucket": bucket, "expected_revision": revision, "amount": amount,
                "reason": "FICTIONAL private school decision reason.", "confirmed": "yes", **changes}

    def decision_url(self, assessment, bucket="need", selection=None):
        return self.aid_url("student_aid_decision", assessment.pk, selection or self.selection.pk, bucket)

    def http_decision(self, assessment, *, bucket="need", revision=0, amount="400.00"):
        response = self.html_post(self.decision_url(assessment, bucket),
            self.decision_fields(assessment, bucket=bucket, revision=revision, amount=amount))
        self.assertEqual(response.status_code, 302, response.content)
        return SyntheticStudentAidDecision.objects.filter(selection=self.selection, bucket=bucket).latest("revision")

    def case_data(self):
        response = self.get(self.director_client, self.case_url())
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["financial_evidence"]["submitted_aid"]

    def assert_crossview_total(self, cents, display):
        self.assertEqual(self.case_data()["approved_total_cents"], cents)
        for client, url in ((self.family_client, self.family()),
                            (self.director_client, self.case_url(page=True)),
                            (self.director_client, reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk)))):
            page = self.get(client, url)
            self.assertContains(page, display)
            self.assertNotContains(page, "FICTIONAL private school decision reason.")


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | core._SETTINGS))
class QuestionnairePolicyReaderTests(SubmittedAidReaderFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.household = Household.objects.create(school=self.school, name="Fictional policy-bound household")
        self.household_grant = HouseholdAccess.objects.create(user=self.parent, household=self.household)
        self.scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                          academic_year_id=self.year.pk)
        link_student_to_household(school_id=self.school.pk, household_id=self.household.pk,
                                  student_id=self.fixture["student_a1"].pk)
        self.draft = get_or_create_annual_draft(**self.scope)
        select_student_for_draft(**self.scope, student_id=self.fixture["student_a1"].pk)
        identifiers = (self.school.pk, self.household.pk, self.year.pk)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(
            *settings.JIREH_FINANCIAL_FIXTURE_SCOPES, identifiers,
        )))
        self.collection = record_collection_consent(**self.scope, action_id=uuid4(),
            use_affirmed=True, use_version=USE_CONSENT_VERSION)
        self.questionnaire_payload = deepcopy(self.payload)
        self.questionnaire_payload["financial"].update(
            reporting_year=2025, balance_date="2025-12-31", min_cents=100, max_cents=10000000,
        )
        self.next_policy(self.questionnaire_payload)

    def qurl(self, *, household=None, year=None):
        return reverse("jireh_workspace_questionnaire", args=(
            self.school.pk, (household or self.household).pk, (year or self.year).pk,
        ))

    def questionnaire_fields(self, page, revision=0, value="765.43", *,
                             reporting_year=2025, balance_date="2025-12-31"):
        fields = financial.CustomerFinancialPortalTests.rows(self, revision, value)
        fields["policy_sha256"] = page.context["revision_form"]["policy_sha256"].value()
        for section in ("income", "expenses"):
            fields[f"{section}-0-period_start"] = f"{reporting_year}-01-01"
            fields[f"{section}-0-period_end"] = f"{reporting_year}-12-31"
        for section in ("assets", "liabilities"):
            fields[f"{section}-0-as_of_date"] = balance_date
        return fields

    def assert_no_questionnaire(self):
        self.assertFalse(SyntheticQuestionnaireDraft.objects.filter(application=self.draft).exists())
        self.assertFalse(SyntheticQuestionnaireEvent.objects.filter(questionnaire__application=self.draft).exists())

    def questionnaire_envelope(self, row):
        ciphertext = bytes(row.ciphertext)
        return json.loads(AESGCM(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY).decrypt(
            ciphertext[:12], ciphertext[12:], _aad(self.draft, row.revision),
        ))

    def test_school_question_publication_retains_encrypted_historical_answers(self):
        from .fictional_school_questions import school_questions_for_draft
        from .models import SyntheticSchoolQuestionRevision

        url = reverse("jireh_workspace_school_questions", args=(self.school.pk, self.year.pk))
        history = reverse("jireh_workspace_school_questions_history", args=(self.school.pk, self.year.pk, 1))
        item = {"question_key": "fictional-choice", "label": "First fictional worksheet",
                "answer_type": "enum", "enum_options": ["Worksheet A", "Worksheet B"]}
        payload = {"questions": [item]}
        page = self.get(self.director_client, url)
        fields = {**page.context["school_question_catalog_form"].initial, "catalog_payload": json.dumps(payload),
                  "confirmed": "yes"}
        self.assertEqual(self.get(self.family_client, url).status_code, 403)
        self.assertEqual(self.html_post(url, fields, client=self.family_client).status_code, 403)
        self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
        self.assertEqual(self.html_post(url, fields | {"catalog_payload": "{}"}).status_code, 400)
        self.assertEqual(self.html_post(url, fields).url, history)
        self.assertEqual(self.html_post(url, fields).url, history)
        self.assertEqual(self.html_post(url, fields | {"action_id": uuid4()}).status_code, 409)
        self.assertEqual(self.html_post(history, fields).status_code, 405)
        first = SyntheticSchoolQuestionRevision.objects.get(academic_year=self.year)
        self.assertEqual(first.catalog_payload, payload)

        family_page = self.get(self.family_client, self.qurl())
        form = family_page.context["school_question_form"]
        self.assertEqual(form["question-fictional-choice-version"].value(), "school-r1")
        posted = self.questionnaire_fields(family_page) | {
            "school-question-fictional-choice": "Worksheet A",
            "school-question-fictional-choice-version": "school-r1"}
        self.assertEqual(self.html_post(self.qurl(), posted, client=self.family_client).status_code, 302)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        saved = self.questionnaire_envelope(row)["answers"]["school_questions"]
        self.assertEqual(saved, [{"definition_id": str(first.as_definitions()[0].definition_id),
                                  "definition_version": "school-r1", "answer": "Worksheet A"}])

        changed = {"questions": [item | {"label": "Revised fictional worksheet",
                                         "enum_options": ["Worksheet B", "Worksheet C"]}]}
        next_page = self.get(self.director_client, url)
        self.assertEqual(self.html_post(url, {**next_page.context["school_question_catalog_form"].initial,
            "catalog_payload": json.dumps(changed), "confirmed": "yes"}).status_code, 302)
        current = school_questions_for_draft(self.draft, [])
        self.assertEqual((current.definitions[0].version, current.definitions[0].label),
                         ("school-r2", "Revised fictional worksheet"))
        resumed = self.get(self.family_client, self.qurl())
        form = resumed.context["school_question_form"]
        self.assertEqual(form["question-fictional-choice-version"].value(), "school-r1")
        self.assertEqual(form.fields["question-fictional-choice"].label, "First fictional worksheet")
        self.assertEqual(form["question-fictional-choice"].value(), "Worksheet A")
        self.assertContains(self.get(self.director_client, history), "First fictional worksheet")
        row.refresh_from_db()
        self.assertEqual(self.questionnaire_envelope(row)["answers"]["school_questions"], saved)
        self.assertEqual(SyntheticSchoolQuestionRevision.objects.filter(academic_year=self.year).count(), 2)

    def test_visual_question_editor_requires_explicit_retirement_and_preserves_history(self):
        from .models import SyntheticSchoolQuestionRevision

        url = reverse("jireh_workspace_school_questions", args=(self.school.pk, self.year.pk))
        page = self.get(self.director_client, url)
        self.assertContains(page, "Edit school questions")
        form = page.context["school_question_editor_form"]
        fields = {"editor-action_id": form.initial["action_id"], "editor-expected_revision": 0,
                  "editor-confirmed": "yes", "question-row-TOTAL_FORMS": 1, "question-row-INITIAL_FORMS": 0,
                  "question-row-MIN_NUM_FORMS": 0, "question-row-MAX_NUM_FORMS": 32,
                  "question-row-0-question_key": "fictional-choice", "question-row-0-label": "Fictional worksheet",
                  "question-row-0-answer_type": "enum", "question-row-0-enum_options": "Worksheet A\nWorksheet B"}
        self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
        self.assertEqual(self.html_post(url, fields | {"question-row-0-answer_type": "boolean"}).status_code, 400)
        self.assertEqual(self.html_post(url, fields | {"question-row-0-label": ["First", "Second"]}).status_code, 400)
        self.assertEqual(self.html_post(url, fields).status_code, 302)
        self.assertEqual(self.html_post(url, fields).status_code, 302)
        first = SyntheticSchoolQuestionRevision.objects.get(academic_year=self.year)
        self.assertEqual(first.catalog_payload["questions"][0]["enum_options"], ["Worksheet A", "Worksheet B"])
        current = self.get(self.director_client, url)
        revised = fields | {"editor-action_id": current.context["school_question_editor_form"].initial["action_id"],
                            "editor-expected_revision": 1, "question-row-INITIAL_FORMS": 1}
        self.assertEqual(self.html_post(url, revised | {"question-row-INITIAL_FORMS": 0}).status_code, 400)
        self.assertEqual(self.html_post(url, revised | {"question-row-0-question_key": "changed-key"}).status_code, 400)
        self.assertEqual(self.html_post(url, revised | {"question-row-0-DELETE": "on"}).status_code, 302)
        latest = SyntheticSchoolQuestionRevision.objects.get(academic_year=self.year, revision=2)
        self.assertEqual(latest.catalog_payload, {"questions": []})
        first.refresh_from_db()
        self.assertEqual(first.catalog_payload["questions"][0]["question_key"], "fictional-choice")

    def test_initial_get_uses_published_policy_without_writing_answers(self):
        page = self.get(self.family_client, self.qurl())
        self.assertContains(page, "2025")
        self.assertEqual(page.context["reporting_year"], 2025)
        self.assertRegex(page.context["revision_form"]["policy_sha256"].value(), r"^[0-9a-f]{64}$")
        self.assertContains(page, 'name="policy_sha256"')
        expected_categories = {"income": ["EMPLOYMENT"], "assets": ["CASH"],
                               "liabilities": ["MORTGAGE"], "expenses": ["HOUSING"]}
        for group in page.context["questionnaire_groups"]:
            with self.subTest(section=group["section"]):
                form = group["formset"].forms[0]
                self.assertEqual([value for value, _ in form.fields["category"].choices if value],
                                 expected_categories[group["section"]])
                self.assertEqual(form.fields["value"].min_value, Decimal("1.00"))
                self.assertEqual(form.fields["value"].max_value, Decimal("100000.00"))
                if group["section"] in ("assets", "liabilities"):
                    self.assertEqual(str(form["as_of_date"].value()), "2025-12-31")
        self.assert_no_questionnaire()

    def test_saved_policy_and_attribution_survive_new_publication_and_edit(self):
        page = self.get(self.family_client, self.qurl())
        fields = self.questionnaire_fields(page)
        contributors = page.context["questionnaire_groups"][0]["formset"].forms[0].fields["member"].choices
        fields["assets-0-member"] = contributors[1][0]
        response = self.html_post(self.qurl(), fields, client=self.family_client)
        self.assertEqual(response.status_code, 302, response.content)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        self.assertEqual(row.revision, 1)
        first = self.questionnaire_envelope(row)
        self.assertEqual(first["schema"], "fictional-questionnaire-policy-v2")
        self.assertEqual(first["policy_sha256"], fields["policy_sha256"])
        self.assertEqual(first["policy_revision"]["id"], str(self.policy_record.pk))
        self.assertEqual(first["answers"]["assets"][0]["owner_member_id"], contributors[1][0])
        self.assertNotIn(b"76543", bytes(row.ciphertext))

        newer = deepcopy(self.questionnaire_payload)
        newer["financial"].update(reporting_year=2024, balance_date="2024-12-31", min_cents=200)
        newer["financial"]["categories"]["income"] = ["SELF_EMPLOYMENT"]
        self.next_policy(newer)
        resumed = self.get(self.family_client, self.qurl())
        self.assertEqual(resumed.context["reporting_year"], 2025)
        self.assertContains(resumed, "765.43")
        self.assertEqual(resumed.context["revision_form"]["policy_sha256"].value(), fields["policy_sha256"])
        groups = {group["section"]: group["formset"].forms[0] for group in resumed.context["questionnaire_groups"]}
        self.assertEqual(groups["assets"]["member"].value(), contributors[1][0])
        self.assertEqual([value for value, _ in groups["income"].fields["category"].choices if value], ["EMPLOYMENT"])
        row.refresh_from_db()
        self.assertEqual(self.questionnaire_envelope(row), first)
        edited = self.questionnaire_fields(resumed, revision=1, value="800.00")
        edited["assets-0-member"] = contributors[1][0]
        response = self.html_post(self.qurl(), edited, client=self.family_client)
        self.assertEqual(response.status_code, 302, response.content)
        row.refresh_from_db()
        second = self.questionnaire_envelope(row)
        self.assertEqual(row.revision, 2)
        self.assertEqual(second["policy_revision"], first["policy_revision"])
        self.assertEqual(second["policy_sha256"], first["policy_sha256"])
        self.assertEqual(second["answers"]["income"][0]["amount"], 80000)
        self.assertEqual(second["answers"]["assets"][0]["owner_member_id"], contributors[1][0])
        revision, saved = read_fictional_questionnaire(**self.scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertEqual((revision, saved), (2, second["answers"]))
        self.assertEqual(SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count(), 2)

    def test_initial_form_is_stale_after_new_policy_publication(self):
        page = self.get(self.family_client, self.qurl())
        fields = self.questionnaire_fields(page)
        newer = deepcopy(self.questionnaire_payload)
        newer["financial"].update(reporting_year=2024, balance_date="2024-12-31")
        self.next_policy(newer)
        response = self.html_post(self.qurl(), fields, client=self.family_client)
        self.assertEqual(response.status_code, 409, response.content)
        self.assert_no_questionnaire()
        reloaded = self.get(self.family_client, self.qurl())
        self.assertEqual(reloaded.context["reporting_year"], 2024)
        self.assertNotEqual(reloaded.context["revision_form"]["policy_sha256"].value(), fields["policy_sha256"])

    def test_fallback_form_is_stale_when_first_school_policy_is_published(self):
        self.year = AcademicYear.objects.create(school=self.school, name="2027-28",
            start_date=date(2027, 8, 1), end_date=date(2028, 6, 30))
        self.scope = self.scope | {"academic_year_id": self.year.pk}
        self.draft = get_or_create_annual_draft(**self.scope)
        select_student_for_draft(**self.scope, student_id=self.fixture["student_a1"].pk)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(
            *settings.JIREH_FINANCIAL_FIXTURE_SCOPES, (self.school.pk, self.household.pk, self.year.pk),
        )))
        record_collection_consent(**self.scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        page = self.get(self.family_client, self.qurl())
        self.assertEqual(page.context["reporting_year"], 2026)
        fields = self.questionnaire_fields(page, reporting_year=2026, balance_date="2026-01-31")
        plan = FictionalSchoolPlanRevision.objects.create(school=self.school, academic_year=self.year,
            created_by=self.actor, revision=1, plan_payload=deepcopy(self.plan.plan_payload))
        record_synthetic_aid_policy(user=self.actor, school_id=self.school.pk, academic_year_id=self.year.pk,
            plan_id=plan.pk, action_id=uuid4(), expected_revision=0, version="fixture-policy-v1",
            policy_payload=self.questionnaire_payload)
        response = self.html_post(self.qurl(), fields, client=self.family_client)
        self.assertEqual(response.status_code, 409, response.content)
        self.assert_no_questionnaire()
        self.assertEqual(self.get(self.family_client, self.qurl()).context["reporting_year"], 2025)

    def test_forged_missing_duplicate_tokens_and_posted_policy_id_cannot_write(self):
        page = self.get(self.family_client, self.qurl())
        fields = self.questionnaire_fields(page)
        missing = {name: value for name, value in fields.items() if name != "policy_sha256"}
        for label, payload, status in (
            ("forged", fields | {"policy_sha256": "0" * 64}, 409),
            ("missing", missing, 409),
            ("non-ASCII", fields | {"policy_sha256": "\u00e9" * 64}, 400),
            ("duplicate", fields | {"policy_sha256": [fields["policy_sha256"], fields["policy_sha256"]]}, 400),
            ("posted policy", fields | {"policy_id": str(self.policy_record.pk)}, 400),
        ):
            with self.subTest(label=label):
                response = self.html_post(self.qurl(), payload, client=self.family_client)
                self.assertEqual(response.status_code, status, response.content)
                self.assert_no_questionnaire()

    def test_unsupported_configured_category_is_unavailable_without_fallback(self):
        unsupported = deepcopy(self.questionnaire_payload)
        unsupported["financial"]["categories"]["income"] = ["UNSUPPORTED_POLICY_CATEGORY"]
        self.next_policy(unsupported)
        page = self.get(self.family_client, self.qurl())
        self.assertEqual(page.status_code, 503)
        self.assertNotContains(page, "2026", status_code=503)
        self.assert_no_questionnaire()

    def test_published_categories_bounds_year_and_balance_date_are_enforced(self):
        fields = self.questionnaire_fields(self.get(self.family_client, self.qurl()))
        for changes in (
            {"income-0-category": "SELF_EMPLOYMENT"}, {"assets-0-category": "PROPERTY"},
            {"liabilities-0-category": "OTHER_DEBT"}, {"expenses-0-category": "UTILITIES"},
            {"income-0-value": "0.99"}, {"assets-0-value": "100000.01"},
            {"income-0-period_start": "2026-01-01", "income-0-period_end": "2026-12-31"},
            {"expenses-0-period_start": "2024-01-01", "expenses-0-period_end": "2024-12-31"},
            {"assets-0-as_of_date": "2025-12-30"}, {"liabilities-0-as_of_date": "2025-12-30"},
        ):
            with self.subTest(changes=changes):
                response = self.html_post(self.qurl(), fields | changes, client=self.family_client)
                self.assertEqual(response.status_code, 400, response.content)
                self.assert_no_questionnaire()

    def test_policy_binding_preserves_csrf_and_household_authorization(self):
        fields = self.questionnaire_fields(self.get(self.family_client, self.qurl()))
        response = self.html_post(self.qurl(), fields, client=self.family_client, csrf=False)
        self.assertEqual(response.status_code, 403)
        denied = Household.objects.create(school=self.school, name="Fictional ungranted household")
        self.assertEqual(self.get(self.family_client, self.qurl(household=denied)).status_code, 404)
        response = self.html_post(self.qurl(household=denied), fields, client=self.family_client)
        self.assertEqual(response.status_code, 404)
        revoke_household_access(actor=self.actor, school_id=self.school.pk,
            household_id=self.household.pk, subject_user_id=self.parent.pk)
        self.assertEqual(self.get(self.family_client, self.qurl()).status_code, 404)
        response = self.html_post(self.qurl(), fields, client=self.family_client)
        self.assertEqual(response.status_code, 404)
        self.assert_no_questionnaire()

    def test_final_ciphertext_and_correction_editor_keep_saved_policy(self):
        page = self.get(self.family_client, self.qurl())
        fields = self.questionnaire_fields(page)
        response = self.html_post(self.qurl(), fields, client=self.family_client)
        self.assertEqual(response.status_code, 302, response.content)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        ciphertext = bytes(row.ciphertext)
        self.assertEqual(self.questionnaire_envelope(row)["schema"], "fictional-questionnaire-policy-v2")
        arguments = (self.school.pk, self.household.pk, self.year.pk)
        upload = self.family_client.post(reverse("jireh_workspace_document_upload", args=arguments),
            data=financial._ALLOWED_FIXTURES[0], content_type="application/pdf", secure=True,
            HTTP_HOST=sessions.RP, HTTP_ORIGIN=sessions.ORIGIN,
            HTTP_X_CSRFTOKEN=self.csrf(self.family_client), HTTP_X_DOCUMENT_REQUEST_KEY=str(uuid4()))
        self.assertEqual(upload.status_code, 200, upload.content)
        self.confirm()
        self.attempt = self.prepare()
        self.event()
        snapshot = self.submit()
        self.assertEqual(bytes(snapshot.questionnaire_ciphertext), ciphertext)

        newer = deepcopy(self.questionnaire_payload)
        newer["financial"].update(reporting_year=2024, balance_date="2024-12-31", min_cents=200)
        newer["financial"]["categories"]["income"] = ["SELF_EMPLOYMENT"]
        self.next_policy(newer)
        collection = self.html_post(reverse("jireh_workspace_amendment_collection", args=arguments),
            {"action_id": str(uuid4()), "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes"},
            client=self.family_client)
        self.assertEqual(collection.status_code, 302, collection.content)
        editor_url = reverse("jireh_workspace_amendment_editor", args=arguments)
        editor = self.get(self.family_client, editor_url)
        self.assertEqual(editor.status_code, 200, editor.content)
        self.assertEqual(editor.context["reporting_year"], 2025)
        groups = {group["section"]: group["formset"].forms[0] for group in editor.context["questionnaire_groups"]}
        self.assertEqual([value for value, _ in groups["income"].fields["category"].choices if value], ["EMPLOYMENT"])
        self.assertEqual(groups["assets"]["as_of_date"].value(), "2025-12-31")
        self.assertEqual(groups["income"].fields["value"].min_value, Decimal("1.00"))
        correction = self.questionnaire_fields(page, revision=1, value="900.00")
        correction.pop("revision")
        correction.pop("policy_sha256")
        correction.update({field.name: field.value() for field in editor.context["correction_form"]})
        saved = self.html_post(editor_url, correction, client=self.family_client)
        self.assertEqual(saved.status_code, 302, saved.content)
        self.assertContains(self.get(self.family_client, saved.url), "900.00")
        snapshot.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual(bytes(snapshot.questionnaire_ciphertext), ciphertext)
        self.assertEqual(bytes(row.ciphertext), ciphertext)
        self.assertEqual(row.revision, 1)
        self.assertEqual(SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count(), 1)


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | core._SETTINGS))
class SubmittedAidReaderTests(SubmittedAidReaderFixture, TestCase):
    def test_signed_annual_plan_publishes_scoped_revisions_and_renders_history(self):
        year = AcademicYear.objects.create(school=self.school, name="Next fictional year",
            start_date=self.year.start_date + timedelta(days=366), end_date=self.year.end_date + timedelta(days=366))
        url = reverse("jireh_workspace_school_plan", args=(self.school.pk, year.pk))
        first_url = reverse("jireh_workspace_school_plan_history", args=(self.school.pk, year.pk, 1))
        second_url = reverse("jireh_workspace_school_plan_history", args=(self.school.pk, year.pk, 2))
        plan_url = reverse("jireh_workspace_school_plan", args=(self.school.pk, self.year.pk))
        scopes = (*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, (self.school.pk, self.household.pk, year.pk))
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=scopes):
            self.assertContains(self.get(self.director_client, plan_url), "published school policy pins")
            page = self.get(self.director_client, url)
            self.assertContains(page, "Publish annual plan")
            self.assertIn("no-store", page["Cache-Control"])
            fields = {**page.context["school_plan_form"].initial, "postal_code": "15145", "budget": "250000.00",
                "required_fee": "500.00", "sibling_discount": "10.25", "confirmed": "yes",
                "plan-band-TOTAL_FORMS": 1, "plan-band-INITIAL_FORMS": 0,
                "plan-band-MIN_NUM_FORMS": 1, "plan-band-MAX_NUM_FORMS": 32,
                "plan-band-0-code": "elementary", "plan-band-0-label": "K–5", "plan-band-0-capacity": 120,
                "plan-band-0-enrolled": 100, "plan-band-0-tuition": "12243.89"}
            for broken in ({"plan-band-0-enrolled": 121}, {"budget": "-0.01"}, {"budget": ["5", "6"]}):
                self.assertEqual(self.html_post(url, fields | broken).status_code, 400)
            self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
            self.assertEqual(self.html_post(url, fields, client=self.family_client).status_code, 403)
            self.assertEqual(self.html_post(url, fields).url, first_url)
            self.assertEqual(self.html_post(url, fields).url, first_url)
            self.assertEqual(self.html_post(url, fields | {"budget": "270000"}).status_code, 409)
            self.assertEqual(self.html_post(url, fields | {"action_id": uuid4()}).status_code, 409)
            successor = fields | {"action_id": uuid4(), "expected_revision": 1, "budget": "260000",
                "plan-band-INITIAL_FORMS": 1}
            self.assertEqual(self.html_post(url, successor).url, second_url)
            self.assertEqual(self.html_post(first_url, fields).status_code, 405)
            self.assertContains(self.get(self.director_client, first_url), "$250,000.00")
            self.assertContains(self.get(self.director_client, first_url), second_url)
            self.assertContains(self.get(self.director_client, second_url), "$260,000.00")
            plans = FictionalSchoolPlanRevision.objects.filter(academic_year=year).order_by("revision")
            self.assertEqual(list(plans.values_list("created_by_id", "revision")), [(self.actor.pk, 1), (self.actor.pk, 2)])
            plan = plans.last().as_plan()
            self.assertEqual((plan.sibling_discount_bps, plan.grade_bands[0].tuition_cents), (1025, 1224389))
            with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=False):
                self.assertEqual(self.get(self.director_client, url).status_code, 404)
        self.assertEqual(self.get(self.director_client, url).status_code, 404)

    def test_signed_first_policy_requires_explicit_payload_and_latest_plan(self):
        from .submitted_aid import publish_school_plan
        from .submitted_aid_policy import policy_digest

        year = AcademicYear.objects.create(school=self.school, name="Next fictional policy year",
            start_date=self.year.start_date + timedelta(days=366), end_date=self.year.end_date + timedelta(days=366))
        scope = dict(user=self.actor, school_id=self.school.pk, academic_year_id=year.pk)
        url = reverse("jireh_workspace_school_policy", args=(self.school.pk, year.pk))
        historical = reverse("jireh_workspace_school_policy_history", args=(self.school.pk, year.pk, 1))
        scopes = (*settings.JIREH_FINANCIAL_FIXTURE_SCOPES, (self.school.pk, self.household.pk, year.pk))
        with self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=scopes):
            self.assertNotContains(self.get(self.director_client, url), "Publish first policy")
            first = publish_school_plan(**scope, action_id=uuid4(), expected_revision=0, plan=self.plan.as_plan())
            page = self.get(self.director_client, url)
            self.assertContains(page, "Publish first policy")
            self.assertIn("no-store", page["Cache-Control"])
            fields = {**page.context["initial_policy_form"].initial, "version": "first-fictional-policy",
                      "policy_payload": json.dumps(self.payload), "confirmed": "yes"}
            self.assertEqual(fields["plan_id"], first.pk)
            for malformed in ("{}", "[]", '{"schema": 1, "schema": 2}', '{"value": NaN}', "{"):
                self.assertEqual(self.html_post(url, fields | {"policy_payload": malformed}).status_code, 400)
            self.assertEqual(self.html_post(url, fields | {"version": ["first", "second"]}).status_code, 400)
            self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
            self.assertEqual(self.html_post(url, fields, client=self.family_client).status_code, 403)
            latest = publish_school_plan(**scope, action_id=uuid4(), expected_revision=1,
                plan=replace(self.plan.as_plan(), annual_aid_budget_cents=self.plan.as_plan().annual_aid_budget_cents + 100))
            self.assertEqual(self.html_post(url, fields).status_code, 409)
            self.assertFalse(SyntheticAidPolicyRevision.objects.filter(academic_year=year).exists())
            current = self.get(self.director_client, url)
            fields = fields | current.context["initial_policy_form"].initial
            self.assertEqual(fields["plan_id"], latest.pk)
            self.assertEqual(self.html_post(url, fields).status_code, 302)
            self.assertEqual(self.html_post(url, fields).status_code, 302)
            self.assertEqual(self.html_post(url, fields | {"action_id": uuid4()}).status_code, 409)
            row = SyntheticAidPolicyRevision.objects.get(academic_year=year)
            self.assertEqual((row.revision, row.plan_id, row.created_by_id, row.policy_payload, row.policy_sha256),
                             (1, latest.pk, self.actor.pk, self.payload, policy_digest(self.payload)))
            self.assertContains(self.get(self.director_client, url), "Pinned annual school plan")
            self.assertNotContains(self.get(self.director_client, url), "Publish first policy")
            self.assertEqual(self.html_post(historical, fields).status_code, 405)
            self.assertContains(self.get(self.director_client, historical), "Historical policy")
            foreign = reverse("jireh_workspace_school_policy", args=(self.other_school.pk, self.other_year.pk))
            self.assertEqual(self.html_post(foreign, fields).status_code, 403)

    def test_signed_policy_limit_publication_preserves_plan_and_history(self):
        url = reverse("jireh_workspace_school_policy", args=(self.school.pk, self.year.pk))
        history = reverse("jireh_workspace_school_policy_history", args=(self.school.pk, self.year.pk, 1))
        workload = self.get(self.director_client, reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk)))
        self.assertContains(workload, "Manage school aid policy")
        page = self.get(self.director_client, url)
        self.assertContains(page, "Revision 1")
        self.assertContains(page, "Pinned annual school plan")
        self.assertContains(page, "Publish policy revision")
        self.assertIn("no-store", page["Cache-Control"])
        fields = {**page.context["school_policy_form"].initial, "version": "fixture-policy-v2",
                  "student_award_cap_cents": "9000.00", "confirmed": "yes"}
        self.assertEqual(self.get(self.family_client, url).status_code, 403)
        self.assertEqual(self.html_post(url, fields, client=self.family_client).status_code, 403)
        self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
        self.assertEqual(self.html_post(url, fields | {"student_award_cap_cents": "-1"}).status_code, 400)
        self.assertEqual(self.html_post(url, fields | {"base_policy_sha256": "0" * 64}).status_code, 409)
        self.assertEqual(self.html_post(url, fields | {"plan_id": str(uuid4())}).status_code, 400)
        self.assertEqual(self.html_post(url, fields).status_code, 302)
        updated = SyntheticAidPolicyRevision.objects.get(school=self.school, academic_year=self.year, revision=2)
        expected = deepcopy(self.payload)
        expected["limits"]["student_award_cap_cents"] = 900000
        self.assertEqual(updated.policy_payload, expected)
        self.assertEqual(updated.plan_id, self.plan.pk)
        self.assertEqual(self.html_post(url, fields).status_code, 302)
        self.assertEqual(self.html_post(url, fields | {"action_id": str(uuid4()), "version": "stale"}).status_code, 409)
        self.assertEqual(SyntheticAidPolicyRevision.objects.filter(school=self.school, academic_year=self.year).count(), 2)
        self.policy_record.refresh_from_db()
        self.assertEqual(self.policy_record.policy_payload, self.payload)
        self.assertContains(self.get(self.director_client, url), "Revision 2")
        historic = self.get(self.director_client, history)
        self.assertContains(historic, "Historical policy")
        self.assertNotContains(historic, "Publish policy revision")
        self.assertEqual(self.html_post(history, fields).status_code, 405)
        for missing in (0, 3, 2147483648):
            self.assertEqual(self.get(self.director_client, reverse("jireh_workspace_school_policy_history",
                             args=(self.school.pk, self.year.pk, missing))).status_code, 404)
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=False):
            self.assertEqual(self.get(self.director_client, url).status_code, 404)
            self.assertEqual(self.html_post(url, fields).status_code, 404)
        foreign = reverse("jireh_workspace_school_policy", args=(self.other_school.pk, self.other_year.pk))
        self.assertEqual(self.get(self.director_client, foreign).status_code, 403)
        self.assertEqual(self.html_post(foreign, fields).status_code, 403)
        permission = Permission.objects.get(content_type__app_label="financial_aid",
            codename="configure_synthetic_aid_policy")
        self.actor.user_permissions.remove(permission)
        self.assertEqual(self.get(self.director_client, url).status_code, 403)
        self.assertEqual(self.html_post(url, fields).status_code, 403)

    def test_five_bucket_recommendations_decisions_and_adjustments_match_across_views(self):
        initial = self.get(self.director_client, self.case_url(page=True))
        self.assertContains(initial, "Record submitted assessment")
        self.assertContains(initial, "No submitted aid assessment has been recorded.")
        assessment = self.http_assessment()
        detail = self.get(self.director_client, self.aid_url("submitted_assessment", assessment.pk))
        for text in ("Marketing/enrollment", "$0.00", "Current assessment", "Jordan Bennett"):
            self.assertContains(detail, text)
        before = self.case_data()
        self.assertEqual(before["recommended_total_cents"], 145000)
        self.assertEqual(before["approved_total_cents"], 0)
        self.assertIsNone(before["students"][0]["buckets"][0]["amount_cents"])
        self.assertContains(self.get(self.family_client, self.family()), "No decisions recorded")
        for bucket, amount in (("need", "400.00"), ("mission", "100.00"), ("marketing", "0.00"),
                              ("merit", "150.00"), ("hardship", "200.00")):
            self.http_decision(assessment, bucket=bucket, amount=amount)
        self.assert_crossview_total(85000, "$850.00")
        self.assertEqual(self.case_data()["students"][0]["buckets"][2]["amount_cents"], 0)
        adjusted = self.http_decision(assessment, revision=1, amount="300.00")
        self.assertEqual(adjusted.revision, 2)
        self.assert_crossview_total(75000, "$750.00")
        after = self.case_data()
        self.assertEqual(after["recommended_total_cents"], 145000)
        self.assertEqual(len(after["history"]), 6)
        self.assertEqual(after["history"][-1]["kind"], "ADJUSTMENT")
        self.assertFalse(after["history"][0]["current"])
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 6)
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=False):
            self.assert_crossview_total(75000, "$750.00")
            page = self.get(self.director_client, self.case_url(page=True))
            self.assertNotContains(page, "Record submitted assessment")
            self.assertNotContains(page, "Adjust decision</a>")
            self.assertEqual(self.html_post(self.aid_url("record_submitted_assessment"), self.assessment_fields()).status_code, 404)
            self.assertEqual(self.html_post(self.decision_url(assessment),
                self.decision_fields(assessment, revision=2)).status_code, 404)
            self.assertEqual(self.get(self.director_client, self.aid_url("submitted_assessment", assessment.pk)).status_code, 200)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertFalse(FictionalNeedDecision.objects.exists())
        self.assertFalse(SyntheticAidOffer.objects.exists())

    def test_unresolved_evidence_is_unavailable_and_cannot_be_recorded_as_zero_aid(self):
        older = self.http_assessment()
        student = self.aid_fixture.students[0]
        buckets = tuple(replace(row, state="unverified", basis_cents=None, verified_at=None, verified_by_user_id=None)
                        if row.bucket == "merit" else row for row in student.buckets)
        unresolved = replace(self.aid_fixture, fixture_id=uuid4(), fixture_revision=2,
                             students=(replace(student, buckets=buckets),))
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={unresolved.fixture_id: unresolved}):
            assessment = self.http_assessment(fixture=unresolved)
        case = self.case_data()
        self.assertIsNone(case["recommended_total_cents"])
        self.assertTrue(all(row["recommendation_cents"] is None for row in case["students"][0]["buckets"]))
        page = self.get(self.director_client, self.aid_url("submitted_assessment", assessment.pk))
        self.assertContains(page, "unverified")
        self.assertContains(page, "unavailable amounts are not zero")
        self.assertEqual(self.html_post(self.decision_url(assessment), self.decision_fields(assessment, amount="0.00")).status_code, 409)
        self.assertEqual(self.html_post(self.decision_url(older), self.decision_fields(older)).status_code, 409)
        self.assertContains(self.get(self.director_client, self.aid_url("submitted_assessment", older.pk)),
                            "Historical / stale assessment")
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_displayed_fixture_choice_binds_revision_and_exact_content(self):
        page = self.get(self.director_client, self.case_url(page=True))
        form = page.context["submitted_assessment_form"]
        displayed = form.fields["fixture_id"].widget.choices[1][0]
        fields = self.assessment_fields(action_id=str(form.initial["action_id"]), fixture_id=displayed)
        student = self.aid_fixture.students[0]
        changed_content = replace(self.aid_fixture, students=(replace(student, buckets=(
            student.buckets[0], replace(student.buckets[1], basis_cents=20000), *student.buckets[2:])),))
        for replacement in (replace(self.aid_fixture, fixture_revision=2), changed_content):
            with self.subTest(revision=replacement.fixture_revision), self.settings(
                    JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={replacement.fixture_id: replacement}):
                response = self.html_post(self.aid_url("record_submitted_assessment"), fields)
                self.assertContains(response, "Reload the case", status_code=409)
                self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={changed_content.fixture_id: changed_content}):
            reloaded = self.get(self.director_client, self.case_url(page=True))
            fresh = reloaded.context["submitted_assessment_form"].fields["fixture_id"].widget.choices[1][0]
            self.assertNotEqual(fresh, displayed)
            accepted_action = str(uuid4())
            assessment = self.http_assessment(action_id=accepted_action, fixture_id=fresh)
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_FIXTURES={}):
            retry = self.html_post(self.aid_url("record_submitted_assessment"),
                self.assessment_fields(action_id=accepted_action, fixture_id=fresh))
            self.assertEqual(retry.status_code, 302, retry.content)
            self.assertEqual(retry.url, self.aid_url("submitted_assessment", assessment.pk))
        self.assertEqual(assessment.result_payload["students"][0]["buckets"][1]["recommendation_cents"], 20000)
        self.assertEqual(SyntheticSubmittedAssessment.objects.count(), 1)

    def test_unconfigured_authorized_year_retains_director_workload(self):
        year = AcademicYear.objects.create(school=self.school, name="2027-28",
            start_date=date(2027, 8, 1), end_date=date(2028, 6, 30))
        with patch("jireh.financial_aid.submitted_aid.read_school_aid_totals") as summary:
            page = self.get(self.director_client, reverse("jireh_workspace_director", args=(self.school.pk, year.pk)))
        self.assertContains(page, "Director workload")
        self.assertContains(page, "2027-28")
        self.assertNotContains(page, 'id="submitted-aid-school-total"')
        summary.assert_not_called()

    def test_valid_policy_ceiling_failure_is_recoverable_without_an_assessment(self):
        policy = deepcopy(self.payload)
        policy["limits"]["student_review_ceiling_cents"] = 100000
        self.next_policy(policy)
        response = self.html_post(self.aid_url("record_submitted_assessment"), self.assessment_fields())
        self.assertContains(response, "Reload the case", status_code=409)
        self.assertNotContains(response, "submitted_aid_", status_code=409)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
        self.next_policy(self.payload)
        assessment = self.http_assessment()
        self.assertTrue(assessment.result_payload["ready"])
        self.assertEqual(self.case_data()["recommended_total_cents"], 145000)

    def test_withdrawal_retains_allocations_until_explicit_authorized_zero_release(self):
        assessment = self.http_assessment()
        self.http_decision(assessment)
        self.actor.user_permissions.add(Permission.objects.get(codename="review_synthetic_submission_amendment"))
        withdrawal = request_withdrawal(**self.scope, action_id=uuid4(), expected_base_version=1,
            confirmed=True, reason="FICTIONAL household withdrawal request.")
        review_amendment_request(reviewer=self.actor, school_id=self.school.pk, academic_year_id=self.year.pk,
            application_id=self.draft.pk, request_id=withdrawal.pk, action_id=uuid4(), expected_base_version=1,
            outcome="APPROVED", reason="FICTIONAL withdrawal reviewed.")
        self.assert_crossview_total(40000, "$400.00")
        case = self.case_data()
        self.assertTrue(case["withdrawn"])
        self.assertTrue(case["assessment"]["stale"])
        self.assertIsNone(case["recommended_total_cents"])
        self.assertFalse(case["students"][0]["buckets"][0]["can_decide"])
        self.assertTrue(case["students"][0]["buckets"][0]["can_release"])
        release = self.get(self.director_client, self.decision_url(assessment))
        self.assertContains(release, "historical assessment permits only an explicit zero release")
        self.assertEqual(self.html_post(self.decision_url(assessment),
            self.decision_fields(assessment, revision=1, amount="0.01")).status_code, 409)
        self.http_decision(assessment, revision=1, amount="0.00")
        self.assert_crossview_total(0, "$0.00")
        self.assertEqual(self.case_data()["history"][-1]["kind"], "RELEASE")
        self.assertFalse(self.case_data()["students"][0]["buckets"][0]["can_release"])
        self.assertNotContains(self.get(self.director_client, self.decision_url(assessment)),
                               "Record fictional school decision</button>")
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 2)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_strict_forms_separate_authority_scope_and_self_review_denials(self):
        assess_permission = Permission.objects.get(codename="assess_synthetic_submitted_aid")
        decide_permission = Permission.objects.get(codename="decide_synthetic_student_aid")
        url = self.aid_url("record_submitted_assessment")
        fields = self.assessment_fields()
        self.assertEqual(self.html_post(url, fields, csrf=False).status_code, 403)
        self.assertEqual(self.html_post(url, fields, client=self.family_client).status_code, 403)
        for value in ("no", "0", "false", "on", ["yes", "no"]):
            self.assertEqual(self.html_post(url, {**fields, "confirmed": value}).status_code, 400)
        for field in ("verified", "basis_cents", "remaining_budget_cents"):
            self.assertEqual(self.html_post(url, {**fields, field: "1"}).status_code, 400)
        self.assertEqual(self.html_post(url, {**fields, "fixture_id": str(uuid4())}).status_code, 400)
        self.assertEqual(self.html_post(self.aid_url("record_submitted_assessment", school=self.other_school, year=self.other_year), fields).status_code, 403)
        self.actor.user_permissions.remove(assess_permission)
        self.assertEqual(self.html_post(url, fields).status_code, 403)
        self.actor.user_permissions.add(assess_permission)
        assessment = self.http_assessment()
        decision_url, fields = self.decision_url(assessment), self.decision_fields(assessment)
        self.assertEqual(self.html_post(decision_url, fields, csrf=False).status_code, 403)
        for value in ("no", "0", "false", "on", ["yes", "no"]):
            self.assertEqual(self.html_post(decision_url, {**fields, "confirmed": value}).status_code, 400)
        self.assertEqual(self.html_post(decision_url, {**fields, "reason": " "}).status_code, 400)
        self.assertEqual(self.html_post(decision_url, {**fields, "selection_id": str(uuid4())}).status_code, 400)
        self.assertEqual(self.get(self.director_client, self.decision_url(assessment, selection=uuid4())).status_code, 404)
        self.actor.user_permissions.remove(decide_permission)
        self.assertEqual(self.html_post(decision_url, fields).status_code, 403)
        self.actor.user_permissions.add(decide_permission)
        own_grant = HouseholdAccess.objects.create(user=self.actor, household=self.household)
        self.assertEqual(self.html_post(url, self.assessment_fields()).status_code, 403)
        self.assertEqual(self.html_post(decision_url, fields).status_code, 403)
        own_grant.is_active = False
        own_grant.save(update_fields=["is_active", "updated_at"])
        self.grant.is_active = False
        self.grant.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(self.get(self.director_client, self.case_url()).status_code, 403)
        HouseholdAccess.objects.filter(user=self.parent, household=self.household).update(is_active=False)
        self.assertIn(self.get(self.family_client, self.family()).status_code, (403, 404))
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_evidence_failures_return_neutral_unavailable_responses(self):
        for target, client, url in (
            ("read_director_aid_decisions", self.director_client, self.case_url()),
            ("read_family_aid_decisions", self.family_client, self.family()),
            ("read_school_aid_totals", self.director_client,
             reverse("jireh_workspace_director", args=(self.school.pk, self.year.pk))),
        ):
            with patch("jireh.financial_aid.submitted_aid." + target,
                       side_effect=SubmittedAidError("submitted_aid_integrity_failed")):
                response = self.get(client, url)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(b"integrity_failed", response.content)


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | core._SETTINGS))
class ThreeStudentSubmittedAidReaderTests(core.ThreeStudentFixtureMixin, SubmittedAidReaderFixture, TestCase):
    def assert_cost_policy_required(self):
        message = "Assessment is unavailable until the school records a cost policy covering every selected child."
        data = self.case_data()
        self.assertFalse(data["can_assess"])
        self.assertEqual(data["assessment_unavailable_reason"], "submitted_aid_household_cost_policy_required")
        for client, url in ((self.family_client, self.family()),
                            (self.director_client, self.case_url(page=True))):
            page = self.get(client, url)
            self.assertContains(page, message)
            self.assertNotContains(page, "Record submitted assessment")
        url = self.aid_url("record_submitted_assessment")
        denied = self.html_post(url, self.assessment_fields())
        self.assertContains(denied, message, status_code=409)
        self.assertNotContains(denied, "Reload the case", status_code=409)
        self.assertNotContains(denied, "submitted_aid_", status_code=409)
        self.assertEqual(self.html_post(url, self.assessment_fields(), client=self.family_client).status_code, 403)
        self.assertFalse(SyntheticSubmittedAssessment.objects.exists())

    def test_missing_or_two_student_policy_explains_why_assessment_is_unavailable(self):
        with patch("jireh.financial_aid.submitted_aid._policy_head", return_value=None):
            self.assert_cost_policy_required()
        legacy = deepcopy(self.payload)
        legacy.update(schema="synthetic-submitted-aid-policy-v1", calculation_version="synthetic-arithmetic-v1")
        legacy.pop("household_costs")
        self.next_policy(legacy)
        self.assert_cost_policy_required()
        self.next_policy(self.payload)
        self.assertTrue(self.case_data()["can_assess"])
        self.assertIsNone(self.case_data()["assessment_unavailable_reason"])
        self.assertContains(self.get(self.director_client, self.case_url(page=True)), "Record submitted assessment")

    def test_three_student_assessment_decisions_and_one_fee_survive_reader_reload(self):
        assessment = self.http_assessment()
        self.assertEqual(assessment.result_payload["schema"], "synthetic-submitted-assessment-v2")
        case = self.case_data()
        self.assertEqual({row["selection_id"] for row in case["students"]},
                         {str(selection.pk) for selection in self.selections})
        self.assertEqual(case["recommended_total_cents"], 435000)
        for selection in self.selections:
            response = self.html_post(self.decision_url(assessment, selection=selection.pk),
                self.decision_fields(assessment, selection_id=str(selection.pk), amount="100.00"))
            self.assertEqual(response.status_code, 302, response.content)
        self.assert_crossview_total(30000, "$300.00")
        self.assertEqual(len(self.case_data()["history"]), 3)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 3)
        self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 3)
        self.assertEqual(list(SyntheticPaymentEvent.objects.values_list("amount_cents", flat=True)), [5500])


@override_settings(**(financial.CustomerFinancialPortalTests._overridden_settings | core._SETTINGS))
class SubmittedAidRetryRouteTests(SubmittedAidReaderFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    def test_signed_assessment_rechecks_session_after_rollback_and_bounds_retries(self):
        from jireh.runtime import customer_financial_portal_urls as routes

        class DeadlockDetected(Exception):
            sqlstate = "40P01"

        original_save = SyntheticSubmittedAssessment.save
        original_authorize = routes._director_allowed
        url = self.aid_url("record_submitted_assessment")
        for failures, status, expected_session_counts in ((3, 409, [0, 0, 0]), (1, 302, [0, 0, 1])):
            with self.subTest(failures=failures):
                attempted_rows, session_counts = [], []

                def save_then_abort(row, *args, **kwargs):
                    original_save(row, *args, **kwargs)
                    attempted_rows.append(row.pk)
                    if len(attempted_rows) <= failures:
                        raise OperationalError("test deadlock") from DeadlockDetected()

                def check_signed_session(request, school_id):
                    session_counts.append(SyntheticSubmittedAssessment.objects.count())
                    return original_authorize(request, school_id)

                action = uuid4()
                with patch.object(SyntheticSubmittedAssessment, "save", save_then_abort), patch.object(
                        routes, "_director_allowed", check_signed_session):
                    response = self.html_post(url, self.assessment_fields(action_id=str(action)))
                self.assertEqual(response.status_code, status, response.content)
                self.assertEqual(session_counts, expected_session_counts)
                if status == 409:
                    self.assertContains(response, "retry the same action", status_code=409)
                    self.assertEqual(len(attempted_rows), 3)
                    self.assertFalse(SyntheticSubmittedAssessment.objects.exists())
                else:
                    self.assertEqual(len(attempted_rows), 2)
                    accepted = SyntheticSubmittedAssessment.objects.get()
                    self.assertEqual((accepted.action_id, accepted.pk), (action, attempted_rows[1]))
                    self.assertNotEqual(accepted.pk, attempted_rows[0])
                    self.assertEqual(response.url, self.aid_url("submitted_assessment", accepted.pk))
