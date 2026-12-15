"""Isolated journal-envelope tests; not database or runtime acceptance."""
from dataclasses import replace
import unittest
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .award_response_contract import (
    Action, Authority, AwardResponseError, AwardScope, DecisionEvidence, Event,
    Offer, ReleaseEvidence, Role, Status,
)
from .award_response_journal import (
    JournalHead, MAX_CIPHERTEXT_BYTES, _aad, _encode, _record_digest,
    append_journal, initial_head, read_journal,
)


def uid(n):
    return UUID(int=n)


class AwardResponseJournalTests(unittest.TestCase):
    def setUp(self):
        self.key = bytes(range(32))
        self.scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        self.decision = DecisionEvidence(self.scope, uid(6), uid(7), uid(8), uid(9), uid(10),
            "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.offer = Offer(uid(13), self.decision, "b" * 64)
        self.director = Authority(self.scope, Role.DIRECTOR, 11, uid(12), "c" * 64)
        self.family = Authority(self.scope, Role.FAMILY, 14, uid(15), "d" * 64)
        self.head = initial_head(self.offer)
        self.publish = self.event(Action.PUBLISH, 1, self.director)
        self.accept = self.event(Action.ACCEPT, 2, self.family)
        self.decline = self.event(Action.DECLINE, 2, self.family)

    def event(self, action, revision, authority):
        return Event(uid(100 + revision), revision, action, authority, self.offer.digest(), True)

    def release(self, action=Action.RELEASE):
        event = self.event(action, 3, self.director)
        row = replace(self.decision, decision_id=uid(90), action_id=event.action_id,
                      revision=2, supersedes_id=self.decision.decision_id,
                      previous_amount_cents=12500, amount_cents=0, audit_sha256="e" * 64)
        return replace(event, release=ReleaseEvidence(row, 50000, 37500))

    def append(self, previous, event, **changes):
        args = dict(offer=self.offer, records=previous.records if previous else (),
                    expected_head=previous.head if previous else self.head,
                    event=event, current_authority=event.authority,
                    current_decision=event.release.decision if event.release else self.decision,
                    key=self.key)
        args.update(changes)
        return append_journal(**args)

    def read(self, journal, **changes):
        args = dict(offer=self.offer, records=journal.records, expected_head=journal.head, key=self.key)
        args.update(changes)
        return read_journal(**args)

    def test_empty_history_bound_to_offer(self):
        result = read_journal(offer=self.offer, records=(), expected_head=self.head, key=self.key)
        self.assertEqual(result.events, ())
        self.assertEqual(result.state.status, Status.UNPUBLISHED)
        with self.assertRaises(AwardResponseError):
            read_journal(offer=replace(self.offer, offer_id=uid(99)), records=(),
                         expected_head=self.head, key=self.key)

    def test_acceptance_roundtrip_and_exact_replay(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.accept)
        read = self.read(second)
        self.assertEqual(read.events, (self.publish, self.accept))
        self.assertEqual(read.state.accepted_cents, 12500)
        self.assertEqual(second.records[:1], first.records)
        self.assertFalse(second.replayed)
        replay = self.append(second, self.accept)
        self.assertTrue(replay.replayed)
        self.assertIs(replay.records, second.records)
        self.assertIs(replay.head, second.head)
        self.assertEqual(self.read(first).state.status, Status.OFFERED)

    def test_decline_release_preserves_historical_economic_readback(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.decline)
        self.assertTrue(second.state.release_required)
        event = self.release()
        third = self.append(second, event)
        self.assertEqual(self.read(third).events, (self.publish, self.decline, event))
        self.assertEqual(third.state.reserved_cents, 0)
        self.assertFalse(third.state.release_required)
        self.assertEqual(third.state.release_decision_id, uid(90))
        self.assertEqual(self.read(second).state.reserved_cents, 12500)
        self.assertTrue(self.append(third, event).replayed)

    def test_reversal_roundtrip(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.accept)
        third = self.append(second, self.release(Action.REVERSE))
        self.assertEqual(self.read(third).state.status, Status.REVERSED)
        self.assertEqual(self.read(third).state.accepted_cents, 0)
        self.assertEqual(self.read(second).state.accepted_cents, 12500)

    def test_wrong_key_and_ciphertext_mutation_rejected(self):
        first = self.append(None, self.publish)
        row = first.records[0]
        altered = row.ciphertext[:-1] + bytes([row.ciphertext[-1] ^ 1])
        with self.assertRaises(AwardResponseError):
            self.read(first, key=b"z" * 32)
        with self.assertRaises(AwardResponseError):
            self.read(first, records=(replace(row, ciphertext=altered),))

    def test_record_metadata_bound(self):
        first = self.append(None, self.publish)
        row = first.records[0]
        for invalid in (replace(row, revision=True), replace(row, revision=2),
                        replace(row, action_id=uid(90)), replace(row, previous_sha256="f" * 64)):
            with self.subTest(invalid=invalid):
                with self.assertRaises(AwardResponseError):
                    self.read(first, records=(invalid,))

    def test_history_truncation_reordering_and_duplication_rejected(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.accept)
        for records in ((), first.records, second.records[::-1], (second.records[0],) * 2):
            with self.assertRaises(AwardResponseError):
                self.read(second, records=records)
        with self.assertRaises(AwardResponseError):
            self.read(second, expected_head=first.head)

    def test_valid_alternative_chain_not_accepted_against_trusted_head(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.accept)
        fork = self.append(first, self.decline)
        with self.assertRaises(AwardResponseError):
            self.read(second, records=fork.records)
        self.assertEqual(self.read(fork).state.status, Status.DECLINED)

    def test_cross_offer_and_scope_rejected(self):
        first = self.append(None, self.publish)
        for offer in (replace(self.offer, offer_id=uid(99)), replace(self.offer, notice_sha256="f" * 64),
                      replace(self.offer, decision=replace(self.decision, scope=replace(self.scope, school_id=uid(99))))):
            with self.assertRaises(AwardResponseError):
                self.read(first, offer=offer)

    def test_revoked_or_changed_authority_cannot_replay(self):
        first = self.append(None, self.publish)
        second = self.append(first, self.accept)
        for authority in (None, replace(self.family, grant_epoch_sha256="f" * 64),
                          replace(self.family, grant_id=uid(99)), self.director):
            with self.assertRaises(AwardResponseError):
                self.append(second, self.accept, current_authority=authority)

    def test_stale_decision_or_conflicting_action_rejected(self):
        first = self.append(None, self.publish)
        with self.assertRaises(AwardResponseError):
            self.append(first, self.accept, current_decision=replace(self.decision, amount_cents=12501))
        second = self.append(first, self.accept)
        with self.assertRaises(AwardResponseError):
            self.append(second, self.decline)
        with self.assertRaises(AwardResponseError):
            self.append(second, self.release(Action.REVERSE), current_decision=self.decision)

    def test_authenticated_noncanonical_payload_rejected(self):
        first = self.append(None, self.publish)
        row = first.records[0]
        canonical = _encode(self.publish)
        duplicate = canonical.replace(b'"confirmed":true', b'"confirmed":false,"confirmed":true')
        wrong_type = canonical.replace(b'"confirmed":true', b'"confirmed":1')
        self.assertNotEqual(duplicate, canonical)
        self.assertNotEqual(wrong_type, canonical)
        for payload in (b' ' + canonical, duplicate, wrong_type,
                        canonical.replace(b'"revision":1', b'"revision":2'),
                        canonical.replace(b'"action":"PUBLISH"', b'"action":"ACCEPT"')):
            with self.subTest(payload_length=len(payload)):
                nonce = bytes(range(12))
                aad = _aad(self.offer.digest(), row.revision, row.action_id, row.previous_sha256)
                sealed = replace(row, ciphertext=nonce + AESGCM(self.key).encrypt(nonce, payload, aad))
                head = JournalHead(1, _record_digest(self.offer.digest(), sealed))
                with self.assertRaises(AwardResponseError):
                    self.read(first, records=(sealed,), expected_head=head)

    def test_strict_bounds_and_types(self):
        first = self.append(None, self.publish)
        for head in (JournalHead(True, first.head.tail_sha256), JournalHead(4, "a" * 64),
                     JournalHead(1, "A" * 64), None):
            with self.assertRaises(AwardResponseError):
                self.read(first, expected_head=head)
        for key in (b"", bytearray(self.key), None):
            with self.assertRaises(AwardResponseError):
                self.read(first, key=key)
        for ciphertext in (b"", bytes(MAX_CIPHERTEXT_BYTES + 1), bytearray(first.records[0].ciphertext)):
            with self.assertRaises(AwardResponseError):
                self.read(first, records=(replace(first.records[0], ciphertext=ciphertext),))
        with self.assertRaises(AwardResponseError):
            self.read(first, records=list(first.records))
