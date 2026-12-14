"""Fictional corrections and reviewed withdrawal preserve submitted history."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import secrets
from threading import Barrier
from types import MethodType
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jireh.schools.grant_admin import revoke_household_access
from jireh.schools.models import HouseholdAccess, HouseholdStudent, SchoolStaffAccess

from . import test_final_submission as submission_fixture
from . import test_synthetic_settlement as settlement_fixture
from .models import (
    AidApplication, SyntheticAmendmentDecision, SyntheticAmendmentProposal,
    SyntheticAmendmentReceipt, SyntheticFinalSubmission, SyntheticPaymentEvent, SyntheticPendingPayment,
)
from .questionnaire_validation import QuestionnaireValidationError
from .services import get_or_create_annual_draft, select_student_for_draft
from .submission_contract import ACCURACY_VERSION, USE_CONSENT_VERSION, SubmissionContractError
from .synthetic_amendments import (
    amendment_review_authorized, list_amendment_requests, list_correction_proposals,
    read_amendment_collection_consent, read_amendment_request, read_correction_proposal,
    read_effective_director_submission, read_effective_family_submission,
    record_amendment_collection_consent, request_correction, request_withdrawal,
    review_amendment_request, save_correction_proposal, withdraw_amendment_receipt,
)
from .synthetic_final_submission import snapshot_evidence


_AMENDMENT_SETTINGS = submission_fixture._FINAL_SETTINGS | {"JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE": True}


class AmendmentFixture(submission_fixture.FinalSubmissionFixture):
    def setUp(self):
        super().setUp()
        self.event()
        self.original = self.submit()
        self.review_permission = Permission.objects.get(
            content_type__app_label="financial_aid", content_type__model="syntheticamendmentdecision",
            codename="review_synthetic_submission_amendment",
        )
        self.fixture["director_a"].user_permissions.add(self.review_permission)
        self.changed_answers = deepcopy(self.answers)
        self.changed_answers["income"][0]["amount"] += 10000

    def collect(self, **changes):
        values = dict(self.scope, action_id=uuid4(), use_affirmed=True, use_version=USE_CONSENT_VERSION)
        return record_amendment_collection_consent(**(values | changes))

    def propose(self, collection, **changes):
        values = dict(self.scope, action_id=uuid4(), expected_base_version=1, collection_id=collection.pk,
                      answers=self.changed_answers, catalog=self.catalog, policy=self.policy,
                      key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        return save_correction_proposal(**(values | changes))

    def request(self, proposal, **changes):
        values = dict(self.scope, action_id=uuid4(), proposal_id=proposal.pk,
                      expected_digest=proposal.review_digest, reviewed=True,
                      use_affirmed=True, use_version=USE_CONSENT_VERSION,
                      accuracy_affirmed=True, accuracy_version=ACCURACY_VERSION,
                      reason="Corrected fictional income")
        return request_correction(**(values | changes))

    def decide(self, request, **changes):
        values = dict(reviewer=self.fixture["director_a"], school_id=self.scope["school_id"],
                      academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk,
                      action_id=uuid4(), request_id=request.pk, expected_base_version=request.base_version,
                      outcome=SyntheticAmendmentDecision.APPROVED, reason="Reviewed fictional source correction")
        return review_amendment_request(**(values | changes))

    def withdrawal(self, **changes):
        values = dict(self.scope, action_id=uuid4(), expected_base_version=1, confirmed=True,
                      reason="Family requests fictional withdrawal")
        return request_withdrawal(**(values | changes))

    def review_scope(self, **changes):
        return dict(reviewer=self.fixture["director_a"], school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk) | changes

    def assert_no_extra_fee(self):
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)


@override_settings(**_AMENDMENT_SETTINGS)
class SyntheticAmendmentTests(AmendmentFixture, TestCase):
    def test_reviewed_correction_changes_effective_version_and_preserves_original(self):
        original_bytes = bytes(self.original.questionnaire_ciphertext)
        original_evidence = snapshot_evidence(self.original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        proposal = self.propose(self.collect())
        request = self.request(proposal)
        before = read_effective_family_submission(**self.scope)
        self.assertEqual((before["version"], before["answers"]), (1, self.answers))
        decision = self.decide(request)
        current = read_effective_family_submission(**self.scope)
        self.assertEqual(current["version"], 2)
        self.assertEqual(current["source_proposal"].pk, proposal.pk)
        self.assertEqual(current["answers"], self.changed_answers)
        self.assertEqual(current["children"], original_evidence["children"])
        self.assertEqual(current["documents"], original_evidence["documents"])
        self.assertEqual(current["decision"].pk, decision.pk)
        self.assertFalse(current["withdrawn"])
        self.original.refresh_from_db()
        self.draft.refresh_from_db()
        self.assertEqual(bytes(self.original.questionnaire_ciphertext), original_bytes)
        self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assertEqual(SyntheticAmendmentProposal.objects.count(), 1)
        self.assertEqual(SyntheticAmendmentReceipt.objects.count(), 2)

    def test_correction_cannot_replace_original_questionnaire_validation_policy(self):
        collection = self.collect()
        original_bytes = bytes(self.original.questionnaire_ciphertext)
        for changed in (replace(self.policy, max_cents=self.policy.max_cents + 1),
                        replace(self.policy, reporting_year=self.policy.reporting_year - 1)):
            with self.assertRaisesRegex(QuestionnaireValidationError,
                                        "^questionnaire_policy_binding_mismatch$"):
                self.propose(collection, policy=changed)
        self.assertFalse(SyntheticAmendmentProposal.objects.exists())
        self.assertEqual(read_effective_family_submission(**self.scope)["answers"], self.answers)
        self.original.refresh_from_db()
        self.assertEqual(bytes(self.original.questionnaire_ciphertext), original_bytes)
        self.assertEqual(self.propose(collection).base_version, 1)
        self.assert_no_extra_fee()

    def test_conditional_correction_requires_explicit_compatible_answer_without_rewriting_history(self):
        from .fictional_school_questions import school_questions_for_draft
        from .submitted_aid import PERMISSIONS, publish_school_questions
        from jireh.schools.workspace_questionnaire import SchoolQuestionForm

        actor = self.fixture["director_a"]
        actor.user_permissions.add(Permission.objects.get(codename=PERMISSIONS["configure"]))
        original_evidence = snapshot_evidence(self.original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        root = {"question_key": "example-checklist", "label": "Include checklist?",
                "answer_type": "boolean", "enum_options": None}
        target = {"question_key": "example-worksheet", "label": "Revised worksheet?",
                  "answer_type": "enum", "enum_options": ["Worksheet A"],
                  "required_when": {"question_key": "example-checklist", "equals": False}}
        config = dict(user=actor, school_id=self.scope["school_id"], academic_year_id=self.scope["academic_year_id"])
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=True):
            first = publish_school_questions(**config, action_id=uuid4(), expected_revision=0,
                                             catalog_payload={"questions": [root, target]})
            _, target_definition = first.as_definitions()
            selected = school_questions_for_draft(self.draft, self.answers["school_questions"], correction_reanswer=True)
            form = SchoolQuestionForm(selected)
            self.assertEqual(form["question-example-checklist-version"].value(), "v1")
            self.assertEqual(form["question-example-worksheet-version"].value(), target_definition.version)
            self.assertEqual(form["question-example-worksheet"].value(), "")
            self.assertIn("original submitted answer remains in history", form.fields["question-example-worksheet"].help_text)
            collection = self.collect()
            with self.assertRaises(QuestionnaireValidationError):
                self.propose(collection)
            answers = deepcopy(self.changed_answers)
            answers["school_questions"] = answers["school_questions"][:1]
            with self.assertRaisesRegex(SubmissionContractError, "review_required"):
                self.propose(collection, answers=answers)
            answers["school_questions"].append({"definition_id": str(target_definition.definition_id),
                "definition_version": target_definition.version, "answer": "Worksheet A"})
            action = uuid4()
            proposal = self.propose(collection, answers=answers, action_id=action)
            self.assertEqual(self.propose(collection, answers=answers, action_id=action).pk, proposal.pk)
            self.decide(self.request(proposal))
            current = read_effective_family_submission(**self.scope)
            self.assertEqual(current["answers"]["school_questions"], answers["school_questions"])
            self.assertEqual(snapshot_evidence(self.original, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY), original_evidence)
            self.assert_no_extra_fee()

    def test_saved_proposal_can_be_resumed_and_school_answers_keep_their_definition_versions(self):
        collection = self.collect()
        self.changed_answers["school_questions"][0]["answer"] = True
        proposal = self.propose(collection)
        saved = read_correction_proposal(**self.scope, proposal_id=proposal.pk)
        self.assertEqual(saved["answers"], self.changed_answers)
        self.assertEqual(saved["school_questions"][0],
            {"label": "Include the example checklist?", "version": "v1", "value": "Yes"})
        self.assertEqual(saved["digest"], proposal.review_digest)
        self.assertEqual(list_correction_proposals(**self.scope),
                         [{"proposal": proposal, "request": None, "decision": None}])
        self.assertEqual(read_amendment_collection_consent(**self.scope).pk, collection.pk)
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 1)

    def test_reasons_are_encrypted_and_only_scoped_request_detail_decrypts_them(self):
        request = self.request(self.propose(self.collect()), reason="Fictional reason with private context")
        decision = self.decide(request, reason="Fictional reviewer explanation")
        self.assertNotIn(b"private context", bytes(request.reason_ciphertext))
        self.assertNotIn(b"reviewer explanation", bytes(decision.reason_ciphertext))
        detail = read_amendment_request(**self.review_scope(), request_id=request.pk)
        self.assertEqual(detail["reason"], "Fictional reason with private context")
        self.assertEqual(detail["decision_reason"], "Fictional reviewer explanation")
        self.assertEqual(detail["evidence"]["answers"], self.changed_answers)
        self.assertEqual(list_amendment_requests(**self.review_scope()), [{"request": request, "decision": decision}])
        history = read_effective_family_submission(**self.scope)["history"]
        self.assertEqual([item["version"] for item in history], [1, 2])
        self.assertTrue(all("reason" not in item and "decision_reason" not in item for item in history))

    def test_review_requires_explicit_permission_and_current_school_scope(self):
        request = self.request(self.propose(self.collect()))
        director = self.fixture["director_a"]
        director.user_permissions.remove(self.review_permission)
        self.assertFalse(amendment_review_authorized(director, self.scope["school_id"]))
        with self.assertRaises(PermissionDenied):
            self.decide(request)
        with self.assertRaises(PermissionDenied):
            read_amendment_request(**self.review_scope(), request_id=request.pk)
        self.assertEqual(read_effective_director_submission(user=director, school_id=self.scope["school_id"],
            academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk)["version"], 1)
        self.fixture["director_b"].user_permissions.add(self.review_permission)
        with self.assertRaises((Http404, PermissionDenied)):
            self.decide(request, reviewer=self.fixture["director_b"])
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())

    def test_group_permission_is_explicit_authority_but_superuser_status_is_not(self):
        request = self.request(self.propose(self.collect()))
        director = self.fixture["director_a"]
        director.user_permissions.remove(self.review_permission)
        group = Group.objects.create(name="fictional-amendment-reviewers")
        group.permissions.add(self.review_permission)
        director.groups.add(group)
        self.assertTrue(amendment_review_authorized(director, self.scope["school_id"]))
        decision = self.decide(request)
        self.assertEqual(decision.applied_version, 2)
        director.groups.clear()
        get_user_model().objects.filter(pk=director.pk).update(is_superuser=True)
        self.assertFalse(amendment_review_authorized(director, self.scope["school_id"]))
        with self.assertRaises(PermissionDenied):
            self.decide(request, action_id=decision.action_id)

    def test_requester_cannot_review_their_own_request_after_receiving_a_director_grant(self):
        request = self.withdrawal()
        actor = self.scope["user"]
        SchoolStaffAccess.objects.create(school_id=self.scope["school_id"], user=actor,
                                         role=SchoolStaffAccess.ROLE_AID_DIRECTOR)
        actor.user_permissions.add(self.review_permission)
        with self.assertRaises(PermissionDenied):
            self.decide(request, reviewer=actor)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())

    def test_cached_active_reviewer_cannot_approve_after_database_deactivation(self):
        request = self.withdrawal()
        director = self.fixture["director_a"]
        get_user_model().objects.filter(pk=director.pk).update(is_active=False)
        self.assertTrue(director.is_active)
        with self.assertRaises(PermissionDenied):
            self.decide(request)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())

    def test_exact_retries_preserve_each_record_and_conflicting_retries_fail(self):
        collection_action, proposal_action, request_action, decision_action = (uuid4() for _ in range(4))
        collection = self.collect(action_id=collection_action)
        self.assertEqual(self.collect(action_id=collection_action).pk, collection.pk)
        proposal = self.propose(collection, action_id=proposal_action)
        request = self.request(proposal, action_id=request_action)
        decision = self.decide(request, action_id=decision_action)
        self.assertEqual(self.propose(collection, action_id=proposal_action).pk, proposal.pk)
        self.assertEqual(self.request(proposal, action_id=request_action).pk, request.pk)
        self.assertEqual(self.decide(request, action_id=decision_action).pk, decision.pk)
        for operation in (
            lambda: self.request(proposal, action_id=request_action, reason="Different request reason"),
            lambda: self.decide(request, action_id=decision_action, outcome=SyntheticAmendmentDecision.REJECTED),
            lambda: self.decide(request, action_id=decision_action, reason="Different review reason"),
        ):
            with self.assertRaisesRegex(SubmissionContractError, "^amendment_action_conflict$"):
                operation()
        self.assertEqual(SyntheticAmendmentReceipt.objects.count(), 2)
        self.assertEqual(SyntheticAmendmentProposal.objects.count(), 1)
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assert_no_extra_fee()

    def test_rejected_correction_preserves_original_effective_answers(self):
        request = self.request(self.propose(self.collect()))
        decision = self.decide(request, outcome=SyntheticAmendmentDecision.REJECTED)
        current = read_effective_family_submission(**self.scope)
        self.assertEqual((current["version"], current["answers"]), (1, self.answers))
        self.assertIsNone(decision.applied_version)
        self.assertEqual(current["history"][-1]["outcome"], SyntheticAmendmentDecision.REJECTED)

    def test_reviewed_withdrawal_is_terminal_and_preserves_latest_corrected_evidence(self):
        correction = self.request(self.propose(self.collect()))
        self.decide(correction)
        request_action = uuid4()
        withdrawal = self.withdrawal(action_id=request_action, expected_base_version=2)
        self.assertFalse(read_effective_family_submission(**self.scope)["withdrawn"])
        decision = self.decide(withdrawal)
        current = read_effective_family_submission(**self.scope)
        self.assertEqual((current["version"], decision.applied_version), (3, 3))
        self.assertTrue(current["withdrawn"])
        self.assertEqual(current["answers"], self.changed_answers)
        self.assertEqual(self.withdrawal(action_id=request_action, expected_base_version=2).pk, withdrawal.pk)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_withdrawn$"):
            self.withdrawal(expected_base_version=3)
        with self.settings(JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE=False):
            self.assertTrue(read_effective_family_submission(**self.scope)["withdrawn"])
            original = read_effective_family_submission(**self.scope, version=1)
            self.assertFalse(original["withdrawn"])
            self.assertEqual(original["answers"], self.answers)
        self.assert_no_extra_fee()

    def test_stale_request_cannot_overwrite_approved_version_but_can_be_rejected(self):
        collection = self.collect()
        first = self.request(self.propose(collection))
        other_answers = deepcopy(self.changed_answers)
        other_answers["income"][0]["amount"] += 1000
        second = self.request(self.propose(collection, answers=other_answers))
        self.decide(first)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_base_changed$"):
            self.decide(second)
        rejected = self.decide(second, outcome=SyntheticAmendmentDecision.REJECTED)
        self.assertIsNone(rejected.applied_version)
        self.assertEqual(read_effective_family_submission(**self.scope)["answers"], self.changed_answers)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_base_changed$"):
            self.propose(collection)

    def test_bad_key_cannot_read_proposed_answers_or_approve_a_request(self):
        proposal = self.propose(self.collect())
        request = self.request(proposal)
        wrong_key = secrets.token_bytes(32)
        with self.assertRaisesRegex(SubmissionContractError, "integrity_failed$"):
            read_correction_proposal(**self.scope, proposal_id=proposal.pk, key=wrong_key)
        with self.assertRaisesRegex(SubmissionContractError, "integrity_failed$"):
            self.decide(request, key=wrong_key)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())
        self.assertEqual(read_effective_family_submission(**self.scope)["answers"], self.answers)

    def test_full_proposed_answers_use_existing_validation(self):
        collection = self.collect()
        invalid = deepcopy(self.changed_answers)
        invalid["income"][0]["amount"] = True
        with self.assertRaises(QuestionnaireValidationError):
            self.propose(collection, answers=invalid)
        incomplete = deepcopy(self.changed_answers)
        incomplete.pop("expenses")
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_review_required$"):
            self.propose(collection, answers=incomplete)
        self.assertFalse(SyntheticAmendmentProposal.objects.exists())

    def test_fresh_collection_and_review_affirmations_are_required(self):
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_collection_required$"):
            self.collect(use_affirmed=False)
        collection = self.collect()
        proposal = self.propose(collection)
        for changes in ({"reviewed": False}, {"accuracy_affirmed": False}, {"use_affirmed": False},
                        {"expected_digest": "0" * 64}):
            with self.assertRaises(SubmissionContractError):
                self.request(proposal, **changes)
        withdraw_amendment_receipt(**self.scope, receipt_id=collection.pk)
        self.assertIsNone(read_amendment_collection_consent(**self.scope))
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_collection_required$"):
            self.request(proposal)
        self.assertFalse(SyntheticAmendmentReceipt.objects.filter(
            purpose=SyntheticAmendmentReceipt.CORRECTION_REQUEST).exists())

    def test_requester_revocation_blocks_approval_without_erasing_the_request(self):
        request = self.request(self.propose(self.collect()))
        revoke_household_access(actor=self.fixture["director_a"], school_id=self.scope["school_id"],
            household_id=self.scope["household_id"], subject_user_id=self.scope["user"].pk)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_review_required$"):
            self.decide(request)
        self.assertTrue(SyntheticAmendmentReceipt.objects.filter(pk=request.pk).exists())
        self.assertIsNone(self.decide(request, outcome=SyntheticAmendmentDecision.REJECTED).applied_version)

    def test_collection_withdrawal_preserves_decisions_and_stops_pending_corrections(self):
        for outcome in (SyntheticAmendmentDecision.APPROVED, SyntheticAmendmentDecision.REJECTED):
            with self.subTest(outcome=outcome), transaction.atomic():
                collection = self.collect()
                reviewed = self.request(self.propose(collection))
                decision = self.decide(reviewed, outcome=outcome)
                before = read_effective_family_submission(**self.scope)
                pending = self.request(self.propose(collection, expected_base_version=before["version"]))

                withdraw_amendment_receipt(**self.scope, receipt_id=collection.pk)
                self.assertIsNone(read_amendment_collection_consent(**self.scope))
                with self.assertRaisesRegex(SubmissionContractError, "^amendment_review_required$"):
                    self.decide(pending)
                current = read_effective_family_submission(**self.scope)
                self.assertEqual((current["version"], current["answers"]), (before["version"], before["answers"]))
                history = {item["request"].pk: item for item in current["history"] if item["request"]}
                self.assertEqual(history[reviewed.pk]["outcome"], outcome)
                self.assertEqual(history[reviewed.pk]["decision"].pk, decision.pk)
                self.assertEqual(history[pending.pk]["outcome"], "CONSENT_WITHDRAWN")
                self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)

                fresh = self.collect()
                self.assertNotEqual(fresh.pk, collection.pk)
                self.assertEqual(read_amendment_collection_consent(**self.scope).pk, fresh.pk)
                withdraw_amendment_receipt(**self.scope, receipt_id=pending.pk)
                history = read_effective_family_submission(**self.scope)["history"]
                self.assertEqual(next(item for item in history if item["request"] == pending)["outcome"], "WITHDRAWN")
                with self.assertRaisesRegex(SubmissionContractError, "^amendment_request_conflict$"):
                    withdraw_amendment_receipt(**self.scope, receipt_id=reviewed.pk)
                self.assert_no_extra_fee()
                transaction.set_rollback(True)

    def test_normal_model_save_cannot_approve_a_withdrawn_request_or_collection(self):
        for target in ("request", "collection"):
            with self.subTest(target=target), transaction.atomic():
                collection = self.collect()
                request = self.request(self.propose(collection))
                with transaction.atomic():
                    prospective = self.decide(request)
                    values = {field.attname: getattr(prospective, field.attname)
                              for field in SyntheticAmendmentDecision._meta.concrete_fields}
                    transaction.set_rollback(True)
                withdraw_amendment_receipt(**self.scope, receipt_id=request.pk if target == "request" else collection.pk)
                with self.assertRaises(ValidationError):
                    SyntheticAmendmentDecision(**values).save()
                self.assertFalse(SyntheticAmendmentDecision.objects.exists())
                self.assertEqual(read_effective_family_submission(**self.scope)["version"], 1)
                transaction.set_rollback(True)

    def test_normal_model_save_cannot_use_a_cached_revoked_reviewer_grant(self):
        request = self.request(self.propose(self.collect()))
        with transaction.atomic():
            prospective = self.decide(request)
            values = {field.attname: getattr(prospective, field.attname)
                      for field in SyntheticAmendmentDecision._meta.concrete_fields}
            transaction.set_rollback(True)
        candidate = SyntheticAmendmentDecision(**values)
        candidate.reviewer_grant = prospective.reviewer_grant
        SchoolStaffAccess.objects.filter(pk=candidate.reviewer_grant_id).update(is_active=False)
        self.assertTrue(candidate.reviewer_grant.is_active)
        with self.assertRaises(ValidationError):
            candidate.save()
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 1)

    def test_reason_limits_are_nonblank_unicode_character_limits(self):
        proposal = self.propose(self.collect())
        for reason in (None, "", "  ", "x" * 4097, "\ud800"):
            with self.assertRaisesRegex(SubmissionContractError, "^amendment_reason_invalid$"):
                self.request(proposal, reason=reason)
        reason = "\U0001f642" * 4096
        request = self.request(proposal, reason=reason)
        self.assertEqual(len(bytes(request.reason_ciphertext)), 16412)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_reason_invalid$"):
            self.decide(request, reason="")
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())
        self.assertEqual(read_amendment_request(**self.review_scope(), request_id=request.pk)["reason"], reason)

    def test_household_scope_allows_reading_but_not_signing_another_actors_proposal(self):
        proposal = self.propose(self.collect())
        other = get_user_model().objects.create_user(username="amendment-other-family-member")
        HouseholdAccess.objects.create(user=other, household_id=self.scope["household_id"])
        self.assertEqual(read_correction_proposal(**(self.scope | {"user": other}), proposal_id=proposal.pk)["answers"],
                         self.changed_answers)
        with self.assertRaisesRegex(SubmissionContractError, "^amendment_collection_required$"):
            self.request(proposal, user=other)
        with self.assertRaises((Http404, PermissionDenied)):
            read_correction_proposal(**(self.scope | {"household_id": self.fixture["household_b"].pk}),
                                     proposal_id=proposal.pk)

    def test_mutation_flag_does_not_hide_approved_effective_history(self):
        request = self.request(self.propose(self.collect()))
        self.decide(request)
        with self.settings(JIREH_SYNTHETIC_AMENDMENT_ACCEPTANCE=False):
            self.assertEqual(read_effective_family_submission(**self.scope)["version"], 2)
            with self.assertRaises(Http404):
                self.withdrawal(expected_base_version=2)


@override_settings(**_AMENDMENT_SETTINGS)
class SyntheticAmendmentPostgresTests(AmendmentFixture, TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL independent transactions required.")
        self.setUpTestData()
        super().setUp()

    def raw_insert(self, model, values):
        fields = model._meta.concrete_fields
        table = connection.ops.quote_name(model._meta.db_table)
        columns = ", ".join(connection.ops.quote_name(field.column) for field in fields)
        placeholders = ", ".join("%s" for _ in fields)
        parameters = [field.get_db_prep_save(values[field.attname], connection=connection) for field in fields]
        with connection.cursor() as cursor:
            cursor.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", parameters)

    def test_raw_updates_and_deletes_cannot_rewrite_reviewed_amendment_history(self):
        collection = self.collect()
        proposal = self.propose(collection)
        request = self.request(proposal)
        decision = self.decide(request)
        for row in (collection, proposal, request, decision):
            table = connection.ops.quote_name(row._meta.db_table)
            statements = (
                (f"UPDATE {table} SET action_id=%s WHERE id=%s", [uuid4(), row.pk]),
                (f"DELETE FROM {table} WHERE id=%s", [row.pk]),
            )
            for statement, parameters in statements:
                with self.subTest(model=row._meta.model_name, statement=statement):
                    with self.assertRaisesRegex(IntegrityError, "immutable"), transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute(statement, parameters)
            self.assertEqual(type(row).objects.get(pk=row.pk).action_id, row.action_id)
        with self.assertRaisesRegex(IntegrityError, "immutable"), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE financial_aid_syntheticamendmentreceipt "
                    "SET withdrawn_at=clock_timestamp(), updated_at=clock_timestamp() WHERE id=%s",
                    [request.pk],
                )
        self.assertIsNone(SyntheticAmendmentReceipt.objects.get(pk=request.pk).withdrawn_at)
        current = read_effective_family_submission(**self.scope)
        self.assertEqual((current["version"], current["answers"]), (2, self.changed_answers))
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assert_no_extra_fee()

    def test_raw_decision_insert_requires_explicit_authority_request_scope_and_next_version(self):
        request = self.request(self.propose(self.collect()))
        with transaction.atomic():
            prospective = self.decide(request)
            values = {field.attname: getattr(prospective, field.attname)
                      for field in SyntheticAmendmentDecision._meta.concrete_fields}
            transaction.set_rollback(True)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())

        # Obtain a real saved request in a different school. Each fixture keeps
        # its own scoped key and consent; the forged review must fail on the
        # cross-submission relationship, not a nonexistent foreign key.
        foreign = submission_fixture.FinalSubmissionFixture()
        foreign.fixture = self.fixture
        foreign.scope = dict(user=self.scope["user"], school_id=self.fixture["school_b"].pk,
            household_id=self.fixture["household_b"].pk, academic_year_id=self.fixture["year_b"].pk)
        HouseholdAccess.objects.create(user=foreign.scope["user"], household_id=foreign.scope["household_id"])
        identifiers = tuple(foreign.scope[name] for name in ("school_id", "household_id", "academic_year_id"))
        with ExitStack() as contexts:
            foreign.settings = self.settings
            foreign.enterContext = contexts.enter_context
            foreign.save_answers = MethodType(settlement_fixture.SyntheticSettlementTests.save_answers, foreign)
            contexts.enter_context(self.settings(JIREH_FINANCIAL_FIXTURE_SCOPES=(identifiers,)))
            foreign.draft = get_or_create_annual_draft(**foreign.scope)
            linked_student = HouseholdStudent.objects.get(household_id=foreign.scope["household_id"])
            select_student_for_draft(**foreign.scope, student_id=linked_student.student_id)
            foreign.setUp()
            foreign.event()
            foreign.submit()
            foreign_request = request_withdrawal(**foreign.scope, action_id=uuid4(), expected_base_version=1,
                confirmed=True, reason="Unrelated fictional family request")

        values.update(created_at=timezone.now(), updated_at=timezone.now())
        with self.assertRaisesRegex(IntegrityError, "review authority or request"), transaction.atomic():
            self.fixture["director_a"].user_permissions.remove(self.review_permission)
            self.raw_insert(SyntheticAmendmentDecision, values)
        for changes, message in (
            ({"request_id": foreign_request.pk}, "review authority or request"),
            ({"applied_version": 3}, "current authorized version"),
        ):
            with self.subTest(changes=tuple(changes)):
                with self.assertRaisesRegex(IntegrityError, message), transaction.atomic():
                    self.raw_insert(SyntheticAmendmentDecision, values | changes)
        self.assertFalse(SyntheticAmendmentDecision.objects.exists())
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 1)

        # The unaltered prospective row still has valid encrypted reason data.
        # Allowing it proves the refusals above are specific boundary checks.
        self.raw_insert(SyntheticAmendmentDecision, values)
        detail = read_amendment_request(**self.review_scope(), request_id=request.pk)
        self.assertEqual(detail["decision_reason"], "Reviewed fictional source correction")
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 2)
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assertFalse(SyntheticAmendmentDecision.objects.filter(request=foreign_request).exists())

    def test_raw_collection_withdrawal_cannot_predate_an_approved_dependent_decision(self):
        collection = self.collect()
        request = self.request(self.propose(collection))
        decision = self.decide(request)
        backdated = decision.created_at - timedelta(microseconds=1)
        self.assertGreater(backdated, collection.created_at)
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE financial_aid_syntheticamendmentreceipt SET withdrawn_at=%s, updated_at=%s WHERE id=%s",
                    [backdated, timezone.now(), collection.pk],
                )
        self.assertIsNone(SyntheticAmendmentReceipt.objects.get(pk=collection.pk).withdrawn_at)
        withdrawn = withdraw_amendment_receipt(**self.scope, receipt_id=collection.pk)
        self.assertGreaterEqual(withdrawn.withdrawn_at, decision.created_at)
        current = read_effective_family_submission(**self.scope)
        self.assertEqual((current["version"], current["answers"]), (2, self.changed_answers))
        self.assertEqual(current["history"][-1]["decision"].pk, decision.pk)

    def test_raw_amendment_records_cannot_predate_their_effective_base(self):
        def prospective(operation):
            with transaction.atomic():
                row = operation()
                values = {field.attname: getattr(row, field.attname) for field in row._meta.concrete_fields}
                transaction.set_rollback(True)
            return type(row), values

        def reject_backdated(model, values, base_created_at):
            with transaction.atomic():
                self.raw_insert(model, values)
                self.assertTrue(model.objects.filter(pk=values["id"]).exists())
                transaction.set_rollback(True)
            before_base = base_created_at - timedelta(microseconds=1)
            if model is SyntheticAmendmentReceipt:
                self.assertGreater(before_base, values["grant_epoch"])
            else:
                self.assertGreater(before_base, collection.created_at)
            with self.assertRaises(IntegrityError), transaction.atomic():
                self.raw_insert(model, values | {"created_at": before_base, "updated_at": before_base})
            self.assertFalse(model.objects.filter(pk=values["id"]).exists())

        model, values = prospective(self.withdrawal)
        reject_backdated(model, values, self.original.created_at)
        collection = self.collect()
        decision = self.decide(self.request(self.propose(collection)))
        for operation in (
            lambda: self.propose(collection, expected_base_version=2),
            lambda: self.withdrawal(expected_base_version=2),
        ):
            model, values = prospective(operation)
            with self.subTest(model=model._meta.model_name):
                reject_backdated(model, values, decision.created_at)
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 2)

    def approvals(self, request, actions):
        barrier = Barrier(2)

        def worker(action):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '12s'")
                barrier.wait(timeout=10)
                try:
                    return "ok", self.decide(request, action_id=action).pk
                except SubmissionContractError as exc:
                    return "rejected", str(exc)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(worker, action) for action in actions]
            return [future.result(timeout=20) for future in futures]

    def test_concurrent_exact_approvals_have_one_decision_and_version(self):
        request = self.request(self.propose(self.collect()))
        action = uuid4()
        results = self.approvals(request, [action, action])
        self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 2)
        self.assert_no_extra_fee()

    def test_concurrent_conflicting_approvals_cannot_create_two_versions(self):
        request = self.request(self.propose(self.collect()))
        results = self.approvals(request, [uuid4(), uuid4()])
        self.assertEqual(sorted(kind for kind, _ in results), ["ok", "rejected"], results)
        self.assertIn(("rejected", "amendment_request_conflict"), results)
        self.assertEqual(SyntheticAmendmentDecision.objects.count(), 1)
        self.assertEqual(read_effective_family_submission(**self.scope)["version"], 2)
        self.assert_no_extra_fee()
