"""Signed family and separately authorized reviewer amendment journeys."""
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from jireh.schools.models import HouseholdAccess
from jireh.schools.workspace_questionnaire import fictional_questionnaire_policy
from . import test_customer_director_sessions as fixtures
from . import test_final_submission_readers as submitted
from .models import (
    AidApplication, FictionalNeedDecision, SyntheticAmendmentDecision, SyntheticAmendmentProposal,
    SyntheticAmendmentReceipt, SyntheticFinalSubmission, SyntheticPaymentEvent, SyntheticQuestionnaireDraft,
)
from .questionnaire_validation import QuestionnaireValidationError
from .submission_contract import ACCURACY_VERSION, SubmissionContractError, USE_CONSENT_VERSION


@override_settings(**{**submitted.FinalSubmissionReaderTests._overridden_settings,
                     "JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE": True})
class AmendmentReaderTests(TransactionTestCase):
    get = submitted.FinalSubmissionReaderTests.get
    post = submitted.FinalSubmissionReaderTests.post
    token = submitted.FinalSubmissionReaderTests.token
    route = submitted.FinalSubmissionReaderTests.route
    password = submitted.FinalSubmissionReaderTests.password
    begin = submitted.FinalSubmissionReaderTests.begin
    signed = submitted.FinalSubmissionReaderTests.signed
    verified = submitted.FinalSubmissionReaderTests.verified
    login_family = submitted.FinalSubmissionReaderTests.login_family
    family = submitted.FinalSubmissionReaderTests.family
    url = submitted.FinalSubmissionReaderTests.url
    csrf = submitted.FinalSubmissionReaderTests.csrf
    form = submitted.FinalSubmissionReaderTests.form
    rows = submitted.FinalSubmissionReaderTests.rows
    upload = submitted.FinalSubmissionReaderTests.upload
    collect_consent = submitted.FinalSubmissionReaderTests.collect_consent
    submit = submitted.FinalSubmissionReaderTests.submit
    director = submitted.FinalSubmissionReaderTests.director
    case_url = submitted.FinalSubmissionReaderTests.case_url

    def setUp(self):
        submitted.FinalSubmissionReaderTests.setUp(self)
        self.original = self.submit()
        self.review_permission = Permission.objects.get(
            content_type__app_label="financial_aid", codename="review_synthetic_submission_amendment",
        )

    def action_form(self, name, payload, *extra, csrf=True, scope=None):
        headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.csrf()
        return self.client.post(self.url(name, *extra, scope=scope), urlencode(payload),
                                content_type="application/x-www-form-urlencoded", secure=True, **headers)

    def collection(self):
        response = self.action_form("amendment_collection", {
            "action_id": str(uuid4()), "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
        })
        self.assertEqual(response.status_code, 302, response.content)
        return SyntheticAmendmentReceipt.objects.get(submission=self.original, purpose="COLLECTION")

    def proposal_fields(self, collection, *, base_version=1, income="50000.00", contributor=None):
        fields = self.rows(1, value="0.00")
        fields.pop("revision")
        fields.update({"action_id": str(uuid4()), "base_version": base_version, "collection_id": str(collection.pk),
                       "income-0-value": income, "income-0-period_end": "2026-12-31",
                       "assets-0-as_of_date": "2026-06-30", "liabilities-0-as_of_date": "2026-06-30"})
        if contributor is not None:
            fields["income-0-member"] = contributor
        return fields

    def proposal(self, collection, **kwargs):
        response = self.action_form("amendment_editor", self.proposal_fields(collection, **kwargs))
        self.assertEqual(response.status_code, 302, response.content)
        row = SyntheticAmendmentProposal.objects.order_by("-created_at").first()
        self.assertEqual(response.url, self.url("amendment_proposal", row.pk))
        return row

    def request_fields(self, proposal):
        return {"action_id": str(uuid4()), "state_digest": proposal.review_digest,
                "reason": "FICTIONAL correction of annual employment amount.", "reviewed": "yes",
                "use_version": USE_CONSENT_VERSION, "use_affirmed": "yes",
                "accuracy_version": ACCURACY_VERSION, "accuracy_affirmed": "yes"}

    def request_correction(self, proposal):
        response = self.action_form("amendment_proposal", self.request_fields(proposal), proposal.pk)
        self.assertEqual(response.status_code, 302, response.content)
        return SyntheticAmendmentReceipt.objects.get(proposal=proposal, purpose="CORRECTION_REQUEST")

    def request_withdrawal(self, *, base_version=1):
        response = self.action_form("amendment_withdrawal", {
            "action_id": str(uuid4()), "base_version": base_version,
            "reason": "FICTIONAL household no longer requests aid.", "confirmed": "yes",
        })
        self.assertEqual(response.status_code, 302, response.content)
        return SyntheticAmendmentReceipt.objects.filter(purpose="WITHDRAWAL_REQUEST").latest("created_at")

    def review_url(self, request_id=None, *, school=None, year=None):
        args = ((school or self.school).pk, (year or self.year).pk, self.draft.pk)
        return reverse("jireh_workspace_amendment_request" if request_id else "jireh_workspace_amendment_requests",
                       args=(*args, request_id) if request_id else args)

    def review(self, client, row, *, outcome="APPROVED", reason="FICTIONAL evidence reviewed.", csrf=True, confirmed="yes"):
        headers = {"HTTP_HOST": fixtures.RP, "HTTP_ORIGIN": fixtures.ORIGIN}
        if csrf:
            headers["HTTP_X_CSRFTOKEN"] = self.token(client)
        return client.post(self.review_url(row.pk), urlencode({
            "action_id": str(uuid4()), "base_version": row.base_version, "outcome": outcome,
            "reason": reason, "confirmed": confirmed,
        }), content_type="application/x-www-form-urlencoded", secure=True, **headers)

    def test_correction_approval_changes_effective_readers_and_preserves_original_history(self):
        collection = self.collection()
        _, contributors = fictional_questionnaire_policy(self.draft)
        proposal = self.proposal(collection, contributor=contributors[1][0])
        preview = self.get(self.client, self.url("amendment_proposal", proposal.pk))
        self.assertContains(preview, "$50,000.00")
        self.assertContains(preview, "Fictional contributor 2")
        self.assertContains(preview, "Send correction request")
        self.assertContains(self.get(self.client, self.url("review")), "$40,000.00")
        receipt = self.request_correction(proposal)
        self.assertContains(self.get(self.client, self.url("amendments")), "PENDING")
        self.assertContains(self.get(self.client, self.url("questionnaire")), "$40,000.00")
        reviewer = self.director()
        self.assertEqual(self.get(reviewer, self.review_url()).status_code, 403)
        ordinary = self.get(reviewer, self.case_url()).json()
        self.assertEqual(ordinary["effective_version"], 1)
        self.assertNotIn("FICTIONAL correction", str(ordinary))
        self.actor.user_permissions.add(self.review_permission)
        detail = self.get(reviewer, self.review_url(receipt.pk))
        self.assertContains(detail, "$50,000.00")
        self.assertContains(detail, "Fictional contributor 2")
        self.assertContains(detail, "FICTIONAL correction of annual employment amount.")
        self.assertEqual(self.review(reviewer, receipt).status_code, 302)
        effective = self.get(self.client, self.url("review"))
        self.assertContains(effective, "Effective submitted version 2")
        self.assertContains(effective, "$50,000.00")
        self.assertContains(effective, "Fictional contributor 2")
        self.assertContains(self.get(self.client, self.url("questionnaire")), "Fictional contributor 2")
        self.assertNotContains(effective, "$40,000.00")
        original = self.get(self.client, self.url("original_submission"))
        self.assertContains(original, "Original submitted version 1")
        self.assertContains(original, "$40,000.00")
        self.assertContains(original, "Fictional contributor 1")
        self.assertNotContains(original, "Fictional contributor 2")
        self.assertNotContains(original, "$50,000.00")
        case = self.get(reviewer, self.case_url()).json()
        self.assertEqual(case["effective_version"], 2)
        self.assertEqual(case["financial_evidence"]["need"]["effective_version"], 2)
        self.assertEqual(case["financial_evidence"]["need"]["questionnaire_revision"], 1)
        self.assertEqual(case["financial_evidence"]["need"]["unmet_tuition_cents"], 895900)
        with self.settings(JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE=False):
            history = self.get(self.client, self.url("amendments"))
            self.assertContains(history, "APPROVED")
            self.assertNotContains(history, "Prepare correction proposal")
            self.assertNotContains(history, "Request withdrawal</button>")
            self.assertContains(self.get(self.client, self.url("submission_version", 2)), "$50,000.00")
            self.assertContains(self.get(self.client, self.url("submission_version", 2)), "Fictional contributor 2")
            self.assertContains(self.get(self.client, self.url("original_submission")), "$40,000.00")
            self.assertEqual(self.action_form("amendment_withdrawal", {
                "action_id": str(uuid4()), "base_version": 2, "reason": "FICTIONAL request", "confirmed": "yes",
            }).status_code, 404)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticQuestionnaireDraft.objects.get(application=self.draft).revision, 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertFalse(FictionalNeedDecision.objects.exists())

    def test_withdrawal_remains_pending_until_review_and_then_preserves_history(self):
        receipt = self.request_withdrawal()
        reviewer = self.director()
        self.actor.user_permissions.add(self.review_permission)
        self.assertFalse(self.get(reviewer, self.case_url()).json()["withdrawn"])
        self.assertContains(self.get(self.client, self.url("amendments")), "PENDING")
        self.assertEqual(self.review(reviewer, receipt).status_code, 302)
        family = self.get(self.client, self.family())
        self.assertContains(family, "WITHDRAWN — history retained")
        self.assertContains(family, "Withdrawal approved")
        case = self.get(reviewer, self.case_url()).json()
        self.assertEqual(case["effective_version"], 2)
        self.assertTrue(case["withdrawn"])
        self.assertEqual(case["financial_evidence"]["need"]["status"], "withdrawn")
        self.assertContains(self.get(self.client, self.url("original_submission")), "$40,000.00")
        self.assertEqual(self.get(self.client, self.url("document_read", self.document_id)).status_code, 200)
        self.assertNotContains(self.get(self.client, self.url("amendments")), "Affirm collection for corrections")
        self.assertEqual(self.action_form("amendment_withdrawal", {
            "action_id": str(uuid4()), "base_version": 2, "reason": "FICTIONAL retry", "confirmed": "yes",
        }).status_code, 409)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)

    def test_stale_requests_can_be_rejected_but_cannot_replace_an_approved_version(self):
        collection = self.collection()
        first = self.request_correction(self.proposal(collection))
        second_proposal = self.proposal(collection, income="60000.00")
        second = self.request_correction(second_proposal)
        reviewer = self.director()
        self.actor.user_permissions.add(self.review_permission)
        self.assertEqual(self.review(reviewer, first).status_code, 302)
        stale = self.get(reviewer, self.review_url(second.pk))
        self.assertContains(stale, 'value="REJECTED"')
        self.assertNotContains(stale, 'value="APPROVED"')
        self.assertEqual(self.review(reviewer, second).status_code, 409)
        self.assertEqual(self.review(reviewer, second, outcome="REJECTED", reason="FICTIONAL prior version superseded.").status_code, 302)
        self.assertEqual(SyntheticAmendmentDecision.objects.get(request=second).outcome, "REJECTED")
        self.assertContains(self.get(self.client, self.url("review")), "$50,000.00")
        self.assertNotContains(self.get(self.client, self.url("review")), "$60,000.00")
        self.assertEqual(self.action_form("amendment_editor", self.proposal_fields(collection)).status_code, 409)
        self.assertEqual(self.get(reviewer, self.case_url()).json()["effective_version"], 2)

    def test_strict_forms_consent_scope_and_review_permission_fail_closed(self):
        self.assertEqual(self.get(self.client, self.url("amendment_editor")).status_code, 302)
        self.assertFalse(SyntheticAmendmentProposal.objects.exists())
        collection = self.collection()
        fields = self.proposal_fields(collection)
        self.assertEqual(self.action_form("amendment_editor", fields, csrf=False).status_code, 403)
        self.assertEqual(self.action_form("amendment_editor", {**fields, "document_id": str(uuid4())}).status_code, 400)
        proposal = self.proposal(collection)
        request_fields = self.request_fields(proposal)
        for missing in ("reason", "reviewed", "use_affirmed", "accuracy_affirmed"):
            invalid = {name: value for name, value in request_fields.items() if name != missing}
            self.assertEqual(self.action_form("amendment_proposal", invalid, proposal.pk).status_code, 400)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(purpose="CORRECTION_REQUEST").exists())
        receipt = self.request_correction(proposal)
        reviewer = self.director()
        self.actor.user_permissions.add(self.review_permission)
        self.assertEqual(self.review(reviewer, receipt, csrf=False).status_code, 403)
        self.assertEqual(self.review(reviewer, receipt, reason="  ").status_code, 400)
        self.assertEqual(self.get(reviewer, self.review_url(receipt.pk, school=self.other_school, year=self.other_year)).status_code, 403)
        self.actor.user_permissions.remove(self.review_permission)
        self.assertEqual(self.get(reviewer, self.review_url(receipt.pk)).status_code, 403)
        self.assertEqual(self.review(reviewer, receipt).status_code, 403)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())
        self.assertEqual(self.get(self.client, self.url("amendment_proposal", proposal.pk, scope=self.other_scope)).status_code, 404)
        HouseholdAccess.objects.filter(user=self.parent, household=self.household).update(is_active=False)
        self.assertIn(self.get(self.client, self.url("amendments")).status_code, (403, 404))

    def test_unavailable_evidence_is_neutral_and_scope_denials_are_preserved(self):
        self.assertEqual(self.get(self.client, self.url("submission_version", 99)).status_code, 404)
        reader = "jireh.financial_aid.synthetic_amendments.read_effective_family_submission"
        for failure in (SubmissionContractError("amendment_snapshot_integrity_failed"),
                        QuestionnaireValidationError("questionnaire_key_invalid"), OSError("private-object-key")):
            with patch(reader, side_effect=failure):
                response = self.get(self.client, self.url("amendments"))
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(str(failure).encode(), response.content)
        with patch("jireh.schools.workspace_amendments.snapshot_evidence",
                   side_effect=SubmissionContractError("submission_snapshot_integrity_failed")):
            self.assertEqual(self.get(self.client, self.url("original_submission")).status_code, 503)
        for failure, status in ((Http404(), 404), (PermissionDenied(), 403)):
            with patch(reader, side_effect=failure):
                self.assertEqual(self.get(self.client, self.url("amendments")).status_code, status)
        with patch("jireh.financial_aid.synthetic_amendments.request_withdrawal",
                   side_effect=QuestionnaireValidationError("questionnaire_key_invalid")):
            self.assertEqual(self.action_form("amendment_withdrawal", {
                "action_id": str(uuid4()), "base_version": 1, "reason": "FICTIONAL request", "confirmed": "yes",
            }).status_code, 503)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(purpose="WITHDRAWAL_REQUEST").exists())

    def test_required_affirmations_accept_only_the_rendered_checkbox_value(self):
        negatives = ("no", "0", "false", "on")
        collection_fields = {"action_id": str(uuid4()), "use_version": USE_CONSENT_VERSION}
        for value in negatives:
            self.assertEqual(self.action_form("amendment_collection", {
                **collection_fields, "use_affirmed": value,
            }).status_code, 400)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(purpose="COLLECTION").exists())
        collection = self.collection()
        proposal = self.proposal(collection)
        page = self.get(self.client, self.url("amendment_proposal", proposal.pk))
        self.assertContains(page, 'name="reviewed" value="yes"')
        for field in ("reviewed", "use_affirmed", "accuracy_affirmed"):
            for value in negatives:
                self.assertEqual(self.action_form("amendment_proposal", {
                    **self.request_fields(proposal), field: value,
                }, proposal.pk).status_code, 400)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(purpose="CORRECTION_REQUEST").exists())
        for value in negatives:
            self.assertEqual(self.action_form("amendment_withdrawal", {
                "action_id": str(uuid4()), "base_version": 1, "reason": "FICTIONAL request", "confirmed": value,
            }).status_code, 400)
            self.assertEqual(self.action_form("amendment_collection_withdrawal", {
                "receipt_id": str(collection.pk), "confirmed": value,
            }).status_code, 400)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(purpose="WITHDRAWAL_REQUEST").exists())
        collection.refresh_from_db()
        self.assertIsNone(collection.withdrawn_at)
        receipt = self.request_correction(proposal)
        self.actor.user_permissions.add(self.review_permission)
        reviewer = self.director()
        for value in negatives:
            self.assertEqual(self.review(reviewer, receipt, confirmed=value).status_code, 400)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())

    def test_collection_withdrawal_preserves_approval_and_stops_pending_corrections(self):
        collection = self.collection()
        first = self.request_correction(self.proposal(collection))
        self.actor.user_permissions.add(self.review_permission)
        reviewer = self.director()
        self.assertEqual(self.review(reviewer, first).status_code, 302)
        pending = self.request_correction(self.proposal(collection, base_version=2, income="60000.00"))
        history = self.get(self.client, self.url("amendments"))
        self.assertContains(history, "Withdraw correction collection consent")
        fields = {"receipt_id": str(collection.pk), "confirmed": "yes"}
        self.assertEqual(self.action_form("amendment_collection_withdrawal", fields, csrf=False).status_code, 403)
        self.assertEqual(self.action_form("amendment_collection_withdrawal", {
            **fields, "receipt_id": str(pending.pk),
        }).status_code, 409)
        self.assertEqual(self.action_form("amendment_collection_withdrawal", fields).status_code, 302)
        collection.refresh_from_db()
        self.assertIsNotNone(collection.withdrawn_at)
        history = self.get(self.client, self.url("amendments"))
        self.assertContains(history, "APPROVED")
        self.assertContains(history, "CONSENT_WITHDRAWN")
        self.assertContains(history, "Affirm collection for corrections")
        self.assertNotContains(history, "Prepare correction proposal")
        self.assertEqual(self.get(self.client, self.url("amendment_editor")).status_code, 302)
        detail = self.get(reviewer, self.review_url(pending.pk))
        self.assertContains(detail, "Collection consent withdrawn — approval unavailable")
        self.assertNotContains(detail, 'value="APPROVED"')
        self.assertEqual(self.review(reviewer, pending).status_code, 409)
        self.assertEqual(self.review(reviewer, pending, outcome="REJECTED").status_code, 302)
        self.assertContains(self.get(self.client, self.url("review")), "$50,000.00")
        self.assertNotContains(self.get(self.client, self.url("review")), "$60,000.00")
        self.assertContains(self.get(self.client, self.url("original_submission")), "$40,000.00")
        self.assertEqual(SyntheticAmendmentDecision.objects.get(request=first).applied_version, 2)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
