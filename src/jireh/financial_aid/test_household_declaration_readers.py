"""Signed household declarations preserve scope and submitted history."""
from copy import deepcopy
from datetime import timedelta
from urllib.parse import urlencode
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from jireh.schools.grant_admin import revoke_household_access
from jireh.schools.models import Household, HouseholdAccess, Student
from jireh.schools.services import link_student_to_household
from . import test_amendment_readers as amendments
from . import test_customer_director_sessions as sessions
from . import test_customer_financial_portal as financial
from . import test_final_submission_readers as submitted
from . import test_submitted_aid_readers as policy_readers
from .annual_school_plan import FICTIONAL_15145_PLAN
from .models import (
    SyntheticAmendmentDecision, SyntheticAmendmentProposal, SyntheticAmendmentReceipt,
    SyntheticConsentReceipt, SyntheticFinalSubmission, SyntheticIntakeWindow,
    SyntheticPaymentEvent, SyntheticPendingPayment, SyntheticPrepaymentHandoff, SyntheticQuestionnaireDraft,
    SyntheticQuestionnaireEvent,
)
from .school_plan_revisions import record_fictional_school_plan
from .services import get_or_create_annual_draft, select_student_for_draft
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION
from .synthetic_consent import record_collection_consent
from .synthetic_questionnaire_storage import read_fictional_questionnaire
from .synthetic_settlement import record_fictional_payment_event


