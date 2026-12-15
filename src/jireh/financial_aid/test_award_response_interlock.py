"""Independent interlock diagnostics and supported Django ledger acceptance."""
from types import SimpleNamespace
import os
import unittest

from . import test_award_response_economics as fixture
from .award_response_contract import AwardResponseError, Status
from .award_response_db import EVENT_TABLE
from .award_response_interlock import check_successor, permit_exact_zero

uid = fixture.uid


class AwardResponseInterlockTests(unittest.TestCase):
    connect = fixture.AwardResponseEconomicsTests.connect
    event = fixture.AwardResponseEconomicsTests.event
    record = fixture.AwardResponseEconomicsTests.record
    read = fixture.AwardResponseEconomicsTests.read
    counts = fixture.AwardResponseEconomicsTests.counts
    release = fixture.AwardResponseEconomicsTests.release

    def setUp(self):
        fixture.AwardResponseEconomicsTests.setUp(self)
        self.prior = SimpleNamespace(pk=self.decision.decision_id)
        self.successor = dict(action_id=uid(103), actor_user_id=self.director.actor_id,
            assessment_id=self.decision.assessment_id, selection_id=self.decision.selection_id,
            bucket=self.decision.bucket, revision=self.decision.revision + 1, amount_cents=0)

    def check(self, published=True, **changes):
        check_successor(SimpleNamespace(**(self.successor | changes)), self.prior, published=published)

    def test_ordinary_adjustment_denied_only_for_published_offer(self):
        for amount in (0, 1, 12500):
            self.check(published=False, amount_cents=amount)
            with self.assertRaisesRegex(AwardResponseError, "published_offer"):
                self.check(amount_cents=amount)

    def test_only_exact_zero_successor_allowed_inside_private_scope(self):
        with permit_exact_zero(self.decision, uid(103), self.director.actor_id):
            self.check()
            for changes in (dict(amount_cents=1), dict(action_id=uid(104)), dict(actor_user_id=99),
                            dict(assessment_id=uid(99)), dict(selection_id=uid(99)), dict(bucket="merit"),
                            dict(revision=3)):
                with self.subTest(changes=changes), self.assertRaises(AwardResponseError):
                    self.check(**changes)
            with self.assertRaisesRegex(AwardResponseError, "nested"), permit_exact_zero(
                    self.decision, uid(103), self.director.actor_id):
                pass
        with self.assertRaises(AwardResponseError):
            self.check()

    def test_private_scope_resets_on_failure(self):
        with self.assertRaises(RuntimeError), permit_exact_zero(self.decision, uid(103), self.director.actor_id):
            raise RuntimeError("fixture rollback")
        with self.assertRaises(AwardResponseError):
            self.check()

    def test_economic_link_persisted_and_authenticated_on_replay(self):
        self.record(self.decline)
        state, _ = self.release()
        links = self.db.execute(f"SELECT successor_id FROM {EVENT_TABLE} ORDER BY revision").fetchall()
        self.assertEqual(links, [(None,), (None,), (uid(90).hex,)])
        self.assertEqual(state.status, Status.DECLINED)
        self.assertEqual(self.release(), (state, True))
        self.assertEqual(self.read().readback.state.release_decision_id, uid(90))

    def test_tampered_link_fails_closed_on_read_and_retry(self):
        self.record(self.decline)
        self.release()
        for target in (None, uid(91).hex):
            with self.db:
                self.db.execute(f"UPDATE {EVENT_TABLE} SET successor_id=? WHERE revision=3", (target,))
            with self.assertRaisesRegex(AwardResponseError, "link_mismatch"):
                self.read()
            with self.assertRaisesRegex(AwardResponseError, "link_mismatch"):
                self.release()
        self.assertEqual(self.counts(), (1, 1, 3, 3))

    def test_noneconomic_event_cannot_claim_a_successor_on_readback(self):
        self.record(self.accept)
        with self.db:
            self.db.execute(f"UPDATE {EVENT_TABLE} SET successor_id=? WHERE revision=2", (uid(91).hex,))
        with self.assertRaisesRegex(AwardResponseError, "link_mismatch"):
            self.read()
        with self.assertRaisesRegex(AwardResponseError, "link_mismatch"):
            self.record(self.accept)


