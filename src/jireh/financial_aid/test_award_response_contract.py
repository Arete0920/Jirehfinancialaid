"""Pure E08 evidence tests; no database or authorization claims."""
from dataclasses import replace
import unittest
from uuid import UUID

from .award_response_contract import (
    Action, Authority, AwardResponseError, AwardScope, DecisionEvidence, Event,
    Offer, ReleaseEvidence, Role, Status, append_response_event, read_response_history,
)


def uid(value):
    return UUID(int=value)


class AwardResponseContractTests(unittest.TestCase):
    def setUp(self):
        self.scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        self.decision = DecisionEvidence(self.scope, uid(6), uid(7), uid(8), uid(9), uid(10),
                                         "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.offer = Offer(uid(13), self.decision, "b" * 64)
        self.director = Authority(self.scope, Role.DIRECTOR, 11, uid(12), "c" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 14, uid(15), "d" * 64)
        self.publish = self.event(Action.PUBLISH, 1, self.director)

    def event(self, action, revision, authority, **changes):
        event = Event(uid(100 + revision), revision, action, authority, self.offer.digest(), True)
        return replace(event, **changes)

    def release(self, revision=3, action=Action.RELEASE, **changes):
        event = self.event(action, revision, self.director)
        row = replace(self.decision, decision_id=uid(99), action_id=event.action_id,
                      revision=2, supersedes_id=self.decision.decision_id,
                      previous_amount_cents=self.decision.amount_cents, amount_cents=0,
                      audit_sha256="e" * 64)
        return replace(event, release=ReleaseEvidence(row, 50000, 37500), **changes)

    def read(self, *history):
        return read_response_history(offer=self.offer, history=history)

    def append(self, history, event, current=None):
        return append_response_event(offer=self.offer, history=history, event=event,
                                     current_decision=self.decision if current is None else current)

    def test_publish_and_accept_preserve_existing_budget(self):
        self.assertEqual(self.read().status, Status.UNPUBLISHED)
        history = self.append((), self.publish)
        self.assertEqual(self.read(*history).status, Status.OFFERED)
        accept = self.event(Action.ACCEPT, 2, self.family)
        history = self.append(history, accept)
        result = self.read(*history)
        self.assertEqual(result.status, Status.ACCEPTED)
        self.assertEqual((result.reserved_cents, result.accepted_cents), (12500, 12500))
        self.assertFalse(result.release_required)
        self.assertIs(self.append(history, accept), history)

    def test_decline_does_not_create_budget_release(self):
        decline = self.event(Action.DECLINE, 2, self.family)
        history = self.append((self.publish,), decline)
        result = self.read(*history)
        self.assertEqual(result.status, Status.DECLINED)
        self.assertEqual((result.reserved_cents, result.accepted_cents), (12500, 0))
        self.assertTrue(result.release_required)
        release = self.release()
        final = self.append(history, release, release.release.decision)
        result = self.read(*final)
        self.assertEqual(result.status, Status.DECLINED)
        self.assertEqual((result.reserved_cents, result.accepted_cents), (0, 0))
        self.assertEqual(result.release_decision_id, uid(99))
        self.assertFalse(result.release_required)
        self.assertIs(self.append(final, release), final)  # Historical readback only.

    def test_accepted_reversal_uses_exact_zero_successor(self):
        accept = self.event(Action.ACCEPT, 2, self.family)
        reversal = self.release(action=Action.REVERSE)
        history = self.append((self.publish, accept), reversal, reversal.release.decision)
        self.assertEqual(self.read(*history).status, Status.REVERSED)
        self.assertEqual(self.read(*history).reserved_cents, 0)
        self.assertEqual(self.read(*history).accepted_cents, 0)
        self.assertEqual(self.read(self.publish, accept).accepted_cents, 12500)

    def test_director_can_rescind_unaccepted_offer_with_readback(self):
        reversal = self.release(revision=2, action=Action.REVERSE)
        self.assertEqual(self.read(*self.append((self.publish,), reversal, reversal.release.decision)).status,
                         Status.REVERSED)

    def test_rejects_foreign_scope(self):
        for field in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            with self.subTest(field=field):
                other = replace(self.scope, **{field: uid(998)})
                event = self.event(Action.ACCEPT, 2, replace(self.family, scope=other))
                with self.assertRaises(AwardResponseError):
                    self.append((self.publish,), event)

    def test_rejects_wrong_role_and_same_actor(self):
        for authority in (self.director, replace(self.family, actor_id=self.director.actor_id)):
            with self.subTest(authority=authority.role):
                with self.assertRaises(AwardResponseError):
                    self.read(self.publish, self.event(Action.ACCEPT, 2, authority))
        with self.assertRaises(AwardResponseError):
            self.read(self.event(Action.PUBLISH, 1, self.family))
        accept = self.event(Action.ACCEPT, 2, self.family)
        reversal = self.release(action=Action.REVERSE)
        with self.assertRaises(AwardResponseError):
            self.read(self.publish, accept, replace(reversal, authority=self.family))

    def test_rejects_unpublished_response_and_conflicting_terminal_states(self):
        with self.assertRaises(AwardResponseError):
            self.read(self.event(Action.ACCEPT, 1, self.family))
        for first, second in ((Action.ACCEPT, Action.DECLINE), (Action.DECLINE, Action.ACCEPT),
                              (Action.ACCEPT, Action.ACCEPT), (Action.DECLINE, Action.DECLINE)):
            with self.subTest(first=first, second=second):
                with self.assertRaises(AwardResponseError):
                    self.read(self.publish, self.event(first, 2, self.family), self.event(second, 3, self.family))

    def test_rejects_stale_offer_current_decision(self):
        event = self.event(Action.ACCEPT, 2, self.family)
        for field, value in (("decision_id", uid(999)), ("audit_sha256", "f" * 64),
                             ("amount_cents", 12501), ("source_version", 2), ("policy_id", uid(999))):
            with self.subTest(field=field):
                with self.assertRaises(AwardResponseError):
                    self.append((self.publish,), event, replace(self.decision, **{field: value}))

    def test_rejects_unconfirmed_and_mismatched_offer(self):
        event = self.event(Action.ACCEPT, 2, self.family)
        for invalid in (replace(event, confirmed=False), replace(event, confirmed=1),
                        replace(event, offer_sha256="0" * 64), replace(event, revision=3)):
            with self.assertRaises(AwardResponseError):
                self.append((self.publish,), invalid)
        changed = replace(self.offer, notice_sha256="f" * 64)
        with self.assertRaises(AwardResponseError):
            read_response_history(offer=changed, history=(self.publish,))

    def test_action_id_replay_is_exact_and_strictly_typed(self):
        accepted = self.event(Action.ACCEPT, 2, self.family)
        history = (self.publish, accepted)
        for altered in (replace(accepted, action=Action.DECLINE), replace(accepted, confirmed=1),
                        replace(accepted, authority=replace(self.family, grant_epoch_sha256="f" * 64)),
                        replace(self.publish, revision=True)):
            with self.assertRaises(AwardResponseError):
                self.append(history, altered)
        with self.assertRaises(AwardResponseError):
            self.read(self.publish, accepted, replace(accepted, revision=3))

    def test_rejects_invalid_release_binding_and_economic_effect(self):
        decline = self.event(Action.DECLINE, 2, self.family)
        event = self.release()
        proof = event.release
        mutations = {"scope": replace(self.scope, household_id=uid(999)), "selection_id": uid(999),
                     "bucket": "merit", "assessment_id": uid(999), "policy_id": uid(999),
                     "source_version": 2, "supersedes_id": uid(999), "revision": 3,
                     "decision_id": self.decision.decision_id, "action_id": uid(999),
                     "audit_sha256": self.decision.audit_sha256, "previous_amount_cents": 12501,
                     "amount_cents": 1, "actor_id": 19, "actor_grant_id": uid(999)}
        for field, value in mutations.items():
            with self.subTest(field=field):
                invalid = replace(event, release=replace(proof, decision=replace(proof.decision, **{field: value})))
                with self.assertRaises(AwardResponseError):
                    self.read(self.publish, decline, invalid)
        for values in ({"allocated_after_cents": 37501}, {"allocated_before_cents": 12499},
                       {"allocated_before_cents": -1}, {"allocated_after_cents": True}):
            with self.subTest(values=values):
                with self.assertRaises(AwardResponseError):
                    self.read(self.publish, decline, replace(event, release=replace(proof, **values)))
        with self.assertRaises(AwardResponseError):
            self.read(self.publish, decline, replace(event, release=None))
        with self.assertRaises(AwardResponseError):
            self.append((self.publish, decline), event)  # Current journal still has positive row.

    def test_rejects_double_release_and_republication(self):
        decline = self.event(Action.DECLINE, 2, self.family)
        release = self.release()
        history = (self.publish, decline, release)
        with self.assertRaises(AwardResponseError):
            self.read(*history, self.release(revision=4))
        with self.assertRaises(AwardResponseError):
            self.read(*history, self.event(Action.PUBLISH, 4, self.director))
        with self.assertRaises(AwardResponseError):
            self.read(self.publish, decline, self.release(action=Action.REVERSE))

    def test_rejects_release_on_response(self):
        with self.assertRaises(AwardResponseError):
            self.read(self.publish, self.event(Action.ACCEPT, 2, self.family, release=self.release().release))

    def test_rejects_malformed_money_ids_and_zero_offer(self):
        for value in (0, -1, True, 1 << 63, 1.0):
            with self.subTest(value=value):
                with self.assertRaises(AwardResponseError):
                    replace(self.offer, decision=replace(self.decision, amount_cents=value)).digest()
        for value in (UUID(int=0), "not-a-uuid"):
            with self.assertRaises(AwardResponseError):
                replace(self.offer, offer_id=value).digest()
        with self.assertRaises(AwardResponseError):
            replace(self.offer, decision=replace(self.decision, bucket="other")).digest()

    def test_rejects_noncanonical_current_row_and_evidence_types(self):
        with self.assertRaises(AwardResponseError):
            self.append((self.publish,), self.event(Action.ACCEPT, 2, self.family),
                        replace(self.decision, source_version=True))
        with self.assertRaises(AwardResponseError):
            read_response_history(offer=self.offer, history=[self.publish])
        with self.assertRaises(AwardResponseError):
            self.read(replace(self.publish, action="PUBLISH"))

    def test_digest_changes_for_each_bound_scope_and_notice(self):
        base = self.offer.digest()
        self.assertEqual(len(base), 64)
        self.assertEqual(self.offer.digest(), base)
        for field in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            changed = replace(self.decision, scope=replace(self.scope, **{field: uid(999)}))
            self.assertNotEqual(replace(self.offer, decision=changed).digest(), base)
        self.assertNotEqual(replace(self.offer, notice_sha256="f" * 64).digest(), base)

    def test_all_five_existing_buckets_are_supported(self):
        for bucket in ("need", "mission", "marketing", "merit", "hardship"):
            with self.subTest(bucket=bucket):
                self.assertEqual(len(replace(self.offer, decision=replace(self.decision, bucket=bucket)).digest()), 64)