@override_settings(**{
    **submitted.FinalSubmissionReaderTests._overridden_settings,
    "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE": True,
})
class HouseholdDeclarationReaderTests(TestCase):
    # Reuse cryptographic/session fixtures without inheriting unrelated tests.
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
    director = submitted.FinalSubmissionReaderTests.director
    case_url = submitted.FinalSubmissionReaderTests.case_url
    request_fields = amendments.AmendmentReaderTests.request_fields
    review_url = amendments.AmendmentReaderTests.review_url
    review_request = amendments.AmendmentReaderTests.review

    def setUp(self):
        financial.CustomerFinancialPortalTests.setUp(self)
        self.child = Student.objects.create(school=self.school, first_name="Declared", last_name="Child")
        self.child_link = link_student_to_household(
            school_id=self.school.pk, household_id=self.household.pk, student_id=self.child.pk,
        )
        self.assertEqual(self.post(self.client, self.url("select", self.child.pk), {}, self.csrf()).status_code, 200)
        self.collect_consent()
        self.service_scope = dict(user=self.parent, school_id=self.school.pk,
            household_id=self.household.pk, academic_year_id=self.year.pk,
            key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)

    def _page(self, name="questionnaire", *extra):
        page = self.get(self.client, self.url(name, *extra))
        self.assertEqual(page.status_code, 200, page.content)
        return page

    def _post_form(self, name, payload, *extra, client=None, csrf=True, scope=None):
        client = client or self.client
        headers = {"HTTP_HOST": sessions.RP, "HTTP_ORIGIN": sessions.ORIGIN}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf(client)
        return client.post(self.url(name, *extra, scope=scope), urlencode(payload, doseq=True),
            content_type="application/x-www-form-urlencoded", secure=True, **headers)

    def _fields(self, page, revision=0):
        fields = self.rows(revision, value="50.00")
        fields["policy_sha256"] = page.context["revision_form"]["policy_sha256"].value()
        school_form = page.context["school_question_form"]
        fields.update({field.html_name: field.value() or "" for field in school_form})
        return fields

    def _declarations(self, page):
        choices = page.context["questionnaire_groups"][0]["formset"].forms[0].fields["member"].choices
        members = [value for value, _ in choices]
        self.assertEqual(len(members), 2)
        fields = {"household-TOTAL_FORMS": 2, "household-INITIAL_FORMS": 2,
                  "household-MIN_NUM_FORMS": 2, "household-MAX_NUM_FORMS": 2}
        rows = [
            {"member_id": members[0], "role": "ADULT", "relationship": "PARENT_GUARDIAN",
             "resides_in_household": True, "financial_contributor": False, "student_link_id": None},
            {"member_id": members[1], "role": "STUDENT", "relationship": "CHILD_DEPENDENT",
             "resides_in_household": False, "financial_contributor": False,
             "student_link_id": str(self.child_link.pk)},
        ]
        for index, row in enumerate(rows):
            for name, value in row.items():
                fields[f"household-{index}-{name}"] = (
                    "yes" if value is True else "no" if value is False else value or ""
                )
        return fields, rows

    def _read(self):
        return read_fictional_questionnaire(**self.service_scope)

    def _snapshot(self):
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        return row, (row.revision, bytes(row.ciphertext),
                     SyntheticQuestionnaireEvent.objects.filter(questionnaire=row).count())

    def _assert_snapshot_unchanged(self, expected):
        self.assertEqual(self._snapshot()[1], expected)

    def _save_declarations(self):
        page = self._page()
        declarations, expected = self._declarations(page)
        response = self._post_form("questionnaire", self._fields(page) | declarations)
        self.assertEqual(response.status_code, 302, response.context and response.context.get("questionnaire_error"))
        return expected

    def _prepare_settled_submission(self):
        with self.settings(JIREH_SYNTHETIC_SUBMISSION_ONLY=True):
            record_fictional_school_plan(user=self.actor, school_id=self.school.pk,
                academic_year_id=self.year.pk, plan=FICTIONAL_15145_PLAN)
        now = timezone.now()
        SyntheticIntakeWindow.objects.create(academic_year=self.year, version=1,
            opens_at=now - timedelta(hours=1), closes_at=now + timedelta(hours=1))
        self.assertEqual(self.upload(financial._ALLOWED_FIXTURES[0]).status_code, 200)
        state = self._page("review").context["review"]
        self.assertEqual(state["reasons"], [])
        digest = state["digest"]
        self.assertEqual(self._post_form("review", {"state_digest": digest, "reviewed": "yes"}).status_code, 302)
        collection = SyntheticConsentReceipt.objects.get(application=self.draft, review__isnull=True)
        self.assertEqual(self._post_form("consent", {
            "action": "review", "action_id": str(uuid4()), "collection_id": str(collection.pk),
            "state_digest": digest, "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
            "accuracy_version": ACCURACY_VERSION, "accuracy_affirmed": "yes",
        }).status_code, 302)
        self.assertEqual(self._post_form("prepayment_handoff", {
            "state_digest": digest, "handed_off": "yes", "notice_version": "fictional-handoff-v1",
        }).status_code, 302)
        handoff = SyntheticPrepaymentHandoff.objects.get(confirmation__questionnaire__application=self.draft)
        self.assertEqual(self._post_form("consent", {
            "action": "prepare", "handoff_id": str(handoff.pk), "confirmed": "yes",
        }).status_code, 302)
        attempt = SyntheticPendingPayment.objects.get(application=self.draft)
        record_fictional_payment_event(attempt_id=attempt.pk, event_key=uuid4(),
            kind="SETTLED", amount_cents=5500, currency="USD")
        return {"action_id": str(uuid4()), "state_digest": digest, "confirmed": "yes"}

    def test_declarations_save_resume_and_review_preserve_explicit_false(self):
        page = self._page()
        self.assertFalse(SyntheticQuestionnaireDraft.objects.filter(application=self.draft).exists())
        declarations, expected = self._declarations(page)
        historical_child = Student.objects.create(school=self.school, first_name="Historical", last_name="Link")
        historical_link = link_student_to_household(school_id=self.school.pk,
            household_id=self.household.pk, student_id=historical_child.pk)
        saved_link_id = str(historical_link.pk)
        declarations["household-1-student_link_id"] = saved_link_id
        expected[1]["student_link_id"] = saved_link_id
        response = self._post_form("questionnaire", self._fields(page) | declarations)
        self.assertEqual(response.status_code, 302, response.content)
        revision, answers = self._read()
        self.assertEqual(revision, 1)
        self.assertEqual(answers["household"], {"members": expected})
        self.assertEqual(answers["income"][0]["contributor_id"], expected[0]["member_id"])
        self.assertIs(answers["household"]["members"][0]["financial_contributor"], False)
        row, saved = self._snapshot()
        self.assertNotIn(b"PARENT_GUARDIAN", bytes(row.ciphertext))
        resumed = self._page()
        formset = resumed.context["household_formset"]
        self.assertEqual(formset.forms[0]["financial_contributor"].value(), "no")
        self.assertEqual(formset.forms[1]["resides_in_household"].value(), "no")
        self.assertEqual(formset.forms[1]["student_link_id"].value(), saved_link_id)
        review = self._page("review")
        self.assertEqual(len(review.context["review"]["household_members"]), 2)
        self.assertContains(review, "Household member 1 (Adult)")
        self.assertContains(review, "Household member 2 (Student)")
        self._assert_snapshot_unchanged(saved)
        self.assertEqual(HouseholdAccess.objects.filter(household=self.household).count(), 1)
        # An unselected link can disappear; the saved declaration remains historical.
        historical_link.delete()
        history = self._page()
        forms = history.context["household_formset"].forms
        self.assertEqual(forms[1]["student_link_id"].value(), saved_link_id)
        self.assertIn(saved_link_id, [value for value, _ in forms[1].fields["student_link_id"].choices])
        self.assertNotIn(saved_link_id, [value for value, _ in forms[0].fields["student_link_id"].choices])
        self.assertContains(history, "Saved student link: " + saved_link_id)
        self._assert_snapshot_unchanged(saved)
        resave = self._fields(history, revision=1) | declarations
        self.assertEqual(self._post_form("questionnaire", resave).status_code, 302)
        self.assertEqual(self._read(), (2, answers))
        _, preserved = self._snapshot()
        transferred = self._fields(self._page(), revision=2) | declarations | {
            "household-0-student_link_id": saved_link_id, "household-1-student_link_id": "",
        }
        self.assertEqual(self._post_form("questionnaire", transferred).status_code, 400)
        self._assert_snapshot_unchanged(preserved)

    def test_invalid_declarations_cannot_replace_saved_members(self):
        self._save_declarations()
        page = self._page()
        declarations, members = self._declarations(page)
        fields = self._fields(page, revision=1) | declarations
        _, saved = self._snapshot()
        separate = Household.objects.create(school=self.school, name="Separate linked household")
        wrong_link = link_student_to_household(school_id=self.school.pk,
            household_id=separate.pk, student_id=self.child.pk)
        other_child = Student.objects.create(school=self.other_school, first_name="Other", last_name="School")
        other_link = link_student_to_household(school_id=self.other_school.pk,
            household_id=self.other_household.pk, student_id=other_child.pk)
        invalid = [
            ("forged member", fields | {"household-0-member_id": str(uuid4())}),
            ("duplicate member", fields | {"household-1-member_id": members[0]["member_id"]}),
            ("reordered members", fields | {"household-0-member_id": members[1]["member_id"],
                                           "household-1-member_id": members[0]["member_id"]}),
            ("removed row", fields | {"household-TOTAL_FORMS": 1, "household-INITIAL_FORMS": 1}),
            ("additional row", fields | {"household-TOTAL_FORMS": 3}),
            ("delete control", fields | {"household-0-DELETE": "on"}),
            ("unknown role", fields | {"household-0-role": "OWNER"}),
            ("unknown relationship", fields | {"household-0-relationship": "ROOMMATE"}),
            ("undeclared identity field", fields | {"household-0-full_name": "Unrequested name"}),
            ("student UUID instead of link", fields | {"household-1-student_link_id": str(self.child.pk)}),
            ("same child other household", fields | {"household-1-student_link_id": str(wrong_link.pk)}),
            ("other school link", fields | {"household-1-student_link_id": str(other_link.pk)}),
            ("duplicate member field", fields | {"household-0-member_id": [members[0]["member_id"]] * 2}),
        ]
        for name in ("resides_in_household", "financial_contributor"):
            key = f"household-0-{name}"
            invalid.extend((f"{name}: {value!r}", fields | {key: value})
                           for value in ("", "false", "true", "0", "1", "on", " no ", ["yes", "no"]))
            invalid.append((f"missing {name}", {key_: value for key_, value in fields.items() if key_ != key}))
        invalid.append(("partial second row", fields | {"household-1-relationship": ""}))
        invalid.append(("blank saved declarations", {
            key: "" if key.startswith("household-") and key.rsplit("-", 1)[-1] in
                {"role", "relationship", "resides_in_household", "financial_contributor", "student_link_id"}
            else value for key, value in fields.items()
        }))
        for label, payload in invalid:
            with self.subTest(case=label):
                self.assertEqual(self._post_form("questionnaire", payload).status_code, 400)
                self._assert_snapshot_unchanged(saved)
        self.assertEqual(self._read()[1]["household"], {"members": members})

    def test_csrf_revocation_and_shared_student_do_not_authorize_declarations(self):
        self._save_declarations()
        page = self._page()
        fields = self._fields(page, revision=1) | self._declarations(page)[0]
        _, saved = self._snapshot()
        self.assertEqual(self._post_form("questionnaire", fields, csrf=False).status_code, 403)
        separate = Household.objects.create(school=self.school, name="Shared-child separate household")
        other_parent = get_user_model().objects.create_user(username="declaration-other-parent", password=sessions.PASSWORD)
        HouseholdAccess.objects.create(household=separate, user=other_parent)
        link_student_to_household(school_id=self.school.pk, household_id=separate.pk, student_id=self.child.pk)
        other_client = Client(enforce_csrf_checks=True)
        self.assertEqual(self.login_family(other_client, account=other_parent).status_code, 200)
        self.assertEqual(self.get(other_client, self.url("questionnaire")).status_code, 404)
        self.assertEqual(self._post_form("questionnaire", fields, client=other_client).status_code, 404)
        self._assert_snapshot_unchanged(saved)
        revoke_household_access(actor=self.actor, school_id=self.school.pk,
            household_id=self.household.pk, subject_user_id=self.parent.pk)
        self.assertEqual(self.get(self.client, self.url("questionnaire")).status_code, 404)
        self.assertEqual(self._post_form("questionnaire", fields).status_code, 404)
        self._assert_snapshot_unchanged(saved)

    def test_stale_revision_cannot_undo_newer_declarations(self):
        self._save_declarations()
        page = self._page()
        fields = self._fields(page, revision=1) | self._declarations(page)[0]
        updated = fields | {"household-0-financial_contributor": "yes"}
        self.assertEqual(self._post_form("questionnaire", updated).status_code, 302)
        _, saved = self._snapshot()
        self.assertEqual(self._post_form("questionnaire", fields).status_code, 409)
        self._assert_snapshot_unchanged(saved)
        revision, answers = self._read()
        self.assertEqual(revision, 2)
        self.assertIs(answers["household"]["members"][0]["financial_contributor"], True)
        self.assertEqual(self._page().context["revision_form"]["policy_sha256"].value(), fields["policy_sha256"])

    def test_declaration_edit_invalidates_confirmed_submission_state(self):
        self._save_declarations()
        final_fields = self._prepare_settled_submission()
        before = self._page("review").context["review"]
        self.assertIsNotNone(before["confirmation"])
        page = self._page()
        edited = self._fields(page, revision=1) | self._declarations(page)[0]
        edited["household-0-resides_in_household"] = "no"
        self.assertEqual(self._post_form("questionnaire", edited).status_code, 302)
        current = self._page("review").context["review"]
        self.assertNotEqual(current["digest"], final_fields["state_digest"])
        self.assertIsNone(current["confirmation"])
        self.assertEqual(self._post_form("final_submission", final_fields).status_code, 409)
        self.assertFalse(SyntheticFinalSubmission.objects.filter(application=self.draft).exists())
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_final_submission_and_approved_correction_preserve_original_declarations(self):
        original_members = self._save_declarations()
        fields = self._prepare_settled_submission()
        self.assertEqual(self._post_form("final_submission", fields).status_code, 302)
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS jireh_final_commit_guard IMMEDIATE")
                cursor.execute("SET CONSTRAINTS jireh_final_commit_guard DEFERRED")
        original = SyntheticFinalSubmission.objects.get(application=self.draft)
        ciphertext = bytes(original.questionnaire_ciphertext)
        _, saved = self._snapshot()
        self.assertEqual(self._read()[1]["household"], {"members": original_members})
        self.assertContains(self._page(), "Household member 1 (Adult)")
        self.assertEqual(self._post_form("amendment_collection", {
            "action_id": str(uuid4()), "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
        }).status_code, 302)
        editor = self._page("amendment_editor")
        self.assertEqual(editor.context["household_formset"].forms[0]["financial_contributor"].value(), "no")
        correction = self.rows(1, value="50.00")
        correction.pop("revision")
        correction.update({field.html_name: field.value() or "" for field in editor.context["school_question_form"]})
        correction.update({field.html_name: field.value() for field in editor.context["correction_form"]})
        correction.update(self._declarations(editor)[0])
        correction.update({"household-0-role": "CONTRIBUTOR", "household-0-resides_in_household": "no",
                           "household-0-financial_contributor": "yes"})
        self.assertEqual(self._post_form("amendment_editor", correction).status_code, 302)
        proposal = SyntheticAmendmentProposal.objects.get(submission=original)
        self.assertContains(self._page("amendment_proposal", proposal.pk), "Household member 1 (Contributor)")
        self.assertEqual(self._post_form("amendment_proposal", self.request_fields(proposal), proposal.pk).status_code, 302)
        receipt = SyntheticAmendmentReceipt.objects.get(proposal=proposal, purpose="CORRECTION_REQUEST")
        reviewer = self.director()
        self.assertEqual(self.get(reviewer, self.review_url(receipt.pk)).status_code, 403)
        self.actor.user_permissions.add(Permission.objects.get(content_type__app_label="financial_aid",
            codename="review_synthetic_submission_amendment"))
        self.assertContains(self.get(reviewer, self.review_url(receipt.pk)), "Household member 1 (Contributor)")
        self.assertEqual(self.review_request(reviewer, receipt).status_code, 302)
        corrected = deepcopy(original_members)
        corrected[0].update(role="CONTRIBUTOR", resides_in_household=False, financial_contributor=True)
        self.assertEqual(self._read()[1]["household"], {"members": corrected})
        for name in ("review", "questionnaire"):
            self.assertContains(self._page(name), "Household member 1 (Contributor)")
        historical = self._page("original_submission")
        self.assertContains(historical, "Household member 1 (Adult)")
        self.assertNotContains(historical, "Household member 1 (Contributor)")
        original.refresh_from_db()
        self.assertEqual(bytes(original.questionnaire_ciphertext), ciphertext)
        self._assert_snapshot_unchanged(saved)
        self.assertEqual(SyntheticAmendmentDecision.objects.get(request=receipt).outcome, "APPROVED")
        self.assertEqual(SyntheticFinalSubmission.objects.filter(application=self.draft).count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)


