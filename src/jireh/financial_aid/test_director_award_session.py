"""Synthetic persisted E06 stage acceptance using existing submitted cases."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jireh.schools.models import SchoolStaffAccess
from .director_award_preview import DirectorAwardPreviewError
from .director_award_session import (
    DirectorAwardInput, commit_director_session, configure_director_session, preview_director_session,
    read_director_session, save_director_session_buckets, stage_director_session_awards, verify_director_session,
)
from .models import SyntheticDirectorAwardSessionEvent as Event, SyntheticStudentAidDecision
from .submitted_aid_policy import SubmittedAidError
from .test_submitted_aid import GeographicCustomerLoginFixture, SubmittedAidFixtureMixin, _SETTINGS


@override_settings(**_SETTINGS)
class DirectorAwardSessionTests(SubmittedAidFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.session_scope = {k: v for k, v in self.director_scope.items() if k != "application_id"}
        self.session_scope["session_id"] = uuid4()

    def transition(self, operation, revision, *, action_id=None, **data):
        return operation(**self.session_scope, expected_revision=revision,
                         action_id=action_id or uuid4(), **data)

    def configure(self):
        return self.transition(configure_director_session, 0)

    def buckets(self):
        return self.transition(save_director_session_buckets, 1, buckets=("need", "merit"))

    def award(self, assessment, **changes):
        return replace(DirectorAwardInput(uuid4(), self.draft.pk, assessment.pk, self.selection.pk,
                                          "need", 0, 40000, "Fictional confidential rationale"), **changes)

    def test_persisted_four_stages_encrypt_state_and_never_write_awards(self):
        assessment = self.assess()
        self.assertEqual(type(self.fixture["director_a"].pk), int)
        self.configure()
        self.buckets()
        self.transition(stage_director_session_awards, 2, awards=(self.award(assessment),))
        receipt = self.transition(preview_director_session, 3)
        self.assertEqual(receipt.stage, Event.PREVIEWED)
        self.assertEqual(receipt.projected_allocated_cents, 40000)
        self.assertEqual(read_director_session(**self.session_scope), receipt)
        self.assertEqual(list(Event.objects.order_by("revision").values_list("stage", flat=True)), list(Event.STAGES[:4]))
        for row in Event.objects.all():
            self.assertNotIn(b"Fictional confidential rationale", bytes(row.payload_ciphertext))
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_exact_retry_conflict_and_revision_checks(self):
        action = uuid4()
        first = self.transition(configure_director_session, 0, action_id=action)
        self.assertEqual(first, self.transition(configure_director_session, 0, action_id=action))
        self.buckets()
        with self.assertRaisesRegex(SubmittedAidError, "action_conflict"):
            self.transition(save_director_session_buckets, 1, action_id=action, buckets=("need",))
        with self.assertRaisesRegex(SubmittedAidError, "revision_changed"):
            self.transition(save_director_session_buckets, 1, buckets=("need",))
        self.assertEqual(Event.objects.count(), 2)

    def test_empty_cycle_persists_preview_and_bucket_change_invalidates_it(self):
        self.configure()
        self.buckets()
        self.transition(stage_director_session_awards, 2, awards=())
        first = self.transition(preview_director_session, 3)
        second = self.transition(preview_director_session, 4)
        self.assertEqual(first.preview_digest, second.preview_digest)
        self.assertEqual(second.projected_allocated_cents, 0)
        reset = self.transition(save_director_session_buckets, 5, buckets=("mission",))
        self.assertIsNone(reset.preview_digest)
        with self.assertRaisesRegex(SubmittedAidError, "stage_invalid"):
            self.transition(preview_director_session, 6)
        self.assertEqual(Event.objects.count(), 6)

    def test_foreign_year_revocation_and_restricted_profile_fail_closed(self):
        self.configure()
        with self.assertRaises(Http404):
            read_director_session(**(self.session_scope | {"academic_year_id": self.fixture["year_b"].pk}))
        with self.assertRaises(PermissionDenied):
            read_director_session(**(self.session_scope | {"user": self.scope["user"]}))
        with patch("jireh.financial_aid.director_award_session.restricted_profile_requested", return_value=True):
            with self.assertRaises(Http404):
                read_director_session(**self.session_scope)
        SchoolStaffAccess.objects.filter(user=self.fixture["director_a"], school_id=self.scope["school_id"]).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            read_director_session(**self.session_scope)
        self.assertEqual(Event.objects.count(), 1)

    def test_award_conflict_and_stale_revision_hold_preview(self):
        assessment = self.assess()
        self.configure()
        self.buckets()
        award = self.award(assessment)
        with self.assertRaisesRegex(SubmittedAidError, "duplicate_award"):
            self.transition(stage_director_session_awards, 2, awards=(award, replace(award, action_id=uuid4())))
        self.transition(stage_director_session_awards, 2, awards=(award,))
        self.decide_aid(assessment)
        with self.assertRaisesRegex(SubmittedAidError, "revision_changed"):
            self.transition(preview_director_session, 3)
        self.assertEqual(Event.objects.count(), 3)

    def test_same_total_new_decision_changes_preview_digest(self):
        assessment = self.assess()
        self.decide_aid(assessment)
        self.configure()
        self.buckets()
        self.transition(stage_director_session_awards, 2, awards=())
        before = self.transition(preview_director_session, 3)
        self.decide_aid(assessment, expected_revision=1, amount_cents=40000,
                        reason="Fictional independently reviewed adjustment")
        after = self.transition(preview_director_session, 4)
        self.assertEqual(before.projected_allocated_cents, after.projected_allocated_cents)
        self.assertNotEqual(before.preview_digest, after.preview_digest)

    def test_policy_change_blocks_new_session_transitions_not_historical_receipt(self):
        from .submitted_aid import record_synthetic_aid_policy

        first = self.configure()
        record_synthetic_aid_policy(user=self.session_scope["user"],
            school_id=self.session_scope["school_id"], academic_year_id=self.session_scope["academic_year_id"],
            plan_id=self.plan.pk, action_id=uuid4(), expected_revision=1,
            version="fictional-director-session-v2", policy_payload=self.payload)
        with self.assertRaisesRegex(SubmittedAidError, "policy_changed"):
            self.buckets()
        self.assertEqual(read_director_session(**self.session_scope), first)
        self.assertEqual(Event.objects.count(), 1)

    def test_encrypted_history_and_model_mutation_denial(self):
        receipt = self.configure()
        row = Event.objects.get(pk=receipt.event_id)
        with self.assertRaises(ValidationError):
            row.save()
        with self.assertRaises(ValidationError):
            row.delete()
        if connection.vendor == "sqlite":
            # SQLite is diagnostic only. PostgreSQL has an append-only trigger.
            changed = bytearray(row.payload_ciphertext)
            changed[-1] ^= 1
            Event.objects.filter(pk=row.pk).update(payload_ciphertext=bytes(changed))
            with self.assertRaisesRegex(SubmittedAidError, "session_integrity"):
                read_director_session(**self.session_scope)

    @skipUnless(connection.vendor == "postgresql", "Requires actual PostgreSQL trigger")
    def test_postgresql_raw_history_mutation_denied(self):
        receipt = self.configure()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Event.objects.filter(pk=receipt.event_id).update(revision=2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Event.objects.filter(pk=receipt.event_id).delete()
        self.assertEqual(read_director_session(**self.session_scope), receipt)

    def prepare_cycle(self, awards):
        self.configure()
        self.buckets()
        self.transition(stage_director_session_awards, 2, awards=awards)
        return self.transition(preview_director_session, 3)

    def commit(self, preview, *, action_id=None):
        return self.transition(commit_director_session, preview.revision, action_id=action_id,
                               preview_digest=preview.preview_digest, confirm=True)

    def test_commit_exact_retry_and_verify_after_historical_supersession(self):
        assessment = self.assess()
        preview = self.prepare_cycle((self.award(assessment),))
        action = uuid4()
        committed = self.commit(preview, action_id=action)
        self.assertEqual(committed.stage, Event.COMMITTED)
        self.assertEqual(len(committed.decision_ids), 1)
        self.assertEqual(read_director_session(**self.session_scope), committed)
        original = SyntheticStudentAidDecision.objects.get(pk=committed.decision_ids[0])
        self.assertEqual(original.amount_cents, 40000)
        self.decide_aid(assessment, expected_revision=1, amount_cents=30000)
        verify_action = uuid4()
        verified = self.transition(verify_director_session, 5, action_id=verify_action,
                                   commit_digest=committed.commit_digest)
        self.assertEqual(verified.stage, Event.VERIFIED)
        self.assertEqual(verified.decision_ids, committed.decision_ids)
        self.assertEqual(self.commit(preview, action_id=action), committed)
        self.assertEqual(self.transition(verify_director_session, 5, action_id=verify_action,
                                        commit_digest=committed.commit_digest), verified)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 2)
        with self.assertRaisesRegex(SubmittedAidError, "stage_invalid"):
            self.transition(save_director_session_buckets, 6, buckets=("need",))

    def test_empty_cycle_commits_and_verifies_without_journal_decisions(self):
        preview = self.prepare_cycle(())
        with self.assertRaisesRegex(SubmittedAidError, "confirmation_required"):
            self.transition(commit_director_session, 4, preview_digest=preview.preview_digest, confirm=False)
        committed = self.commit(preview)
        self.assertEqual(committed.decision_ids, ())
        self.assertIsNotNone(committed.commit_digest)
        self.assertEqual(Event.objects.count(), 5)
        with self.assertRaisesRegex(SubmittedAidError, "commit_mismatch"):
            self.transition(verify_director_session, 5, commit_digest="0" * 64)
        verified = self.transition(verify_director_session, 5, commit_digest=committed.commit_digest)
        self.assertEqual(verified.decision_ids, ())
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())

    def test_explicit_zero_produces_a_journal_decision(self):
        preview = self.prepare_cycle((self.award(self.assess(), amount_cents=0),))
        committed = self.commit(preview)
        self.assertEqual(SyntheticStudentAidDecision.objects.get(pk=committed.decision_ids[0]).amount_cents, 0)
        verified = self.transition(verify_director_session, 5, commit_digest=committed.commit_digest)
        self.assertEqual(verified.decision_ids, committed.decision_ids)

    def test_same_total_stale_preview_cannot_commit(self):
        assessment = self.assess()
        self.decide_aid(assessment)
        preview = self.prepare_cycle(())
        self.decide_aid(assessment, expected_revision=1, amount_cents=40000)
        with self.assertRaisesRegex(ValueError, "preview_changed"):
            self.commit(preview)
        self.assertEqual(read_director_session(**self.session_scope), preview)

    def test_same_grant_new_epoch_requires_fresh_preview(self):
        preview = self.prepare_cycle(())
        SchoolStaffAccess.objects.filter(user=self.fixture["director_a"], school_id=self.scope["school_id"]).update(
            updated_at=timezone.now())
        with self.assertRaisesRegex(DirectorAwardPreviewError, "preview_changed"):
            self.commit(preview)
        refreshed = self.transition(preview_director_session, preview.revision)
        self.assertNotEqual(refreshed.preview_digest, preview.preview_digest)
        self.assertEqual(self.commit(refreshed).stage, Event.COMMITTED)

    def test_financial_rejection_rolls_back_earlier_valid_decision_and_receipt(self):
        policy = deepcopy(self.payload)
        policy["bucket_rules"]["merit"]["maximum_award_cents"] = 10000
        self.next_policy(policy)
        assessment = self.assess()
        preview = self.prepare_cycle((self.award(assessment, amount_cents=20000),
                                      self.award(assessment, bucket="merit", amount_cents=30000)))
        with self.assertRaisesRegex(SubmittedAidError, "award_cap_exceeded"):
            self.commit(preview)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
        self.assertEqual(read_director_session(**self.session_scope), preview)

@skipUnless(connection.vendor == "postgresql", "Requires independent PostgreSQL 16 transactions")
@override_settings(**_SETTINGS)
class DirectorAwardConcurrentTests(SubmittedAidFixtureMixin, TransactionTestCase):
    transition = DirectorAwardSessionTests.transition
    configure = DirectorAwardSessionTests.configure
    buckets = DirectorAwardSessionTests.buckets
    award = DirectorAwardSessionTests.award
    prepare_cycle = DirectorAwardSessionTests.prepare_cycle

    def setUp(self):
        self.setUpTestData()
        super().setUp()
        self.session_scope = {k: v for k, v in self.director_scope.items() if k != "application_id"}
        self.session_scope["session_id"] = uuid4()

    def commit_args(self, preview):
        return self.session_scope | dict(action_id=uuid4(), expected_revision=preview.revision,
                                         confirm=True, preview_digest=preview.preview_digest)

    def run_concurrently(self, *actions):
        barrier = Barrier(len(actions))

        def run(action):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '15s'")
                barrier.wait(timeout=10)
                try:
                    return action()
                except (SubmittedAidError, DirectorAwardPreviewError) as error:
                    return str(error)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=len(actions)) as executor:
            return list(executor.map(run, actions, timeout=25))

    def test_concurrent_retry_commits_one_receipt_and_one_decision(self):
        preview = self.prepare_cycle((self.award(self.assess()),))
        args = self.commit_args(preview)
        first, second = self.run_concurrently(lambda: commit_director_session(**args),
                                              lambda: commit_director_session(**args))
        self.assertEqual(first, second)
        self.assertEqual(first.stage, Event.COMMITTED)
        self.assertEqual(Event.objects.filter(stage=Event.COMMITTED).count(), 1)
        self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)

    def test_different_cycles_compete_for_same_allocation_and_budget(self):
        assessment = self.assess()
        first = self.prepare_cycle((self.award(assessment, amount_cents=60000),))
        first_args = self.commit_args(first)
        self.session_scope["session_id"] = uuid4()
        self.configure()
        self.transition(save_director_session_buckets, 1, buckets=("mission",))
        self.transition(stage_director_session_awards, 2,
                        awards=(self.award(assessment, bucket="mission", amount_cents=60000),))
        second = self.transition(preview_director_session, 3)
        second_args = self.commit_args(second)
        results = self.run_concurrently(lambda: commit_director_session(**first_args),
                                        lambda: commit_director_session(**second_args))
        self.assertIn("director_award_preview_preview_changed", results)
        self.assertEqual(Event.objects.filter(stage=Event.COMMITTED).count(), 1)
        self.assertEqual(list(SyntheticStudentAidDecision.objects.values_list("amount_cents", flat=True)), [60000])


@skipUnless(connection.vendor == "postgresql", "Requires an actual PostgreSQL customer login")
@override_settings(**_SETTINGS)
class RestrictedDirectorAwardSessionTests(GeographicCustomerLoginFixture, TransactionTestCase):
    def test_actual_login_has_scoped_routines_and_no_direct_table_permissions(self):
        from django.conf import settings
        from django.db import DatabaseError
        from psycopg.errors import InsufficientPrivilege
        from jireh.runtime import restricted_transition_client as transitions
        from .director_award_session import list_director_sessions

        assessment = self.assess()
        scope = {k: v for k, v in self.director_scope.items() if k != "application_id"}
        scope["session_id"] = uuid4()
        award = DirectorAwardInput(uuid4(), self.draft.pk, assessment.pk, self.selection.pk, "need",
                                   0, 40000, "Fictional decision through the restricted login.")
        with self.actual_customer(settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY):
            def transition(operation, revision, **values):
                return operation(**scope, action_id=uuid4(), expected_revision=revision, **values)

            transition(configure_director_session, 0)
            transition(save_director_session_buckets, 1, buckets=("need",))
            transition(stage_director_session_awards, 2, awards=(award,))
            preview = transition(preview_director_session, 3)
            receipt = transition(commit_director_session, 4, preview_digest=preview.preview_digest, confirm=True)
            verified = transition(verify_director_session, 5, commit_digest=receipt.commit_digest)
            self.assertEqual(verified.stage, Event.VERIFIED)
            self.assertEqual(verified.decision_ids, receipt.decision_ids)
            self.assertEqual(read_director_session(**scope), verified)
            rows = list_director_sessions(**{k: v for k, v in scope.items() if k != "session_id"})
            self.assertEqual([(row["session_id"], row["stage"]) for row in rows],
                             [(str(scope["session_id"]), Event.VERIFIED)])
            with self.assertRaises(IntegrityError), transaction.atomic():
                transitions.director_session_read(actor_id=scope["user"].pk, school_id=scope["school_id"],
                    academic_year_id=scope["academic_year_id"], grant_id=uuid4(), session_id=scope["session_id"],
                    lookup="head", identity=scope["session_id"], before=1)
            for statement in ("SELECT * FROM {}", "INSERT INTO {} DEFAULT VALUES",
                              "UPDATE {} SET revision=revision", "DELETE FROM {}"):
                with self.assertRaises(DatabaseError) as caught, transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute(statement.format(Event._meta.db_table))
                self.assertIsInstance(caught.exception.__cause__, InsufficientPrivilege)
        self.assertEqual(Event.objects.filter(session_id=scope["session_id"]).count(), 6)
        self.assertEqual(SyntheticStudentAidDecision.objects.get(pk=receipt.decision_ids[0]).amount_cents, 40000)

    def test_completed_history_blocks_schema_reversal(self):
        from importlib import import_module
        from django.apps import apps

        migration = import_module("jireh.financial_aid.migrations.0043_director_award_completion")
        scope = {k: v for k, v in self.director_scope.items() if k != "application_id"}
        scope["session_id"] = uuid4()

        def transition(operation, revision, **values):
            return operation(**scope, action_id=uuid4(), expected_revision=revision, **values)

        transition(configure_director_session, 0)
        transition(save_director_session_buckets, 1, buckets=("need",))
        transition(stage_director_session_awards, 2, awards=())
        preview = transition(preview_director_session, 3)
        committed = transition(commit_director_session, 4, preview_digest=preview.preview_digest, confirm=True)
        with self.assertRaisesRegex(RuntimeError, "Retain completed director session history"), connection.schema_editor() as editor:
            migration.restore_guard(apps, editor)
        self.assertEqual(read_director_session(**scope), committed)


@skipUnless(connection.vendor == "postgresql", "Requires an actual durable PostgreSQL customer login")
@override_settings(**_SETTINGS)
class DurableDirectorAwardSessionTests(GeographicCustomerLoginFixture, TransactionTestCase):
    from jireh.runtime.restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX as customer_role_prefix

    durable_geographic = True

    def test_empty_cycle_requires_current_school_year_admission(self):
        from django.conf import settings
        from django.utils import timezone
        from jireh.schools.models import SyntheticFinancialScopeAdmission

        key = settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY
        scope = {k: v for k, v in self.director_scope.items() if k != "application_id"}
        scope["session_id"] = uuid4()

        def transition(operation, revision, **values):
            return operation(**scope, action_id=uuid4(), expected_revision=revision, **values)

        with self.actual_customer(key), self.assertRaises(IntegrityError):
            transition(configure_director_session, 0)
        admission = SyntheticFinancialScopeAdmission.objects.create(
            school_id=scope["school_id"], academic_year_id=scope["academic_year_id"],
            household_id=self.scope["household_id"], evidence_sha256="a" * 64)
        with self.actual_customer(key):
            transition(configure_director_session, 0)
            transition(save_director_session_buckets, 1, buckets=("need",))
            transition(stage_director_session_awards, 2, awards=())
            preview = transition(preview_director_session, 3)
            committed = transition(commit_director_session, 4, preview_digest=preview.preview_digest, confirm=True)
            verified = transition(verify_director_session, 5, commit_digest=committed.commit_digest)
            self.assertEqual(verified.stage, Event.VERIFIED)
            self.assertEqual(verified.decision_ids, ())
        admission.revoked_at = timezone.now()
        admission.save()
        with self.actual_customer(key), self.assertRaises(IntegrityError):
            read_director_session(**scope)
        self.assertEqual(Event.objects.filter(session_id=scope["session_id"]).count(), 6)
        self.assertFalse(SyntheticStudentAidDecision.objects.exists())
