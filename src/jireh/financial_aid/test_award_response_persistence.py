"""E08 storage representation tests; no production DB or authority claims."""
from dataclasses import replace
import unittest
from uuid import UUID

from .award_response_contract import (
    Action, Authority, AwardResponseError, AwardScope, DecisionEvidence, Event, Offer,
    ReleaseEvidence, Role, Status,
)
from .award_response_persistence import (
    MAX_OFFER_CIPHERTEXT_BYTES, OfferIdentity, StoredHead, prepare_append,
    prepare_publication, read_persisted_response,
)


def uid(value):
    return UUID(int=value)


class AwardResponsePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.key = bytes(range(32))
        self.scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        self.decision = DecisionEvidence(self.scope, uid(6), uid(7), uid(8), uid(9), uid(10),
            "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.offer = Offer(uid(13), self.decision, "b" * 64)
        self.identity = OfferIdentity(self.scope, self.offer.offer_id, self.decision.decision_id)
        self.director = Authority(self.scope, Role.DIRECTOR, 11, uid(12), "c" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 14, uid(15), "d" * 64)
        self.publish = self.event(Action.PUBLISH, 1, self.director)
        self.accept = self.event(Action.ACCEPT, 2, self.family)
        self.decline = self.event(Action.DECLINE, 2, self.family)
        self.first = self.publication()
        self.stored = self.first.offer_to_insert
        self.rows = (self.first.event_to_insert,)
        self.head = self.first.replacement_head

    def event(self, action, revision, authority):
        return Event(uid(100 + revision), revision, action, authority, self.offer.digest(), True)

    def publication(self, **changes):
        args = dict(offer=self.offer, event=self.publish, current_authority=self.director,
                    current_decision=self.decision, key=self.key)
        return prepare_publication(**(args | changes))

    def append(self, event, **changes):
        args = dict(stored_offer=self.stored, trusted_head=self.head, records=self.rows,
                    expected_identity=self.identity, event=event, current_authority=event.authority,
                    current_decision=event.release.decision if event.release else self.decision, key=self.key)
        return prepare_append(**(args | changes))

    def read(self, **changes):
        args = dict(stored_offer=self.stored, trusted_head=self.head, records=self.rows,
                    expected_identity=self.identity, key=self.key)
        return read_persisted_response(**(args | changes))

    def release(self, action=Action.RELEASE):
        event = self.event(action, 3, self.director)
        row = replace(self.decision, decision_id=uid(90), action_id=event.action_id, revision=2,
                      supersedes_id=self.decision.decision_id, previous_amount_cents=12500,
                      amount_cents=0, audit_sha256="e" * 64)
        return replace(event, release=ReleaseEvidence(row, 50000, 37500))

    def test_publication_persists_encrypted_offer_and_independent_head(self):
        self.assertEqual(self.stored.identity, self.identity)
        self.assertEqual(self.stored.offer_sha256, self.offer.digest())
        self.assertNotIn(b'12500', self.stored.ciphertext)
        self.assertNotIn(b'notice_sha256', self.stored.ciphertext)
        self.assertIsNone(self.first.previous_head)
        self.assertFalse(self.first.replayed)
        self.assertEqual(self.head.count, 1)
        self.assertEqual(len(self.head.authenticator), 64)
        self.assertEqual(self.read().offer, self.offer)
        self.assertEqual(self.read().readback.events, (self.publish,))
        self.assertEqual(self.read().readback.state.status, Status.OFFERED)

    def test_publication_requires_current_director_and_positive_decision(self):
        for changes in (dict(event=self.accept), dict(current_authority=self.family),
                        dict(current_decision=replace(self.decision, amount_cents=0))):
            with self.subTest(changes=tuple(changes)), self.assertRaises(AwardResponseError):
                self.publication(**changes)

    def test_append_contains_only_new_event_and_full_head_compare(self):
        second = self.append(self.accept)
        self.assertIsNone(second.offer_to_insert)
        self.assertIs(second.previous_head, self.head)
        self.assertEqual(second.event_to_insert.revision, 2)
        self.assertEqual(second.event_to_insert.previous_sha256, self.head.tail_sha256)
        self.assertEqual(second.replacement_head.count, 2)
        self.assertEqual(second.state.accepted_cents, 12500)
        self.assertEqual(self.read(trusted_head=second.replacement_head,
            records=self.rows + (second.event_to_insert,)).readback.events, (self.publish, self.accept))

    def test_exact_publication_and_response_retries_plan_no_writes(self):
        second = self.append(self.accept)
        for event in (self.publish, self.accept):
            replay = self.append(event, trusted_head=second.replacement_head,
                                 records=self.rows + (second.event_to_insert,))
            self.assertTrue(replay.replayed)
            self.assertIsNone(replay.offer_to_insert)
            self.assertIsNone(replay.event_to_insert)
            self.assertIsNone(replay.replacement_head)
            self.assertIs(replay.previous_head, second.replacement_head)
        with self.assertRaises(AwardResponseError):
            self.append(self.decline, trusted_head=second.replacement_head,
                        records=self.rows + (second.event_to_insert,))

    def test_decline_reservation_release_and_historical_readback(self):
        second = self.append(self.decline)
        rows = self.rows + (second.event_to_insert,)
        self.assertEqual(second.state.reserved_cents, 12500)
        self.assertTrue(second.state.release_required)
        event = self.release()
        third = self.append(event, records=rows, trusted_head=second.replacement_head)
        self.assertEqual(third.state.reserved_cents, 0)
        self.assertFalse(third.state.release_required)
        self.assertEqual(third.state.release_decision_id, uid(90))
        self.assertEqual(self.read(records=rows, trusted_head=second.replacement_head).readback.state.reserved_cents, 12500)
        rows += (third.event_to_insert,)
        replay = self.append(event, records=rows, trusted_head=third.replacement_head)
        self.assertTrue(replay.replayed)
        self.assertIsNone(replay.event_to_insert)

    def test_reversal_requires_zero_successor_and_removes_accepted_amount(self):
        second = self.append(self.accept)
        event = self.release(Action.REVERSE)
        kwargs = dict(records=self.rows + (second.event_to_insert,), trusted_head=second.replacement_head)
        with self.assertRaises(AwardResponseError):
            self.append(event, current_decision=self.decision, **kwargs)
        third = self.append(event, **kwargs)
        self.assertEqual(third.state.status, Status.REVERSED)
        self.assertEqual((third.state.accepted_cents, third.state.reserved_cents), (0, 0))

    def test_offer_ciphertext_digest_key_and_identity_tampering_denied(self):
        sealed = self.stored.ciphertext
        for stored in (replace(self.stored, ciphertext=sealed[:-1] + bytes([sealed[-1] ^ 1])),
                       replace(self.stored, offer_sha256="f" * 64), replace(self.stored, ciphertext=b""),
                       replace(self.stored, ciphertext=bytes(MAX_OFFER_CIPHERTEXT_BYTES + 1))):
            with self.assertRaises(AwardResponseError):
                self.read(stored_offer=stored)
        with self.assertRaises(AwardResponseError):
            self.read(key=b"z" * 32)
        for field in ("offer_id", "decision_id"):
            wrong = replace(self.identity, **{field: uid(99)})
            with self.assertRaises(AwardResponseError):
                self.read(expected_identity=wrong)
            with self.assertRaises(AwardResponseError):
                self.read(stored_offer=replace(self.stored, identity=wrong), expected_identity=wrong)

    def test_cross_scope_substitution_denied_for_every_identity_field(self):
        for field in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            wrong = replace(self.identity, scope=replace(self.scope, **{field: uid(99)}))
            with self.subTest(field=field), self.assertRaises(AwardResponseError):
                self.read(stored_offer=replace(self.stored, identity=wrong), expected_identity=wrong)

    def test_head_authentication_denies_mutation_and_genesis_substitution(self):
        for head in (replace(self.head, count=0), replace(self.head, count=True), replace(self.head, count=4),
                     replace(self.head, count=2), replace(self.head, tail_sha256="f" * 64),
                     replace(self.head, authenticator="0" * 64), None):
            with self.assertRaises(AwardResponseError):
                self.read(trusted_head=head)

    def test_head_cannot_authenticate_another_offer(self):
        other = replace(self.offer, offer_id=uid(99))
        event = replace(self.publish, offer_sha256=other.digest())
        plan = self.publication(offer=other, event=event)
        with self.assertRaises(AwardResponseError):
            self.read(trusted_head=plan.replacement_head)

    def test_truncated_reordered_and_forked_records_denied(self):
        accepted = self.append(self.accept)
        declined = self.append(self.decline)
        head = accepted.replacement_head
        for rows in ((), self.rows, (accepted.event_to_insert,) + self.rows,
                     self.rows + (declined.event_to_insert,)):
            with self.assertRaises(AwardResponseError):
                self.read(trusted_head=head, records=rows)
        with self.assertRaises(AwardResponseError):
            self.read(trusted_head=self.head, records=self.rows + (accepted.event_to_insert,))

    def test_stale_authority_and_decision_rejected(self):
        with self.assertRaises(AwardResponseError):
            self.append(self.accept, current_decision=replace(self.decision, amount_cents=12501))
        second = self.append(self.accept)
        with self.assertRaises(AwardResponseError):
            self.append(self.accept, current_authority=replace(self.family, grant_epoch_sha256="f" * 64),
                        records=self.rows + (second.event_to_insert,), trusted_head=second.replacement_head)

    def test_storage_fields_survive_independent_reconstruction(self):
        identity = OfferIdentity(self.scope, self.identity.offer_id, self.identity.decision_id)
        stored = type(self.stored)(identity, self.stored.offer_sha256, bytes(self.stored.ciphertext))
        head = StoredHead(self.head.count, self.head.tail_sha256, self.head.authenticator)
        result = self.read(stored_offer=stored, trusted_head=head)
        self.assertEqual(result.offer, self.offer)
        self.assertEqual(result.readback.events, (self.publish,))
