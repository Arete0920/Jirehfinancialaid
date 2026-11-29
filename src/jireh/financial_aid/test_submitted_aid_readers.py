"""Signed HTTP readers keep submitted recommendations and decisions distinct."""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from hashlib import sha256
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import Permission
from django.db import OperationalError
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from fido2.cose import ES256
from fido2.webauthn import AttestedCredentialData

from jireh.schools.models import AcademicYear, DirectorWebAuthnCredential, HouseholdAccess, SchoolStaffAccess
from . import test_customer_director_sessions as sessions
from . import test_customer_financial_portal as financial
from . import test_final_submission_readers as final_readers
from . import test_submitted_aid as core
from .models import (
    FictionalNeedDecision, SyntheticAidOffer, SyntheticPaymentEvent, SyntheticStudentAidDecision,
    SyntheticStudentAidDecisionAudit, SyntheticSubmittedAssessment,
)
from .submitted_aid import SubmittedAidError
from .submitted_aid_policy import canonical, fixture_json
from .synthetic_amendments import request_withdrawal, review_amendment_request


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
class SubmittedAidReaderTests(SubmittedAidReaderFixture, TestCase):
    def test_five_bucket_recommendations_decisions_and_adjustments_match_across_views(self):
        initial = self.get(self.director_client, self.case_url(page=True))
        self.assertContains(initial, "Record submitted assessment")
        self.assertContains(initial, "No submitted aid assessment has been recorded.")
        assessment = self.http_assessment()
        detail = self.get(self.director_client, self.aid_url("submitted_assessment", assessment.pk))
        for text in ("Marketing/enrollment", "$0.00", "Current assessment", "Jordan Sample"):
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