@override_settings(**policy_readers.QuestionnairePolicyReaderTests._overridden_settings)
class PublishedHouseholdDeclarationReaderTests(policy_readers.SubmittedAidReaderFixture, TestCase):
    qurl = policy_readers.QuestionnairePolicyReaderTests.qurl
    questionnaire_fields = policy_readers.QuestionnairePolicyReaderTests.questionnaire_fields
    questionnaire_envelope = policy_readers.QuestionnairePolicyReaderTests.questionnaire_envelope
    declarations = HouseholdDeclarationReaderTests._declarations

    def setUp(self):
        super().setUp()
        self.household = Household.objects.create(school=self.school, name="Published-policy declaration household")
        HouseholdAccess.objects.create(user=self.parent, household=self.household)
        self.scope = dict(user=self.parent, school_id=self.school.pk, household_id=self.household.pk,
                          academic_year_id=self.year.pk)
        self.child_link = link_student_to_household(school_id=self.school.pk,
            household_id=self.household.pk, student_id=self.fixture["student_a1"].pk)
        self.draft = get_or_create_annual_draft(**self.scope)
        select_student_for_draft(**self.scope, student_id=self.fixture["student_a1"].pk)
        self.enterContext(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(
            *settings.JIREH_FINANCIAL_FIXTURE_SCOPES, (self.school.pk, self.household.pk, self.year.pk),
        )))
        record_collection_consent(**self.scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        self.questionnaire_payload = deepcopy(self.payload)
        self.questionnaire_payload["financial"].update(reporting_year=2025, balance_date="2025-12-31")
        self.next_policy(self.questionnaire_payload)

    def test_published_legacy_snapshot_upgrades_only_on_explicit_declarations(self):
        page = self.get(self.family_client, self.qurl())
        fields = self.questionnaire_fields(page)
        self.assertEqual(self.html_post(self.qurl(), fields, client=self.family_client).status_code, 302)
        row = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
        legacy = self.questionnaire_envelope(row)
        self.assertEqual(legacy["schema"], "fictional-questionnaire-policy-v2")
        self.assertNotIn("household", legacy["answers"])
        ciphertext = bytes(row.ciphertext)
        resumed = self.get(self.family_client, self.qurl())
        self.assertEqual(resumed.status_code, 200)
        self.assertIn(resumed.context["household_formset"].forms[0]["role"].value(), (None, ""))
        row.refresh_from_db()
        self.assertEqual(bytes(row.ciphertext), ciphertext)
        newer = deepcopy(self.questionnaire_payload)
        newer["financial"].update(reporting_year=2024, balance_date="2024-12-31")
        self.next_policy(newer)
        declarations, expected = self.declarations(resumed)
        fields = self.questionnaire_fields(resumed, revision=1) | declarations
        self.assertEqual(self.html_post(self.qurl(), fields, client=self.family_client).status_code, 302)
        row.refresh_from_db()
        upgraded = self.questionnaire_envelope(row)
        self.assertEqual(upgraded["schema"], "fictional-questionnaire-policy-v3")
        self.assertEqual(upgraded["member_ids"], [member["member_id"] for member in expected])
        self.assertEqual(upgraded["policy_sha256"], legacy["policy_sha256"])
        self.assertEqual(upgraded["policy_revision"], legacy["policy_revision"])
        self.assertEqual(upgraded["answers"]["household"], {"members": expected})
        self.assertEqual(upgraded["answers"]["income"], legacy["answers"]["income"])
        current = self.get(self.family_client, self.qurl())
        self.assertEqual(current.context["reporting_year"], 2025)
        # Older clients can save financial answers without silently erasing declarations.
        omitted = self.questionnaire_fields(current, revision=2)
        self.assertEqual(self.html_post(self.qurl(), omitted, client=self.family_client).status_code, 302)
        revision, answers = read_fictional_questionnaire(**self.scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertEqual(revision, 3)
        self.assertEqual(answers["household"], {"members": expected})
        row.refresh_from_db()
        preserved = self.questionnaire_envelope(row)
        self.assertEqual(preserved["member_ids"], upgraded["member_ids"])
        self.assertEqual(preserved["policy_sha256"], legacy["policy_sha256"])
        self.assertEqual(preserved["policy_revision"], legacy["policy_revision"])