# The pure diagnostics above run without Django. The two approved settings
# run the actual migrated Django ledger tests below via the Django test runner.
if os.environ.get("DJANGO_SETTINGS_MODULE") in (
        "jireh.schools.test_settings", "jireh.schools.postgres_test_settings"):
    from datetime import UTC
    from hashlib import sha256
    from uuid import uuid4

    from django.db import IntegrityError, connection, transaction
    from django.test import TransactionTestCase, override_settings

    from .award_response_contract import Action, Authority, AwardScope, Event, Offer, Role
    from .award_response_db import record_award_response, read_award_response
    from .award_response_db_models import SyntheticAwardResponseEvent
    from .award_response_economics import _DjangoLedger, record_director_economic_response
    from .award_response_persistence import OfferIdentity
    from .models import SyntheticStudentAidDecision, SyntheticStudentAidDecisionAudit
    from .submitted_aid import _actor, _case, _key, _not_family
    from .submitted_aid_policy import PERMISSIONS, SubmittedAidError
    from .test_submitted_aid import SubmittedAidFixtureMixin, _SETTINGS

    @override_settings(**_SETTINGS)
    class AwardResponseDjangoInterlockTests(SubmittedAidFixtureMixin, TransactionTestCase):
        def setUp(self):
            self.setUpTestData()
            super().setUp()
            self.assessment = self.assess()
            self.approved = self.decide_aid(self.assessment)
            self.director = self.director_scope["user"]
            scope = AwardScope(self.scope["school_id"], self.scope["academic_year_id"],
                               self.scope["household_id"], self.draft.pk, self.original.pk)
            with transaction.atomic():
                _, actor, grant = _actor(self.director, scope.school_id, PERMISSIONS["decide"])
                _, original = _case(scope.school_id, scope.academic_year_id, scope.application_id)
                _not_family(actor, original)
                evidence = _DjangoLedger(user=actor, scope=scope, key=_key()).receipt(self.approved.pk).decision
                self.offer = Offer(uuid4(), evidence, "b" * 64)
                self.identity = OfferIdentity(scope, self.offer.offer_id, evidence.decision_id)
                authority = Authority(scope, Role.DIRECTOR, actor.pk, grant.pk,
                    sha256(grant.updated_at.astimezone(UTC).isoformat(timespec="microseconds").encode("ascii")).hexdigest())
                record_award_response(offer=self.offer, event=Event(uuid4(), 1, Action.PUBLISH, authority,
                    self.offer.digest(), True), current_authority=authority, current_decision=evidence)

        def test_published_offer_blocks_ordinary_ledger_adjustment(self):
            for amount in (0, 20000):
                with self.subTest(amount=amount), self.assertRaisesRegex(SubmittedAidError, "published_offer_requires_response"):
                    self.decide_aid(self.assessment, expected_revision=1, amount_cents=amount)
            self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)
            self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 1)

        def test_existing_ledger_reversal_and_history_commit_together(self):
            action_id = uuid4()
            args = dict(user=self.director, identity=self.identity, action_id=action_id, action=Action.REVERSE,
                        revision=2, offer_sha256=self.offer.digest(), confirmed=True, reason="Fictional reversal")
            state, replay = record_director_economic_response(**args)
            self.assertFalse(replay)
            self.assertEqual((state.status, state.reserved_cents), (Status.REVERSED, 0))
            successor = SyntheticStudentAidDecision.objects.get(action_id=action_id)
            self.assertEqual((successor.supersedes_id, successor.amount_cents), (self.approved.pk, 0))
            self.assertEqual(SyntheticAwardResponseEvent.objects.get(action_id=action_id).successor_id, successor.pk)
            self.assertEqual(record_director_economic_response(**args), (state, True))
            with transaction.atomic():
                self.assertEqual(read_award_response(identity=self.identity).readback.state, state)
            self.assertEqual(SyntheticStudentAidDecision.objects.count(), 2)
            self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 2)

        def test_postgres_rejects_zero_writer_without_linked_event(self):
            if connection.vendor != "postgresql":
                self.skipTest("PostgreSQL deferred interlock required.")
            action_id = uuid4()
            with self.assertRaises(IntegrityError), transaction.atomic(), permit_exact_zero(
                    self.offer.decision, action_id, self.director.pk):
                self.decide_aid(self.assessment, action_id=action_id, expected_revision=1, amount_cents=0)
            self.assertEqual(SyntheticStudentAidDecision.objects.count(), 1)
            self.assertEqual(SyntheticStudentAidDecisionAudit.objects.count(), 1)
