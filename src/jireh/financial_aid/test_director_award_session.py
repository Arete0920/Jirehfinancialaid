"""Synthetic persisted E06 stage acceptance using existing submitted cases."""
from dataclasses import replace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import TestCase, override_settings

from jireh.schools.models import SchoolStaffAccess
from .director_award_session import (
    DirectorAwardInput, configure_director_session, preview_director_session,
    read_director_session, save_director_session_buckets, stage_director_session_awards,
)
from .models import SyntheticDirectorAwardSessionEvent as Event, SyntheticStudentAidDecision
from .submitted_aid_policy import SubmittedAidError
from .test_submitted_aid import SubmittedAidFixtureMixin, _SETTINGS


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
        self.assertEqual(list(Event.objects.order_by("revision").values_list("stage", flat=True)), list(Event.STAGES))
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
