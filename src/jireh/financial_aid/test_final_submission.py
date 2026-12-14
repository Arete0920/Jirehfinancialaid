"""Final submission evidence, atomicity, and PostgreSQL lifecycle acceptance."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from importlib import import_module
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jireh.schools.grant_admin import revoke_household_access
from jireh.schools.models import GrantTransitionEvent, HouseholdAccess, Student
from jireh.schools.test_restricted_redemption import RestrictedPostgresLoginMixin

from . import test_synthetic_settlement as settlement_fixture
from .document_lifecycle import create_synthetic_document
from .models import (
    AidApplication, AidApplicationStudent, FinancialDocument, SyntheticFinalSubmission,
    SyntheticConsentReceipt, SyntheticFinalSubmissionAudit, SyntheticIntakeWindow,
    SyntheticPaymentEvent, SyntheticPendingPayment,
    SyntheticQuestionnaireDraft,
)
from .services import select_student_for_draft
from .submission_contract import SubmissionContractError, USE_CONSENT_VERSION
from .synthetic_consent import record_collection_consent, withdraw_consent
from .synthetic_document_views import _ALLOWED_FIXTURES, _POLICY, _backend
from .synthetic_final_submission import (
    read_director_final_submission, read_fictional_final_submission, receipt_metadata, snapshot_evidence,
    submit_fictional_application,
)
from .synthetic_pending_payment import refresh_pending_payment, withdraw_pending_payment
from .synthetic_questionnaire_storage import save_fictional_questionnaire


_FINAL_SETTINGS = dict(
    ROOT_URLCONF="jireh.runtime.customer_financial_portal_urls",
    JIREH_CUSTOMER_FINANCIAL_ACCEPTANCE=True, JIREH_CUSTOMER_PORTAL_ACCEPTANCE=True,
    JIREH_CUSTOMER_EXTERNAL_IDENTITY_ACCEPTANCE=False, JIREH_CUSTOMER_WORKSPACE_ACCEPTANCE=False,
    JIREH_SYNTHETIC_SUBMISSION_ONLY=False, JIREH_SYNTHETIC_DOCUMENTS_ONLY=True,
    JIREH_SYNTHETIC_QUESTIONNAIRE_STORAGE=True, JIREH_SYNTHETIC_APPLICATION_REVIEW=True,
    JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=True, JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=True,
)


class FinalSubmissionFixture:
    """Reuse the settled-journey fixture without importing its test cases."""

    @classmethod
    def setUpTestData(cls):
        settlement_fixture.SyntheticSettlementTests.setUpTestData.__func__(cls)

    def setUp(self):
        now = timezone.now()
        self.window = SyntheticIntakeWindow.objects.create(
            academic_year_id=self.scope["academic_year_id"], version=1,
            opens_at=now - timedelta(hours=1), closes_at=now + timedelta(hours=1),
        )
        settlement_fixture.SyntheticSettlementTests.setUp(self)

    def save_answers(self, revision):
        self.answers.setdefault("school_questions", [
            {"definition_id": str(uuid5(self.scope["academic_year_id"], "jireh-fixture:example-checklist")),
             "definition_version": "v1", "answer": False},
            {"definition_id": str(uuid5(self.scope["academic_year_id"], "jireh-fixture:example-worksheet")),
             "definition_version": "v2", "answer": "Worksheet C"},
        ])
        return settlement_fixture.SyntheticSettlementTests.save_answers(self, revision)

    confirm = settlement_fixture.SyntheticSettlementTests.confirm
    prepare = settlement_fixture.SyntheticSettlementTests.prepare
    event = settlement_fixture.SyntheticSettlementTests.event
    reconciliation = settlement_fixture.SyntheticSettlementTests.reconciliation

    def submit(self, **changes):
        arguments = dict(self.scope, action_id=uuid4(), expected_digest=self.digest, confirmed=True)
        snapshot = submit_fictional_application(**(arguments | changes))
        if connection.vendor == "postgresql" and connection.in_atomic_block:
            # TestCase wraps the whole test in a transaction. Exercise the
            # submission's commit boundary before later historical changes.
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS jireh_final_commit_guard IMMEDIATE")
                cursor.execute("SET CONSTRAINTS jireh_final_commit_guard DEFERRED")
        return snapshot

    def assert_draft_without_submission(self):
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_DRAFT)
        self.assertFalse(SyntheticFinalSubmission.objects.exists())
        self.assertFalse(SyntheticFinalSubmissionAudit.objects.exists())

    def publish_question_catalog(self, expected_revision=0):
        from django.contrib.auth.models import Permission
        from .submitted_aid import PERMISSIONS, publish_school_questions

        director = self.fixture["director_a"]
        director.user_permissions.add(Permission.objects.get(codename=PERMISSIONS["configure"]))
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=True):
            return publish_school_questions(user=director, school_id=self.scope["school_id"],
                academic_year_id=self.scope["academic_year_id"], action_id=uuid4(),
                expected_revision=expected_revision, catalog_payload={"questions": []})

    def next_window(self, *, opens_at=None, closes_at=None):
        now = timezone.now()
        return SyntheticIntakeWindow.objects.create(
            academic_year_id=self.scope["academic_year_id"], version=self.window.version + 1,
            opens_at=opens_at if opens_at is not None else now - timedelta(minutes=1),
            closes_at=closes_at if closes_at is not None else now + timedelta(hours=2),
        )


@override_settings(**_FINAL_SETTINGS)
class FinalSubmissionTests(FinalSubmissionFixture, TestCase):
    def test_exact_encrypted_answers_and_original_evidence_survive_reload(self):
        event = self.event()
        selection = AidApplicationStudent.objects.active().get(application=self.draft)
        document = FinancialDocument.objects.get(application=self.draft)
        snapshot = self.submit()
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
        self.assertEqual(snapshot.settlement_id, event.pk)
        self.assertEqual(snapshot.questionnaire_revision, 1)
        self.assertEqual(snapshot.review_digest, self.digest)
        self.assertEqual(snapshot.selection_ids, [str(selection.pk)])
        self.assertEqual(snapshot.document_ids, [str(document.pk)])
        self.assertGreater(len(bytes(snapshot.questionnaire_ciphertext)), 28)
        self.assertGreater(len(bytes(snapshot.evidence_ciphertext)), 28)
        self.assertNotIn(b"4567890", bytes(snapshot.questionnaire_ciphertext))
        self.assertNotIn(b"Jordan", bytes(snapshot.evidence_ciphertext))

        reloaded = SyntheticFinalSubmission.objects.get(pk=snapshot.pk)
        evidence = snapshot_evidence(reloaded, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertEqual(evidence["answers"], self.answers)
        self.assertEqual(evidence["children"], [{
            "selection_id": str(selection.pk), "student_id": str(self.fixture["student_a1"].pk),
            "household_student_id": str(selection.household_student_id), "generation": 1,
            "first_name": "Jordan", "last_name": "Bennett",
        }])
        self.assertEqual(evidence["documents"], [{
            "id": str(document.pk), "version": document.version, "category": "FICTIONAL_TAX",
            "detected_media_type": document.detected_media_type, "byte_count": document.byte_count,
            "sha256": document.sha256, "object_key": str(document.object_key),
        }])
        self.assertEqual(evidence["school_questions"], [
            {"label": "Include the example checklist?", "version": "v1", "value": "No"},
            {"label": "Choose an example worksheet", "version": "v2", "value": "Worksheet C"},
        ])
        audit = SyntheticFinalSubmissionAudit.objects.get(submission=snapshot)
        self.assertEqual(audit.actor_user_id, self.scope["user"].pk)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(read_fictional_final_submission(**self.scope).pk, snapshot.pk)
        metadata = receipt_metadata(reloaded)
        self.assertEqual(metadata["receipt_id"], str(snapshot.pk))
        self.assertEqual((metadata["child_count"], metadata["document_count"]), (1, 1))
        self.assertFalse(metadata["settlement_reversed"])

    def test_submitted_evidence_does_not_follow_later_student_name_changes(self):
        self.event()
        snapshot = self.submit()
        Student.objects.filter(pk=self.fixture["student_a1"].pk).update(first_name="Changed later")
        with self.settings(JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=False,
                           JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE=False):
            reloaded = read_fictional_final_submission(**self.scope)
        evidence = snapshot_evidence(reloaded, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertEqual(reloaded.pk, snapshot.pk)
        self.assertEqual(evidence["answers"], self.answers)
        self.assertEqual(evidence["children"][0]["first_name"], "Jordan")
        self.assertEqual(evidence["school_questions"][1]["value"], "Worksheet C")

    def test_missing_settlement_leaves_the_draft_and_audit_unchanged(self):
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_unreconciled$"):
            self.submit()
        self.assert_draft_without_submission()

    def test_new_submission_requires_both_fixture_acceptance_flags(self):
        self.event()
        for name in ("JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE", "JIREH_SYNTHETIC_SETTLEMENT_ACCEPTANCE"):
            with self.subTest(setting=name), self.settings(**{name: False}):
                with self.assertRaises(Http404):
                    self.submit()
        self.assert_draft_without_submission()

    def test_audit_write_failure_rolls_back_snapshot_and_status(self):
        event = self.event()
        with patch.object(SyntheticFinalSubmissionAudit.objects, "create", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                self.submit()
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.get().pk, event.pk)
        self.attempt.refresh_from_db()
        self.assertIsNone(self.attempt.invalidated_at)

    def test_status_write_failure_rolls_back_snapshot_and_audit(self):
        self.event()
        original_save = AidApplication.save

        def fail_final_state(application, *args, **kwargs):
            if application.status == AidApplication.STATUS_SUBMITTED:
                raise RuntimeError("status unavailable")
            return original_save(application, *args, **kwargs)

        with patch.object(AidApplication, "save", new=fail_final_state):
            with self.assertRaisesRegex(RuntimeError, "status unavailable"):
                self.submit()
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_exact_retry_returns_one_snapshot_and_one_audit(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        self.assertEqual(self.submit(action_id=action).pk, snapshot.pk)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_new_catalog_does_not_rewrite_or_invalidate_exact_submitted_retry(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        self.assertEqual(snapshot.consent.review.school_question_revision, 0)
        original = snapshot_evidence(snapshot, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.publish_question_catalog()
        self.assertEqual(self.submit(action_id=action).pk, snapshot.pk)
        self.assertEqual(snapshot_evidence(read_fictional_final_submission(**self.scope),
            key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY), original)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_conflicting_action_or_digest_cannot_replace_the_submission(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        for changes in ({"action_id": uuid4()}, {"action_id": action, "expected_digest": "0" * 64}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(SubmissionContractError, "^submission_prior_snapshot_conflict$"):
                    self.submit(**changes)
        self.assertEqual(SyntheticFinalSubmission.objects.get().pk, snapshot.pk)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_submission_requires_an_explicit_valid_action(self):
        self.event()
        for changes in ({"confirmed": False}, {"confirmed": 1}, {"action_id": UUID(int=0)},
                        {"action_id": str(uuid4())}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(SubmissionContractError, "^submission_action_required$"):
                    self.submit(**changes)
        self.assert_draft_without_submission()

    def test_window_close_boundary_denies_new_submission(self):
        self.event()
        with patch("django.utils.timezone.now", return_value=self.window.closes_at):
            with self.assertRaisesRegex(SubmissionContractError, "^submission_window_closed$"):
                self.submit()
        self.assert_draft_without_submission()

    def test_latest_closed_window_prevents_using_an_older_open_episode(self):
        self.event()
        self.next_window(opens_at=timezone.now() - timedelta(hours=2),
                         closes_at=timezone.now() - timedelta(hours=1))
        with self.assertRaisesRegex(SubmissionContractError, "^submission_window_closed$"):
            self.submit()
        self.assert_draft_without_submission()

    def test_extended_window_does_not_rebind_the_original_settled_attempt(self):
        self.event()
        self.next_window(closes_at=self.window.closes_at + timedelta(hours=1))
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
            self.submit()
        self.assert_draft_without_submission()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.intake_window_id, self.window.pk)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)

    def test_reopening_after_unobserved_expiry_cannot_revive_a_settled_attempt(self):
        self.event()
        reopened = self.next_window(opens_at=self.window.closes_at + timedelta(minutes=1),
                                    closes_at=self.window.closes_at + timedelta(hours=2))
        with patch("django.utils.timezone.now", return_value=reopened.opens_at + timedelta(minutes=1)):
            with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
                self.submit()
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)

    def test_refresh_retires_an_attempt_permanently_when_intake_closes_and_reopens(self):
        self.next_window(opens_at=timezone.now() - timedelta(hours=2),
                         closes_at=timezone.now() - timedelta(hours=1))
        self.assertIsNone(refresh_pending_payment(**self.scope))
        self.attempt.refresh_from_db()
        self.assertIsNotNone(self.attempt.invalidated_at)
        retired_at = self.attempt.invalidated_at
        SyntheticIntakeWindow.objects.create(
            academic_year_id=self.scope["academic_year_id"], version=3,
            opens_at=timezone.now() - timedelta(minutes=1), closes_at=timezone.now() + timedelta(hours=1),
        )
        with self.assertRaisesRegex(SubmissionContractError, "^submission_pending_attempt_invalidated$"):
            self.prepare()
        self.attempt.refresh_from_db()
        self.assertEqual(self.attempt.invalidated_at, retired_at)
        self.assertEqual(self.attempt.intake_window_id, self.window.pk)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)

    def test_legacy_unbound_attempt_is_not_retroactively_eligible(self):
        withdraw_pending_payment(**self.scope, attempt_id=self.attempt.pk)
        self.answers["income"][0]["amount"] += 1
        self.save_answers(1)
        self.confirm()
        with self.settings(JIREH_SYNTHETIC_FINAL_SUBMISSION_ACCEPTANCE=False):
            self.attempt = self.prepare()
        self.assertIsNone(self.attempt.intake_window_id)
        self.event()
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
            self.submit()
        self.assert_draft_without_submission()

    def test_changed_answers_cannot_use_the_previous_review_or_settlement(self):
        self.event()
        original_digest = self.digest
        self.answers["income"][0]["amount"] += 1
        self.save_answers(1)
        with self.assertRaisesRegex(SubmissionContractError, "^submission_review_changed$"):
            self.submit(expected_digest=original_digest)
        self.confirm()
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
            self.submit()
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)

    def test_conditional_catalog_publication_invalidates_old_review_and_settlement(self):
        from django.contrib.auth.models import Permission
        from .submitted_aid import PERMISSIONS, publish_school_questions
        from .synthetic_application_review import read_fictional_application_review

        self.event()
        old_digest = self.digest
        director = self.fixture["director_a"]
        director.user_permissions.add(Permission.objects.get(codename=PERMISSIONS["configure"]))
        controller = {"question_key": "example-checklist", "label": "Include checklist?",
                      "answer_type": "boolean", "enum_options": None}
        target = {"question_key": "additional-worksheet", "label": "Additional worksheet?",
                  "answer_type": "enum", "enum_options": ["A", "B"],
                  "required_when": {"question_key": "example-checklist", "equals": False}}
        with self.settings(JIREH_SYNTHETIC_SUBMITTED_AID_ACCEPTANCE=True):
            publish_school_questions(user=director, school_id=self.scope["school_id"],
                academic_year_id=self.scope["academic_year_id"], action_id=uuid4(), expected_revision=0,
                catalog_payload={"questions": [controller, target]})
        current = read_fictional_application_review(**self.scope, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)
        self.assertNotEqual(current["digest"], old_digest)
        self.assertTrue(any("applicable school questions" in reason for reason in current["reasons"]))
        with self.assertRaisesRegex(SubmissionContractError, "^submission_review_changed$"):
            self.submit(expected_digest=old_digest)
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)

    def test_reversed_or_duplicate_settlement_cannot_submit(self):
        settled = self.event()
        self.event(kind="REVERSED", original_event_id=settled.pk)
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_unreconciled$"):
            self.submit()
        self.event()
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
            self.submit()
        self.assert_draft_without_submission()

    def test_reversal_blocks_post_retry_and_preserves_historical_get(self):
        settled = self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        self.event(kind="REVERSED", original_event_id=settled.pk)
        with self.assertRaises(SubmissionContractError):
            self.submit(action_id=action)
        historical = read_fictional_final_submission(**self.scope)
        self.assertEqual(historical.pk, snapshot.pk)
        self.assertTrue(receipt_metadata(historical)["settlement_reversed"])
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_duplicate_settlement_blocks_post_retry_without_replacing_the_original_snapshot(self):
        settled = self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        self.event()
        with self.assertRaisesRegex(SubmissionContractError, "^submission_payment_exception_review_required$"):
            self.submit(action_id=action)
        historical = read_fictional_final_submission(**self.scope)
        self.assertEqual((historical.pk, historical.settlement_id), (snapshot.pk, settled.pk))
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_closed_intake_blocks_post_retry_and_preserves_historical_get(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        with patch("django.utils.timezone.now", return_value=self.window.closes_at):
            with self.assertRaisesRegex(SubmissionContractError, "^submission_window_closed$"):
                self.submit(action_id=action)
            self.assertEqual(read_fictional_final_submission(**self.scope).pk, snapshot.pk)

    def test_withdrawn_consent_prevents_submission(self):
        self.event()
        withdraw_consent(**self.scope, receipt_id=self.collection.pk)
        with self.assertRaises(SubmissionContractError):
            self.submit()
        self.assert_draft_without_submission()

    def test_wrong_scope_and_unauthorized_actors_are_rejected(self):
        self.event()
        for changes in (
            {"school_id": self.fixture["school_b"].pk},
            {"household_id": self.fixture["household_b"].pk},
            {"academic_year_id": self.fixture["year_b"].pk},
            {"user": self.fixture["director_a"]}, {"user": AnonymousUser()},
        ):
            with self.subTest(changes=tuple(changes)):
                with self.assertRaises((Http404, PermissionDenied)):
                    self.submit(**changes)
        self.assert_draft_without_submission()

    def test_revoked_actor_cannot_submit_or_read_an_existing_snapshot(self):
        self.event()
        snapshot = self.submit()
        revoke_household_access(actor=self.fixture["director_a"], school_id=self.scope["school_id"],
                                household_id=self.scope["household_id"], subject_user_id=self.scope["user"].pk)
        for operation in (lambda: self.submit(action_id=snapshot.action_id),
                          lambda: read_fictional_final_submission(**self.scope)):
            with self.assertRaises((Http404, PermissionDenied)):
                operation()
        self.assertEqual(SyntheticFinalSubmission.objects.get().pk, snapshot.pk)

    def test_another_active_household_member_can_read_but_cannot_replay_the_actor_action(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        member = get_user_model().objects.create_user(username="final-other-household-member")
        HouseholdAccess.objects.create(household_id=self.scope["household_id"], user=member)
        alternate_scope = self.scope | {"user": member}
        self.assertEqual(read_fictional_final_submission(**alternate_scope).pk, snapshot.pk)
        with self.assertRaises((Http404, PermissionDenied, SubmissionContractError)):
            self.submit(user=member, action_id=action)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_post_submission_answer_selection_and_document_mutations_are_closed(self):
        self.event()
        self.submit()
        operations = (
            lambda: self.save_answers(1),
            lambda: select_student_for_draft(**self.scope, student_id=self.fixture["student_a2"].pk),
            lambda: create_synthetic_document(**self.scope, request_key=str(uuid4()), category="FICTIONAL_TAX",
                data=_ALLOWED_FIXTURES[0], policy=_POLICY, backend=_backend()),
        )
        for operation in operations:
            with self.assertRaises((Http404, ValidationError)):
                operation()
        self.assertEqual(SyntheticQuestionnaireDraft.objects.get(application=self.draft).revision, 1)

    def test_reactivated_grant_does_not_reauthorize_the_original_post_consent(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        revoke_household_access(actor=self.fixture["director_a"], school_id=self.scope["school_id"],
                                household_id=self.scope["household_id"], subject_user_id=self.scope["user"].pk)
        HouseholdAccess.objects.filter(household_id=self.scope["household_id"], user=self.scope["user"]).update(
            is_active=True, updated_at=timezone.now(),
        )
        with self.assertRaises(SubmissionContractError):
            self.submit(action_id=action)
        self.assertEqual(read_fictional_final_submission(**self.scope).pk, snapshot.pk)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)

    def test_historical_director_read_rechecks_a_cached_users_active_status(self):
        self.event()
        snapshot = self.submit()
        director = self.fixture["director_a"]
        arguments = dict(user=director, school_id=self.scope["school_id"],
                         academic_year_id=self.scope["academic_year_id"], application_id=self.draft.pk)
        self.assertEqual(read_director_final_submission(**arguments).pk, snapshot.pk)
        get_user_model().objects.filter(pk=director.pk).update(is_active=False)
        self.assertTrue(director.is_active, "The caller deliberately retains the stale active user object.")
        with self.assertRaises((Http404, PermissionDenied)):
            read_director_final_submission(**arguments)


@override_settings(**_FINAL_SETTINGS)
class FinalSubmissionPostgresTests(FinalSubmissionFixture, TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL transaction and immutable evidence guards required.")
        self.setUpTestData()
        super().setUp()

    def raw(self, statement, parameters):
        with connection.cursor() as cursor:
            cursor.execute(statement, parameters)

    def prospective_snapshot(self):
        """Obtain real encrypted evidence, then roll its complete transition back."""
        with transaction.atomic():
            snapshot = self.submit()
            values = {field.attname: getattr(snapshot, field.attname)
                      for field in SyntheticFinalSubmission._meta.concrete_fields}
            transaction.set_rollback(True)
        self.assert_draft_without_submission()
        return values

    def reactivate_grant_using_status_updates(self):
        grant = HouseholdAccess.objects.get(household_id=self.scope["household_id"], user=self.scope["user"])
        original_epoch = grant.updated_at
        HouseholdAccess.objects.filter(pk=grant.pk).update(is_active=False)
        grant.refresh_from_db()
        self.assertGreater(grant.updated_at, original_epoch)
        revoked_epoch = grant.updated_at
        HouseholdAccess.objects.filter(pk=grant.pk).update(is_active=True)
        grant.refresh_from_db()
        self.assertTrue(grant.is_active)
        self.assertGreater(grant.updated_at, revoked_epoch)
        self.assertEqual(list(GrantTransitionEvent.objects.filter(
            grant_id=grant.pk, grant_kind=GrantTransitionEvent.KIND_HOUSEHOLD,
            action__in=[GrantTransitionEvent.ACTION_REVOKED, GrantTransitionEvent.ACTION_REACTIVATED],
        ).order_by("created_at", "pk").values_list("action", flat=True)), [
            GrantTransitionEvent.ACTION_REVOKED, GrantTransitionEvent.ACTION_REACTIVATED,
        ])
        return grant

    def parallel(self, *operations):
        barrier = Barrier(len(operations))

        def worker(operation):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '12s'")
                barrier.wait(timeout=10)
                try:
                    return "ok", operation()
                except (SubmissionContractError, Http404) as exc:
                    return type(exc).__name__, str(exc)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=len(operations)) as executor:
            futures = [executor.submit(worker, operation) for operation in operations]
            return [future.result(timeout=20) for future in futures]

    def test_raw_submitted_state_requires_snapshot_and_audit(self):
        for state in (AidApplication.STATUS_SUBMITTED, "APPROVED"):
            with self.subTest(state=state):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                             [state, self.draft.pk])
        self.assert_draft_without_submission()

    def test_raw_snapshot_audit_and_source_evidence_mutations_are_refused(self):
        self.event()
        snapshot = self.submit()
        audit = SyntheticFinalSubmissionAudit.objects.get(submission=snapshot)
        document = FinancialDocument.objects.get(application=self.draft)
        now = timezone.now()
        changes = (
            ("UPDATE financial_aid_syntheticfinalsubmission SET review_digest=%s WHERE id=%s",
             ["0" * 64, snapshot.pk]),
            ("UPDATE financial_aid_syntheticfinalsubmission SET questionnaire_ciphertext=%s WHERE id=%s",
             [b"changed ciphertext", snapshot.pk]),
            ("UPDATE financial_aid_syntheticfinalsubmission SET evidence_ciphertext=%s WHERE id=%s",
             [b"changed evidence", snapshot.pk]),
            ("DELETE FROM financial_aid_syntheticfinalsubmission WHERE id=%s", [snapshot.pk]),
            ("UPDATE financial_aid_syntheticfinalsubmissionaudit SET actor_user_id=%s WHERE id=%s",
             [self.scope["user"].pk, audit.pk]),
            ("DELETE FROM financial_aid_syntheticfinalsubmissionaudit WHERE id=%s", [audit.pk]),
            ("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s", ["DRAFT", self.draft.pk]),
            ("UPDATE financial_aid_syntheticquestionnairedraft SET revision=revision+1 WHERE id=%s",
             [snapshot.questionnaire_id]),
            ("UPDATE financial_aid_financialdocument SET state=%s WHERE id=%s", ["DELETE_PENDING", document.pk]),
            ("UPDATE financial_aid_syntheticpendingpayment SET invalidated_at=%s,updated_at=%s WHERE id=%s",
             [now, now, self.attempt.pk]),
            ("UPDATE financial_aid_syntheticconsentreceipt SET withdrawn_at=%s,updated_at=%s WHERE id=%s",
             [now, now, self.consent.pk]),
            ("UPDATE financial_aid_syntheticintakewindow SET closes_at=%s WHERE id=%s",
             [self.window.closes_at + timedelta(hours=1), self.window.pk]),
        )
        for statement, parameters in changes:
            with self.subTest(statement=statement):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    self.raw(statement, parameters)
        self.assertEqual(SyntheticFinalSubmission.objects.get().pk, snapshot.pk)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(snapshot_evidence(SyntheticFinalSubmission.objects.get(),
            key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)["answers"], self.answers)

    def test_raw_snapshot_insert_rejects_wrong_scope_actor_and_answer_binding(self):
        self.event()
        values = self.prospective_snapshot()
        for changes in (
            {"actor_user_id": self.fixture["director_a"].pk},
            {"review_digest": "0" * 64},
            {"questionnaire_revision": values["questionnaire_revision"] + 1},
            {"questionnaire_ciphertext": b"x" * len(bytes(values["questionnaire_ciphertext"]))},
            {"settlement_id": uuid4()}, {"consent_id": self.collection.pk},
            {"selection_ids": []}, {"document_ids": []},
        ):
            with self.subTest(changes=tuple(changes)):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    altered = values | changes
                    SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**altered)])
                    SyntheticFinalSubmissionAudit.objects.bulk_create([SyntheticFinalSubmissionAudit(
                        submission_id=altered["id"], actor_user_id=altered["actor_user_id"],
                    )])
                    self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                             [AidApplication.STATUS_SUBMITTED, self.draft.pk])
                    # Supply the state/audit pair so an unrelated orphan guard
                    # cannot hide a missing evidence-binding check.
                    self.raw("SET CONSTRAINTS ALL IMMEDIATE", [])
        self.assert_draft_without_submission()

    def test_stale_catalog_revision_blocks_direct_snapshot_insert(self):
        self.event()
        values = self.prospective_snapshot()
        self.publish_question_catalog()
        with self.assertRaisesRegex(IntegrityError, "Invalid submitted evidence binding"), transaction.atomic():
            SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_catalog_publication_after_snapshot_insert_blocks_deferred_commit(self):
        self.event()
        values = self.prospective_snapshot()
        inserted = False
        with self.assertRaisesRegex(IntegrityError, "Invalid submitted evidence binding"):
            with transaction.atomic():
                SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                SyntheticFinalSubmissionAudit.objects.create(
                    submission_id=values["id"], actor_user_id=values["actor_user_id"])
                self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                         [AidApplication.STATUS_SUBMITTED, self.draft.pk])
                self.publish_question_catalog()
                inserted = True
        self.assertTrue(inserted, "The valid snapshot and new catalog must precede the deferred rejection.")
        self.assert_draft_without_submission()
        from .models import SyntheticSchoolQuestionRevision
        self.assertFalse(SyntheticSchoolQuestionRevision.objects.exists())
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_orphan_snapshot_cannot_commit_without_state_and_audit(self):
        self.event()
        values = self.prospective_snapshot()
        inserted = False
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                inserted = SyntheticFinalSubmission.objects.filter(pk=values["id"]).exists()
        self.assertTrue(inserted, "The otherwise valid row must reach the deferred completeness check.")
        self.assert_draft_without_submission()

    def test_snapshot_and_audit_cannot_commit_without_submitted_state(self):
        self.event()
        values = self.prospective_snapshot()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                SyntheticFinalSubmissionAudit.objects.create(
                    submission_id=values["id"], actor_user=self.scope["user"],
                )
        self.assert_draft_without_submission()

    def test_snapshot_and_submitted_state_cannot_commit_without_audit(self):
        self.event()
        values = self.prospective_snapshot()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                         [AidApplication.STATUS_SUBMITTED, self.draft.pk])
        self.assert_draft_without_submission()

    def test_intervening_evidence_edit_cannot_commit_after_snapshot_insert(self):
        self.event()
        values = self.prospective_snapshot()
        now = timezone.now()
        mutations = (
            ("UPDATE financial_aid_syntheticquestionnairedraft SET revision=revision+1 WHERE id=%s",
             [values["questionnaire_id"]]),
            ("UPDATE financial_aid_syntheticconsentreceipt SET withdrawn_at=%s,updated_at=%s WHERE id=%s",
             [now, now, self.consent.pk]),
        )
        for statement, parameters in mutations:
            with self.subTest(statement=statement):
                inserted = False
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                        inserted = True
                        self.raw(statement, parameters)
                        SyntheticFinalSubmissionAudit.objects.bulk_create([SyntheticFinalSubmissionAudit(
                            submission_id=values["id"], actor_user_id=values["actor_user_id"],
                        )])
                        self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                                 [AidApplication.STATUS_SUBMITTED, self.draft.pk])
                self.assertTrue(inserted, "The valid snapshot must precede the rejected evidence mutation.")
                self.assert_draft_without_submission()
                questionnaire = SyntheticQuestionnaireDraft.objects.get(application=self.draft)
                self.assertEqual(questionnaire.revision, values["questionnaire_revision"])
                self.assertEqual(bytes(questionnaire.ciphertext), bytes(values["questionnaire_ciphertext"]))
                self.assertIsNone(SyntheticConsentReceipt.objects.get(pk=self.consent.pk).withdrawn_at)

    def test_status_only_grant_reactivation_invalidates_initial_submission_consent(self):
        self.event()
        values = self.prospective_snapshot()
        self.reactivate_grant_using_status_updates()
        with self.assertRaises(SubmissionContractError):
            self.submit()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SyntheticFinalSubmission.objects.bulk_create([SyntheticFinalSubmission(**values)])
                SyntheticFinalSubmissionAudit.objects.bulk_create([SyntheticFinalSubmissionAudit(
                    submission_id=values["id"], actor_user_id=values["actor_user_id"],
                )])
                self.raw("UPDATE financial_aid_aidapplication SET status=%s WHERE id=%s",
                         [AidApplication.STATUS_SUBMITTED, self.draft.pk])
        self.assert_draft_without_submission()

    def test_status_only_grant_reactivation_invalidates_exact_retry_consent(self):
        self.event()
        action = uuid4()
        snapshot = self.submit(action_id=action)
        self.reactivate_grant_using_status_updates()
        with self.assertRaises(SubmissionContractError):
            self.submit(action_id=action)
        self.assertEqual(read_fictional_final_submission(**self.scope).pk, snapshot.pk)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_fresh_collection_consent_uses_the_new_grant_epoch_after_status_only_reactivation(self):
        grant = self.reactivate_grant_using_status_updates()
        fresh = record_collection_consent(**self.scope, action_id=uuid4(), use_affirmed=True,
                                          use_version=USE_CONSENT_VERSION)
        self.assertNotEqual(fresh.pk, self.collection.pk)
        self.assertEqual(fresh.grant_epoch, grant.updated_at)
        self.assertGreater(fresh.grant_epoch, self.collection.grant_epoch)
        with self.assertRaisesRegex(SubmissionContractError, "^consent_action_conflict$"):
            record_collection_consent(**self.scope, action_id=self.collection.action_id, use_affirmed=True,
                                      use_version=USE_CONSENT_VERSION)
        self.assertEqual(SyntheticConsentReceipt.objects.filter(
            application=self.draft, review__isnull=True,
        ).count(), 2)
        self.collection.refresh_from_db()
        self.assertIsNone(self.collection.withdrawn_at)
        self.assert_draft_without_submission()

    def test_upgrade_repairs_preexisting_stale_epoch_without_rewriting_consent(self):
        grant = self.reactivate_grant_using_status_updates()
        # Reproduce a 0020 database whose status-only writes left the epoch
        # unchanged, while its immutable transition journal recorded the cycle.
        HouseholdAccess.objects.filter(pk=grant.pk).update(updated_at=self.collection.grant_epoch)
        migration = import_module("jireh.financial_aid.migrations.0021_synthetic_final_submission")
        with connection.schema_editor(atomic=False) as schema_editor:
            migration.repair_grant_epochs(None, schema_editor)
        grant.refresh_from_db()
        self.assertGreater(grant.updated_at, self.collection.grant_epoch)
        fresh = record_collection_consent(**self.scope, action_id=uuid4(), use_affirmed=True,
                                          use_version=USE_CONSENT_VERSION)
        self.assertEqual(fresh.grant_epoch, grant.updated_at)
        self.collection.refresh_from_db()
        self.assertIsNone(self.collection.withdrawn_at)
        with self.assertRaisesRegex(SubmissionContractError, "^consent_action_conflict$"):
            record_collection_consent(**self.scope, action_id=self.collection.action_id, use_affirmed=True,
                                      use_version=USE_CONSENT_VERSION)

    def test_concurrent_exact_submissions_share_one_snapshot_and_audit(self):
        self.event()
        action = uuid4()
        results = self.parallel(lambda: self.submit(action_id=action).pk,
                                lambda: self.submit(action_id=action).pk)
        self.assertEqual([kind for kind, _ in results], ["ok", "ok"], results)
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_concurrent_conflicting_actions_have_one_winner(self):
        self.event()
        first, second = uuid4(), uuid4()
        results = self.parallel(lambda: self.submit(action_id=first).pk,
                                lambda: self.submit(action_id=second).pk)
        self.assertEqual(sorted(kind for kind, _ in results), ["SubmissionContractError", "ok"], results)
        self.assertIn(("SubmissionContractError", "submission_prior_snapshot_conflict"), results)
        self.assertEqual(SyntheticFinalSubmission.objects.count(), 1)
        self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)

    def test_concurrent_answer_edit_and_submission_cannot_mix_revisions(self):
        self.event()
        changed = deepcopy(self.answers)
        changed["income"][0]["amount"] += 100

        def edit():
            return save_fictional_questionnaire(**self.scope, answers=changed, expected_revision=1,
                catalog=self.catalog, policy=self.policy, key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)

        submit_result, edit_result = self.parallel(lambda: self.submit().pk, edit)
        self.draft.refresh_from_db()
        if submit_result[0] == "ok":
            self.assertEqual(edit_result[0], "Http404", (submit_result, edit_result))
            self.assertEqual(self.draft.status, AidApplication.STATUS_SUBMITTED)
            snapshot = SyntheticFinalSubmission.objects.get()
            self.assertEqual(snapshot.questionnaire_revision, 1)
            self.assertEqual(snapshot_evidence(snapshot,
                key=settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY)["answers"], self.answers)
            self.assertEqual(SyntheticFinalSubmissionAudit.objects.count(), 1)
        else:
            self.assertEqual(submit_result, ("SubmissionContractError", "submission_review_changed"))
            self.assertEqual(edit_result, ("ok", 2))
            self.assert_draft_without_submission()
        self.assertEqual(SyntheticPendingPayment.objects.count(), 1)
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)


@skipUnless(connection.vendor == "postgresql", "Actual restricted PostgreSQL login required")
@override_settings(**_FINAL_SETTINGS)
class RestrictedCatalogReviewBindingTests(RestrictedPostgresLoginMixin, FinalSubmissionFixture, TransactionTestCase):
    def setUp(self):
        self.setUpTestData()
        super().setUp()

    prospective_snapshot = FinalSubmissionPostgresTests.prospective_snapshot

    def test_restricted_submit_rejects_stale_catalog_and_noncurrent_snapshot(self):
        from psycopg.errors import CheckViolation
        from psycopg import IsolationLevel

        self.event()
        values = self.prospective_snapshot()
        sql = "SELECT public.jireh_restricted_submit_v1(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
        args = tuple(values[name] for name in ("id", "action_id", "actor_user_id", "application_id",
            "consent_id", "settlement_id", "questionnaire_id", "questionnaire_revision",
            "review_digest", "plan_id", "evidence_ciphertext"))
        # The same actual-role transition must work before changing the catalog.
        with self.customer_connection() as customer:
            self.assertEqual(customer.execute(sql, args).fetchone()[0], values["id"])
            customer.execute("SET CONSTRAINTS ALL IMMEDIATE")
            customer.rollback()
        self.assert_draft_without_submission()
        for isolation in (IsolationLevel.REPEATABLE_READ, IsolationLevel.SERIALIZABLE):
            with self.subTest(isolation=isolation), self.assertRaisesRegex(CheckViolation,
                    "School question binding requires current transaction snapshot"), self.customer_connection() as customer:
                customer.isolation_level = isolation
                customer.execute(sql, args)
        self.publish_question_catalog()
        with self.assertRaisesRegex(CheckViolation, "Invalid submitted evidence binding"), self.customer_connection() as customer:
            customer.execute(sql, args)
        self.assert_draft_without_submission()
        self.assertEqual(SyntheticPaymentEvent.objects.count(), 1)
        # Customer INSERT privilege cannot create a fresh review bearing the old catalog revision.
        review = self.consent.review
        with self.assertRaisesRegex(CheckViolation, "Invalid fictional review evidence"), self.customer_connection() as customer:
            customer.execute("INSERT INTO public.financial_aid_syntheticapplicationreview "
                "(id,created_at,updated_at,questionnaire_id,actor_user_id,questionnaire_revision,"
                "state_digest,school_question_revision,disclosure_version) "
                "VALUES (%s,clock_timestamp(),clock_timestamp(),%s,%s,%s,%s,%s,%s)",
                (uuid4(), review.questionnaire_id, review.actor_user_id, review.questionnaire_revision,
                 "0" * 64, 0, review.disclosure_version))
