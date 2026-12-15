"""Authenticated E08 event envelopes for the future transactional adapter.

No database access, authorization decision, key custody or economic write occurs
here. The adapter MUST lock and authenticate the existing offer, decision/audit,
current authority and independent persisted journal head, then atomically store
both the appended row and replacement head with any authorized award adjustment.
An anchor reconstructed from untrusted rows does not certify completeness.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
from hmac import compare_digest
import json
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .award_response_contract import (
    Action, Authority, AwardResponseError, AwardScope, DecisionEvidence, Event,
    Offer, ReleaseEvidence, Role, ResponseState, append_response_event,
    read_response_history,
)


_SCHEMA = "jireh:award-response:journal:v1"
# Current contract admits publication, one family response and one release or
# reversal; no unbounded histories or invented lifecycle stages are admitted.
MAX_EVENTS = 3
MAX_CIPHERTEXT_BYTES = 16412


def _fail(code):
    raise AwardResponseError("award_response_journal_" + code)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False, default=str).encode("ascii")


def _digest(value):
    if (type(value) is not str or len(value) != 64
            or any(c not in "0123456789abcdef" for c in value)):
        _fail("digest_invalid")
    return value


def _identity(value):
    if type(value) is not UUID or value.int == 0:
        _fail("identity_invalid")
    return str(value)


def _number(value, low=0):
    if type(value) is not int or not low <= value <= MAX_EVENTS:
        _fail("revision_invalid")
    return value


def _key(value):
    if type(value) is not bytes or len(value) != 32:
        _fail("key_invalid")
    return value


def _exact_fields(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        _fail("payload_invalid")
    return value


def _parse_uuid(value):
    if type(value) is not str:
        _fail("identity_invalid")
    result = UUID(value)
    if _identity(result) != value:
        _fail("identity_invalid")
    return result


def _scope(value):
    fields = ("school_id", "academic_year_id", "household_id", "application_id", "submission_id")
    row = _exact_fields(value, fields)
    return AwardScope(**{name: _parse_uuid(row[name]) for name in fields})


def _decision(value):
    fields = ("scope", "decision_id", "action_id", "assessment_id", "policy_id", "selection_id",
              "bucket", "source_version", "revision", "supersedes_id", "previous_amount_cents",
              "amount_cents", "actor_id", "actor_grant_id", "audit_sha256")
    row = dict(_exact_fields(value, fields))
    row["scope"] = _scope(row["scope"])
    for name in ("decision_id", "action_id", "assessment_id", "policy_id", "selection_id", "actor_grant_id"):
        row[name] = _parse_uuid(row[name])
    if row["supersedes_id"] is not None:
        row["supersedes_id"] = _parse_uuid(row["supersedes_id"])
    result = DecisionEvidence(**row)
    result.validate()
    return result


def _authority(value):
    row = dict(_exact_fields(value, ("scope", "role", "actor_id", "grant_id", "grant_epoch_sha256")))
    row.update(scope=_scope(row["scope"]), role=Role(row["role"]), grant_id=_parse_uuid(row["grant_id"]))
    result = Authority(**row)
    result.validate()
    return result


def _event(value):
    row = dict(_exact_fields(value, ("action_id", "revision", "action", "authority", "offer_sha256",
                                    "confirmed", "release")))
    row.update(action_id=_parse_uuid(row["action_id"]), action=Action(row["action"]),
               authority=_authority(row["authority"]))
    if row["release"] is not None:
        release = dict(_exact_fields(row["release"], ("decision", "allocated_before_cents", "allocated_after_cents")))
        release["decision"] = _decision(release["decision"])
        row["release"] = ReleaseEvidence(**release)
    return Event(**row)


def _encode(event):
    return _canonical({"schema": _SCHEMA, "event": asdict(event)})


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail("payload_invalid")
        result[key] = value
    return result


def _decode(plaintext):
    try:
        value = _exact_fields(json.loads(plaintext, object_pairs_hook=_unique_pairs), ("schema", "event"))
        if value["schema"] != _SCHEMA:
            _fail("payload_invalid")
        event = _event(value["event"])
        if _encode(event) != plaintext:
            _fail("payload_invalid")
        return event
    except (TypeError, ValueError, KeyError, UnicodeError, RecursionError, OverflowError):
        _fail("payload_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class JournalHead:
    count: int
    tail_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class JournalRecord:
    revision: int
    action_id: UUID
    previous_sha256: str
    ciphertext: bytes


@dataclass(frozen=True, slots=True, repr=False)
class JournalReadback:
    events: tuple[Event, ...]
    state: ResponseState


@dataclass(frozen=True, slots=True, repr=False)
class JournalAppend:
    records: tuple[JournalRecord, ...]
    head: JournalHead
    state: ResponseState
    replayed: bool


def initial_head(offer):
    if type(offer) is not Offer:
        _fail("offer_invalid")
    return JournalHead(0, sha256(_canonical([_SCHEMA, "genesis", offer.digest()])).hexdigest())


def _aad(offer_digest, revision, action_id, previous_sha256):
    return _canonical([_SCHEMA, _digest(offer_digest), _number(revision, 1),
                       _identity(action_id), _digest(previous_sha256)])


def _record_digest(offer_digest, row):
    if (type(row) is not JournalRecord or type(row.ciphertext) is not bytes
            or not 28 < len(row.ciphertext) <= MAX_CIPHERTEXT_BYTES):
        _fail("record_invalid")
    aad = _aad(offer_digest, row.revision, row.action_id, row.previous_sha256)
    return sha256(_canonical([_SCHEMA, "record", aad.hex(), sha256(row.ciphertext).hexdigest()])).hexdigest()


def read_journal(*, offer, records, expected_head, key):
    """Verify complete history against an independently authenticated anchor.

    This authenticates stored bytes and ordering, not the caller's read rights
    or the actual award journal. The adapter must verify those separately.
    """
    genesis = initial_head(offer)
    _key(key)
    if type(records) is not tuple or type(expected_head) is not JournalHead:
        _fail("history_invalid")
    if len(records) != _number(expected_head.count):
        _fail("head_mismatch")
    _digest(expected_head.tail_sha256)
    digest = offer.digest()
    previous = genesis.tail_sha256
    events = []
    for revision, row in enumerate(records, 1):
        current = _record_digest(digest, row)
        if row.revision != revision or not compare_digest(row.previous_sha256, previous):
            _fail("chain_mismatch")
        try:
            plain = AESGCM(key).decrypt(row.ciphertext[:12], row.ciphertext[12:],
                _aad(digest, row.revision, row.action_id, row.previous_sha256))
        except InvalidTag:
            _fail("record_authentication_failed")
        event = _decode(plain)
        if event.revision != revision or event.action_id != row.action_id:
            _fail("event_binding_mismatch")
        events.append(event)
        previous = current
    if not compare_digest(previous, expected_head.tail_sha256):
        _fail("head_mismatch")
    history = tuple(events)
    return JournalReadback(history, read_response_history(offer=offer, history=history))


def append_journal(*, offer, records, expected_head, event, current_authority, current_decision, key):
    """Build the next authenticated row; the caller commits it under existing locks.

    Exact retries return the saved history and anchor without generating a new
    envelope or repeating any award adjustment. The caller must separately
    authenticate current_authority and any economic readback, including retries.
    """
    prior = read_journal(offer=offer, records=records, expected_head=expected_head, key=key)
    if type(event) is not Event or type(current_authority) is not Authority:
        _fail("authority_invalid")
    current_authority.validate()
    if current_authority != event.authority or current_authority.scope != offer.decision.scope:
        _fail("authority_changed")
    history = append_response_event(offer=offer, history=prior.events, event=event,
                                    current_decision=current_decision)
    if history is prior.events:
        return JournalAppend(records, expected_head, prior.state, True)
    revision = _number(len(history), 1)
    digest = offer.digest()
    previous = expected_head.tail_sha256
    nonce = os.urandom(12)
    ciphertext = nonce + AESGCM(key).encrypt(nonce, _encode(event), _aad(digest, revision, event.action_id, previous))
    row = JournalRecord(revision, event.action_id, previous, ciphertext)
    head = JournalHead(revision, _record_digest(digest, row))
    candidate = records + (row,)
    readback = read_journal(offer=offer, records=candidate, expected_head=head, key=key)
    if readback.events != history:
        _fail("readback_mismatch")
    return JournalAppend(candidate, head, readback.state, False)
