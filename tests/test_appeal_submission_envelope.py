"""Synthetic encryption/readback tests; no database or authorization claims."""
from dataclasses import replace
import json
import unittest
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from jireh.financial_aid import appeal_submission_envelope as envelope
from jireh.financial_aid.appeal_intake_contract import (
    AdmittedSupplement, AppealIntake, AppealIntakeError, CommunicatedDecision, DocumentReference,
)
from jireh.financial_aid.appeal_submission_envelope import (
    AppealSubmissionError, SealedAppealSubmission, read_appeal_submission, seal_appeal_submission,
)
from jireh.financial_aid.award_response_contract import Authority, AwardScope, DecisionEvidence, Role


def uid(value):
    return UUID(int=value)


class AppealSubmissionEnvelopeTests(unittest.TestCase):
    def setUp(self):
        scope = AwardScope(uid(1), uid(2), uid(3), uid(4), uid(5))
        decision = DecisionEvidence(scope, uid(6), uid(7), uid(8), uid(9), uid(10),
                                    "need", 1, 1, None, 0, 12500, 11, uid(12), "a" * 64)
        self.target = CommunicatedDecision(decision, uid(13), "b" * 64)
        self.family = Authority(scope, Role.FAMILY, 14, uid(15), "c" * 64)
        self.document = DocumentReference(uid(16), 1, "d" * 64)
        self.intake = AppealIntake(uid(17), uid(18), self.target, self.family,
                                   "Fictional new evidence: changed income.", (self.document,), True)
        self.admitted = (AdmittedSupplement(uid(17), self.target, self.family, self.document, "e" * 64),)
        self.originals = frozenset(("f" * 64,))
        self.key = bytes(range(32))
        self.inputs = dict(intake=self.intake, current_target=self.target, current_authority=self.family,
                           admitted=self.admitted, original_document_digests=self.originals, key=self.key)
        self.sealed = self.seal()

    def seal(self, **changes):
        return seal_appeal_submission(**(self.inputs | changes))

    def read(self, **changes):
        return read_appeal_submission(**(dict(sealed=self.sealed, expected_binding=self.sealed.binding,
                                              historical_target=self.target, historical_authority=self.family,
                                              key=self.key) | changes))

    def deny(self, **changes):
        with self.assertRaises(AppealSubmissionError) as caught:
            self.read(**changes)
        self.assertNotIn(self.intake.rationale, str(caught.exception))
        self.assertNotIn(str(self.intake.appeal_id), str(caught.exception))

    def reseal_raw(self, plaintext):
        nonce = b"x" * 12  # One isolated synthetic forgery per test; never used for actual sealing.
        return replace(self.sealed, ciphertext=nonce + envelope._cipher(self.key).encrypt(
            nonce, plaintext, envelope._aad(self.sealed.binding)))

    def test_exact_round_trip_and_private_repr(self):
        readback = self.read()
        self.assertEqual(readback.intake, self.intake)
        self.assertEqual(readback.admitted, self.admitted)
        self.assertEqual(readback.original_document_digests, self.originals)
        self.assertEqual(readback.binding, self.sealed.binding)
        self.assertNotIn(self.intake.rationale.encode(), self.sealed.ciphertext)
        self.assertNotIn(self.intake.rationale, repr(readback))
        self.assertNotIn(self.intake.rationale, repr(self.sealed))

    def test_fresh_seals_share_binding_but_not_ciphertext(self):
        second = self.seal()
        self.assertEqual(second.binding, self.sealed.binding)
        self.assertNotEqual(second.ciphertext[:12], self.sealed.ciphertext[:12])
        self.assertEqual(self.read(sealed=second), self.read())

    def test_seal_requires_current_decision_authority_and_evidence(self):
        for changes in (dict(current_target=None), dict(current_authority=None), dict(admitted=()),
                        dict(intake=replace(self.intake, confirmed=False)),
                        dict(original_document_digests=frozenset((self.document.content_sha256,)))):
            with self.subTest(changes=tuple(changes)), self.assertRaises(AppealIntakeError):
                self.seal(**changes)

    def test_independent_historical_identity_required(self):
        self.deny(historical_target=None)
        self.deny(historical_authority=None)
        self.deny(historical_target=replace(self.target, communication_id=uid(99)))
        self.deny(historical_authority=replace(self.family, grant_epoch_sha256="0" * 64))
        for field in ("school_id", "academic_year_id", "household_id", "application_id", "submission_id"):
            self.deny(historical_authority=replace(self.family, scope=replace(self.family.scope, **{field: uid(99)})))

    def test_independent_binding_required_and_must_match(self):
        self.deny(expected_binding=None)
        for binding in (replace(self.sealed.binding, appeal_id=uid(99)),
                        replace(self.sealed.binding, action_id=uid(99)),
                        replace(self.sealed.binding, intake_sha256="0" * 64)):
            self.deny(expected_binding=binding)
            self.deny(sealed=replace(self.sealed, binding=binding))
            self.deny(expected_binding=binding, sealed=replace(self.sealed, binding=binding))

    def test_invalid_binding_and_envelope_rejected(self):
        for binding in (replace(self.sealed.binding, appeal_id=str(uid(17))),
                        replace(self.sealed.binding, action_id=uid(0)),
                        replace(self.sealed.binding, intake_sha256="X" * 64)):
            self.deny(expected_binding=binding)
        for value in (None, b"", b"a" * 28, bytearray(self.sealed.ciphertext)):
            self.deny(sealed=SealedAppealSubmission(self.sealed.binding, value))
        self.deny(sealed=None)

    def test_ciphertext_nonce_tag_and_truncation_rejected(self):
        data = self.sealed.ciphertext
        for index in (0, 12, len(data) - 1):
            altered = data[:index] + bytes((data[index] ^ 1,)) + data[index + 1:]
            self.deny(sealed=replace(self.sealed, ciphertext=altered))
        self.deny(sealed=replace(self.sealed, ciphertext=data[:-1]))
        self.deny(sealed=replace(self.sealed, ciphertext=data + b"x"))

    def test_wrong_key_and_invalid_keys_rejected(self):
        for key in (b"z" * 32, b"", b"x" * 31, bytearray(self.key), None):
            self.deny(key=key)
        for key in (b"", bytearray(self.key), None):
            with self.assertRaises(AppealSubmissionError):
                self.seal(key=key)

    def test_master_key_not_used_directly_for_encryption(self):
        with self.assertRaises(InvalidTag):
            AESGCM(self.key).decrypt(self.sealed.ciphertext[:12], self.sealed.ciphertext[12:],
                                     envelope._aad(self.sealed.binding))

    def test_validly_encrypted_changed_rationale_fails_independent_binding(self):
        forged = envelope._encode(replace(self.intake, rationale="Different fictional facts."),
                                  self.admitted, self.originals)
        self.deny(sealed=self.reseal_raw(forged))

    def test_validly_encrypted_changed_review_fails_independent_binding(self):
        forged = envelope._encode(self.intake, (replace(self.admitted[0], review_sha256="0" * 64),), self.originals)
        self.deny(sealed=self.reseal_raw(forged))

    def test_validly_encrypted_missing_evidence_rejected(self):
        forged = envelope._encode(replace(self.intake, documents=()), (), self.originals)
        self.deny(sealed=self.reseal_raw(forged))

    def test_validly_encrypted_noncanonical_duplicate_field_rejected(self):
        plaintext = envelope._encode(self.intake, self.admitted, self.originals)
        self.deny(sealed=self.reseal_raw(b'{"schema":"' + envelope._SCHEMA.encode() + b'",' + plaintext[1:]))

    def test_validly_encrypted_unknown_field_rejected(self):
        payload = json.loads(envelope._encode(self.intake, self.admitted, self.originals))
        payload["extra"] = True
        self.deny(sealed=self.reseal_raw(envelope._canonical(payload)))

    def test_validly_encrypted_duplicate_original_digest_rejected(self):
        payload = json.loads(envelope._encode(self.intake, self.admitted, self.originals))
        payload["original_document_digests"] *= 2
        self.deny(sealed=self.reseal_raw(envelope._canonical(payload)))

    def test_validly_encrypted_noncanonical_bytes_rejected(self):
        self.deny(sealed=self.reseal_raw(envelope._encode(self.intake, self.admitted, self.originals) + b"\n"))

    def test_envelope_from_different_action_cannot_be_substituted(self):
        second = self.seal(intake=replace(self.intake, action_id=uid(99)))
        self.deny(sealed=second)
        self.deny(sealed=replace(second, binding=self.sealed.binding))


if __name__ == "__main__":
    unittest.main()
