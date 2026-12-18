"""Authenticated synthetic appeal-intake envelopes; no persistence or permission.

The adapter must authorize and lock the live case before sealing, atomically
persist the envelope with its independent binding, and authorize every read.
Historical readback validates the original evidence, not current permissions,
and neither establishes one active appeal nor permits a financial mutation.
"""
from dataclasses import asdict, dataclass
from hmac import compare_digest, digest as hmac_digest
import json
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .appeal_intake_contract import (
    AdmittedSupplement, AppealIntake, AppealIntakeError, CommunicatedDecision,
    DocumentReference, IntakeBinding, validate_appeal_intake,
)
from .award_response_contract import Authority
from .award_response_journal import (
    _authority, _canonical, _decision, _exact_fields, _parse_uuid, _unique_pairs,
)

_SCHEMA = "jireh:appeal-submission:envelope:v1"
_KEY_DOMAIN = b"jireh:appeal-submission:envelope:v1:aes-256-gcm"


class AppealSubmissionError(ValueError):
    """Nonsensitive failure; no plaintext, key or identifiers in messages."""


def _fail(code):
    raise AppealSubmissionError("appeal_submission_" + code)


def _cipher(key):
    if type(key) is not bytes or len(key) != 32:
        _fail("key_invalid")
    return AESGCM(hmac_digest(key, _KEY_DOMAIN, "sha256"))


def _aad(binding):
    if type(binding) is not IntakeBinding:
        _fail("binding_invalid")
    try:
        if (type(binding.appeal_id) is not UUID or not binding.appeal_id.int
                or type(binding.action_id) is not UUID or not binding.action_id.int):
            _fail("binding_invalid")
        if (type(binding.intake_sha256) is not str or len(binding.intake_sha256) != 64
                or any(c not in "0123456789abcdef" for c in binding.intake_sha256)):
            _fail("binding_invalid")
    except (ValueError, TypeError, AttributeError):
        _fail("binding_invalid")
    return _canonical([_SCHEMA, str(binding.appeal_id), str(binding.action_id), binding.intake_sha256])


@dataclass(frozen=True, slots=True, repr=False)
class SealedAppealSubmission:
    binding: IntakeBinding
    ciphertext: bytes


@dataclass(frozen=True, slots=True, repr=False)
class AppealSubmissionReadback:
    binding: IntakeBinding
    intake: AppealIntake
    admitted: tuple[AdmittedSupplement, ...]
    original_document_digests: frozenset[str]


def _encode(intake, admitted, original_document_digests):
    return _canonical({"schema": _SCHEMA, "intake": asdict(intake),
                       "reviews": [item.review_sha256 for item in admitted],
                       "original_document_digests": sorted(original_document_digests)})


def _target(value):
    row = _exact_fields(value, ("decision", "communication_id", "notice_sha256"))
    result = CommunicatedDecision(_decision(row["decision"]), _parse_uuid(row["communication_id"]),
                                  row["notice_sha256"])
    result.validate()
    return result


def _document(value):
    row = _exact_fields(value, ("document_id", "version", "content_sha256"))
    reference = DocumentReference(_parse_uuid(row["document_id"]), row["version"], row["content_sha256"])
    reference.validate()
    return reference


def _decode(plaintext):
    try:
        payload = _exact_fields(json.loads(plaintext, object_pairs_hook=_unique_pairs),
                                ("schema", "intake", "reviews", "original_document_digests"))
        if payload["schema"] != _SCHEMA:
            _fail("payload_invalid")
        row = _exact_fields(payload["intake"], ("appeal_id", "action_id", "target", "authority",
                                                "rationale", "documents", "confirmed"))
        if any(type(value) is not list for value in
               (row["documents"], payload["reviews"], payload["original_document_digests"])):
            _fail("payload_invalid")
        intake = AppealIntake(_parse_uuid(row["appeal_id"]), _parse_uuid(row["action_id"]),
                              _target(row["target"]), _authority(row["authority"]), row["rationale"],
                              tuple(_document(value) for value in row["documents"]), row["confirmed"])
        admitted = tuple(AdmittedSupplement(intake.appeal_id, intake.target, intake.authority, document, review)
                         for document, review in zip(intake.documents, payload["reviews"], strict=True))
        originals = frozenset(payload["original_document_digests"])
        if _encode(intake, admitted, originals) != plaintext:
            _fail("payload_invalid")
        return intake, admitted, originals
    except (TypeError, ValueError, KeyError, UnicodeError, RecursionError, OverflowError):
        _fail("payload_invalid")


def read_appeal_submission(*, sealed, expected_binding, historical_target, historical_authority, key):
    """Read exact historical evidence against an independently trusted binding.

    The caller supplies the persisted expected binding and historical identities
    independently of the envelope; deriving them from the envelope is unsafe.
    A successful read is not permission to access or modify an appeal.
    """
    cipher = _cipher(key)
    aad = _aad(expected_binding)
    if (type(sealed) is not SealedAppealSubmission or type(sealed.ciphertext) is not bytes
            or len(sealed.ciphertext) <= 28):
        _fail("record_invalid")
    if not compare_digest(_aad(sealed.binding), aad):
        _fail("binding_mismatch")
    if type(historical_target) is not CommunicatedDecision or type(historical_authority) is not Authority:
        _fail("historical_identity_required")
    try:
        plaintext = cipher.decrypt(sealed.ciphertext[:12], sealed.ciphertext[12:], aad)
    except InvalidTag:
        _fail("authentication_failed")
    intake, admitted, originals = _decode(plaintext)
    try:
        binding = validate_appeal_intake(intake=intake, current_target=historical_target,
                                         current_authority=historical_authority, admitted=admitted,
                                         original_document_digests=originals)
    except AppealIntakeError:
        _fail("evidence_invalid")
    if not compare_digest(_aad(binding), aad):
        _fail("binding_mismatch")
    return AppealSubmissionReadback(binding, intake, admitted, originals)


def seal_appeal_submission(*, intake, current_target, current_authority, admitted, original_document_digests, key):
    """Seal a validated candidate, not an accepted/persisted appeal receipt."""
    cipher = _cipher(key)
    binding = validate_appeal_intake(intake=intake, current_target=current_target,
                                     current_authority=current_authority, admitted=admitted,
                                     original_document_digests=original_document_digests)
    nonce = os.urandom(12)
    plaintext = _encode(intake, admitted, original_document_digests)
    sealed = SealedAppealSubmission(binding, nonce + cipher.encrypt(nonce, plaintext, _aad(binding)))
    result = read_appeal_submission(sealed=sealed, expected_binding=binding, historical_target=current_target,
                                    historical_authority=current_authority, key=key)
    if (result.intake != intake or result.admitted != admitted
            or result.original_document_digests != original_document_digests):
        _fail("readback_mismatch")
    return sealed
