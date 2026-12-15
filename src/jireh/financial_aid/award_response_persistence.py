"""Storage mapping for the existing synthetic award-response journal.

The transactional caller authenticates the award decision/audit and current
actor, locks the school/year, case and offer, and loads the independently
protected head. Persist a new offer, appended event and head atomically (with
any authorized zero-dollar successor). Enforce unique decision/offer/action
identities and compare the full previous head before replacement. Never derive
the head from event rows. A valid old head plus old rows is not evidence of the
current head; the database must prevent rollback/replacement of trusted heads.
This module neither grants access nor writes the financial ledger.
"""
from dataclasses import asdict, dataclass
from hmac import compare_digest, digest as hmac_digest
import json
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .award_response_contract import Action, AwardResponseError, AwardScope, Event, Offer, ResponseState
from .award_response_journal import (
    JournalHead, JournalRecord, JournalReadback, MAX_EVENTS, _canonical, _decision,
    _exact_fields, _parse_uuid, _unique_pairs, append_journal, initial_head, read_journal,
)

_SCHEMA = "jireh:award-response:persistence:v1"
MAX_OFFER_CIPHERTEXT_BYTES = 16412


def _fail(code):
    raise AwardResponseError("award_response_persistence_" + code)


def _digest(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        _fail("digest_invalid")
    return value


def _subkey(key, purpose):
    if type(key) is not bytes or len(key) != 32:
        _fail("key_invalid")
    return hmac_digest(key, (_SCHEMA + ":" + purpose).encode("ascii"), "sha256")


@dataclass(frozen=True, slots=True, repr=False)
class OfferIdentity:
    scope: AwardScope
    offer_id: UUID
    decision_id: UUID

    def validate(self):
        if type(self.scope) is not AwardScope:
            _fail("identity_invalid")
        self.scope.validate()
        for value in (self.offer_id, self.decision_id):
            if type(value) is not UUID or not value.int:
                _fail("identity_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class StoredOffer:
    identity: OfferIdentity
    offer_sha256: str
    ciphertext: bytes


@dataclass(frozen=True, slots=True, repr=False)
class StoredHead:
    count: int
    tail_sha256: str
    authenticator: str


@dataclass(frozen=True, slots=True, repr=False)
class PersistedResponse:
    offer: Offer
    readback: JournalReadback


@dataclass(frozen=True, slots=True, repr=False)
class WritePlan:
    """One atomic write or a no-write exact retry; never a history rewrite."""
    offer_to_insert: StoredOffer | None
    previous_head: StoredHead | None
    event_to_insert: JournalRecord | None
    replacement_head: StoredHead | None
    state: ResponseState
    replayed: bool


def _identity(offer):
    return OfferIdentity(offer.decision.scope, offer.offer_id, offer.decision.decision_id)


def _offer_aad(identity, offer_sha256):
    if type(identity) is not OfferIdentity:
        _fail("identity_invalid")
    identity.validate()
    return _canonical([_SCHEMA, "offer", asdict(identity), _digest(offer_sha256)])


def _seal_offer(offer, key):
    if type(offer) is not Offer:
        _fail("offer_invalid")
    digest = offer.digest()
    identity = _identity(offer)
    nonce = os.urandom(12)
    plaintext = _canonical(asdict(offer))
    ciphertext = nonce + AESGCM(_subkey(key, "offer")).encrypt(nonce, plaintext, _offer_aad(identity, digest))
    if not 28 < len(ciphertext) <= MAX_OFFER_CIPHERTEXT_BYTES:
        _fail("offer_invalid")
    return StoredOffer(identity, digest, ciphertext)


def _open_offer(stored, expected_identity, key):
    if type(expected_identity) is not OfferIdentity or type(stored) is not StoredOffer:
        _fail("identity_invalid")
    expected_identity.validate()
    if type(stored.identity) is not OfferIdentity or stored.identity != expected_identity:
        _fail("identity_mismatch")
    if type(stored.ciphertext) is not bytes or not 28 < len(stored.ciphertext) <= MAX_OFFER_CIPHERTEXT_BYTES:
        _fail("offer_invalid")
    try:
        plaintext = AESGCM(_subkey(key, "offer")).decrypt(stored.ciphertext[:12], stored.ciphertext[12:],
            _offer_aad(stored.identity, stored.offer_sha256))
        data = _exact_fields(json.loads(plaintext, object_pairs_hook=_unique_pairs),
                             ("offer_id", "decision", "notice_sha256"))
        offer = Offer(_parse_uuid(data["offer_id"]), _decision(data["decision"]), data["notice_sha256"])
        if (_canonical(asdict(offer)) != plaintext or _identity(offer) != expected_identity
                or not compare_digest(offer.digest(), stored.offer_sha256)):
            _fail("offer_mismatch")
    except (InvalidTag, ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        _fail("offer_integrity")
    return offer


def _head_mac(offer, count, tail_sha256, key):
    if type(count) is not int or not 1 <= count <= MAX_EVENTS:
        _fail("head_invalid")
    message = _canonical([_SCHEMA, "head", asdict(_identity(offer)), offer.digest(), count, _digest(tail_sha256)])
    return hmac_digest(_subkey(key, "head"), message, "sha256").hex()


def _seal_head(offer, head, key):
    if type(head) is not JournalHead:
        _fail("head_invalid")
    return StoredHead(head.count, head.tail_sha256, _head_mac(offer, head.count, head.tail_sha256, key))


def _open_head(offer, stored, key):
    if type(stored) is not StoredHead or not compare_digest(_digest(stored.authenticator),
            _head_mac(offer, stored.count, stored.tail_sha256, key)):
        _fail("head_integrity")
    return JournalHead(stored.count, stored.tail_sha256)


def read_persisted_response(*, stored_offer, trusted_head, records, expected_identity, key):
    """Authenticate the separately loaded head and complete immutable history.

    expected_identity must come from a currently authorized database scope.
    trusted_head must be the actual current protected head, never reconstructed
    from rows or accepted from the requesting browser.
    """
    offer = _open_offer(stored_offer, expected_identity, key)
    head = _open_head(offer, trusted_head, key)
    return PersistedResponse(offer, read_journal(offer=offer, records=records, expected_head=head, key=key))


def prepare_publication(*, offer, event, current_authority, current_decision, key):
    """Prepare a first publication; caller must establish absence under locks.

    For a retry on an existing offer, use prepare_append instead. A uniqueness
    conflict must roll back and reload the actual existing offer, not replace it.
    """
    if type(event) is not Event or event.action is not Action.PUBLISH:
        _fail("publication_required")
    result = append_journal(offer=offer, records=(), expected_head=initial_head(offer), event=event,
                            current_authority=current_authority, current_decision=current_decision, key=key)
    stored = _seal_offer(offer, key)
    head = _seal_head(offer, result.head, key)
    read_persisted_response(stored_offer=stored, trusted_head=head, records=result.records,
                            expected_identity=stored.identity, key=key)
    return WritePlan(stored, None, result.records[-1], head, result.state, False)


def prepare_append(*, stored_offer, trusted_head, records, expected_identity, event,
                   current_authority, current_decision, key):
    """Prepare a single append plus compare-and-swap head replacement.

    Current authority must be authenticated even on retries. For a new release
    or reversal the caller supplies the exact authenticated zero successor,
    recorded inside the same transaction. The caller must detect historical
    retries before making any economic write and validate their economic proof.
    """
    offer = _open_offer(stored_offer, expected_identity, key)
    head = _open_head(offer, trusted_head, key)
    result = append_journal(offer=offer, records=records, expected_head=head, event=event,
                            current_authority=current_authority, current_decision=current_decision, key=key)
    if result.replayed:
        return WritePlan(None, trusted_head, None, None, result.state, True)
    replacement = _seal_head(offer, result.head, key)
    return WritePlan(None, trusted_head, result.records[-1], replacement, result.state, False)
