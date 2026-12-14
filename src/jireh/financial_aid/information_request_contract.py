"""E07 scoped information requests: encrypted journal and transition contract.

Internal, synthetic-only domain component. A transactional adapter must verify
live identity, grant epoch, review authority, exact source/response evidence and
recipient admission independently, then lock the case and persist each event.
Nothing here grants access, sends email, updates an application or posts money.
"""
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import json
import os
from re import fullmatch
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class InformationRequestError(ValueError):
    """Stable error codes only; no private message content."""


class Role(StrEnum):
    DIRECTOR = "DIRECTOR"
    FAMILY = "FAMILY"


class Action(StrEnum):
    DRAFT = "DRAFT"
    PUBLISH = "PUBLISH"
    RESPOND = "RESPOND"
    RESUME = "RESUME"
    DELIVERY_ATTEMPT = "DELIVERY_ATTEMPT"
    DELIVERY_OUTCOME = "DELIVERY_OUTCOME"


class Delivery(StrEnum):
    PENDING = "PENDING"
    SMTP_ACCEPTED = "SMTP_ACCEPTED"
    FAILED = "FAILED"
    AMBIGUOUS = "AMBIGUOUS"
    CONFIRMED = "CONFIRMED"
    BOUNCED = "BOUNCED"


_NOTICE = (
    "Jireh Financial Aid",
    "Please sign in to your authorized Jireh family portal to view a new notice. "
    "Do not send financial information or documents by email.",
)


def _fail(code):
    raise InformationRequestError(code)


def _uuid(value):
    if type(value) is not UUID or value.int == 0:
        _fail("invalid_identity")
    return str(value)


def _digest(value):
    if type(value) is not str or not fullmatch(r"[0-9a-f]{64}", value):
        _fail("invalid_evidence_digest")
    return value


def _positive(value):
    if type(value) is not int or value <= 0:
        _fail("invalid_revision_or_actor")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class RequestScope:
    request_id: UUID
    school_id: UUID
    academic_year_id: UUID
    household_id: UUID
    application_id: UUID
    submission_id: UUID
    source_version: int
    source_digest: str

    def binding(self):
        return [*(_uuid(value) for value in (
            self.request_id, self.school_id, self.academic_year_id,
            self.household_id, self.application_id, self.submission_id,
        )), _positive(self.source_version), _digest(self.source_digest)]


@dataclass(frozen=True, slots=True, repr=False)
class Authority:
    """Adapter-supplied binding; NOT proof of an authenticated permission."""
    scope: RequestScope
    role: Role
    actor_id: int
    grant_id: UUID
    grant_epoch_digest: str

    def binding(self):
        if type(self.scope) is not RequestScope or type(self.role) is not Role:
            _fail("invalid_authority_binding")
        return [self.scope.binding(), self.role.value, _positive(self.actor_id),
                _uuid(self.grant_id), _digest(self.grant_epoch_digest)]


@dataclass(frozen=True, slots=True, repr=False)
class Event:
    action_id: UUID
    authority: Authority
    revision: int
    action: Action
    content_digest: str | None = None
    response_manifest_digest: str | None = None
    delivery_attempt_id: UUID | None = None
    recipient_binding_digest: str | None = None
    delivery_outcome: Delivery | None = None
    delivery_evidence_digest: str | None = None

    def binding(self):
        if type(self.authority) is not Authority or type(self.action) is not Action:
            _fail("invalid_event")
        if self.delivery_outcome is not None and type(self.delivery_outcome) is not Delivery:
            _fail("invalid_delivery_outcome")
        return [_uuid(self.action_id), self.authority.binding(), _positive(self.revision),
                self.action.value,
                _digest(self.content_digest) if self.content_digest is not None else None,
                _digest(self.response_manifest_digest) if self.response_manifest_digest is not None else None,
                _uuid(self.delivery_attempt_id) if self.delivery_attempt_id is not None else None,
                _digest(self.recipient_binding_digest) if self.recipient_binding_digest is not None else None,
                self.delivery_outcome.value if self.delivery_outcome is not None else None,
                _digest(self.delivery_evidence_digest) if self.delivery_evidence_digest is not None else None]


@dataclass(frozen=True, slots=True, repr=False)
class RequestState:
    revision: int = 0
    stage: Action | None = None
    request_digest: str | None = None
    response_digest: str | None = None
    response_manifest_digest: str | None = None
    attempt_id: UUID | None = None
    recipient_binding_digest: str | None = None
    delivery: Delivery | None = None

    @property
    def review_resumed(self):
        return self.stage is Action.RESUME


@dataclass(frozen=True, slots=True, repr=False)
class Transition:
    state: RequestState
    event: Event
    is_retry: bool


def _fields(event, required=(), optional=()):
    names = ("content_digest", "response_manifest_digest", "delivery_attempt_id",
             "recipient_binding_digest", "delivery_outcome", "delivery_evidence_digest")
    present = {name for name in names if getattr(event, name) is not None}
    if not set(required) <= present or present - set(required) - set(optional):
        _fail("invalid_event_fields")


def _step(scope, state, event, attempt_ids):
    event.binding()
    if event.authority.scope != scope:
        _fail("scope_or_source_mismatch")
    if event.revision != state.revision + 1:
        _fail("stale_revision")
    role = Role.FAMILY if event.action is Action.RESPOND else Role.DIRECTOR
    if event.authority.role is not role:
        _fail("role_mismatch")
    a = event.action
    if a is Action.DRAFT:
        _fields(event, ("content_digest",))
        if state.stage is not None:
            _fail("invalid_stage")
        result = replace(state, stage=a, request_digest=event.content_digest)
    elif a is Action.PUBLISH:
        _fields(event, ("content_digest",))
        if state.stage is not Action.DRAFT or event.content_digest != state.request_digest:
            _fail("invalid_stage_or_request_digest")
        result = replace(state, stage=a)
    elif a is Action.RESPOND:
        _fields(event, optional=("content_digest", "response_manifest_digest"))
        if state.stage is not Action.PUBLISH or not (event.content_digest or event.response_manifest_digest):
            _fail("response_required")
        result = replace(state, stage=a, response_digest=event.content_digest,
                         response_manifest_digest=event.response_manifest_digest)
    elif a is Action.RESUME:
        _fields(event, optional=("content_digest", "response_manifest_digest"))
        if (state.stage is not Action.RESPOND or event.content_digest != state.response_digest
                or event.response_manifest_digest != state.response_manifest_digest):
            _fail("unreviewed_response")
        result = replace(state, stage=a)
    elif a is Action.DELIVERY_ATTEMPT:
        _fields(event, ("delivery_attempt_id", "recipient_binding_digest"))
        if (state.stage is not Action.PUBLISH or event.delivery_attempt_id in attempt_ids
                or state.delivery not in (None, Delivery.FAILED, Delivery.BOUNCED)):
            _fail("delivery_retry_not_admitted")
        attempt_ids.add(event.delivery_attempt_id)
        result = replace(state, attempt_id=event.delivery_attempt_id,
                         recipient_binding_digest=event.recipient_binding_digest, delivery=Delivery.PENDING)
    elif a is Action.DELIVERY_OUTCOME:
        _fields(event, ("delivery_attempt_id", "recipient_binding_digest", "delivery_outcome",
                        "delivery_evidence_digest"))
        if (event.delivery_attempt_id != state.attempt_id
                or event.recipient_binding_digest != state.recipient_binding_digest):
            _fail("delivery_binding_mismatch")
        transitions = {
            Delivery.PENDING: {Delivery.SMTP_ACCEPTED, Delivery.FAILED, Delivery.AMBIGUOUS},
            Delivery.SMTP_ACCEPTED: {Delivery.CONFIRMED, Delivery.BOUNCED},
            Delivery.AMBIGUOUS: {Delivery.CONFIRMED, Delivery.BOUNCED, Delivery.FAILED},
        }
        if event.delivery_outcome not in transitions.get(state.delivery, set()):
            _fail("invalid_delivery_outcome")
        result = replace(state, delivery=event.delivery_outcome)
    else:
        _fail("invalid_event")
    return replace(result, revision=event.revision)


def transition(*, scope, history, event, current_scope, current_authority):
    """Validate a proposed immutable event against complete locked journal history.

    The adapter must independently derive current_scope/current_authority from
    live authenticated records. An identical action replay is read-only and
    requires fresh authority; never replay an external send as a side effect.
    """
    if type(scope) is not RequestScope or type(current_scope) is not RequestScope:
        _fail("invalid_scope")
    scope.binding()
    if current_scope != scope or type(event) is not Event or type(current_authority) is not Authority:
        _fail("scope_or_source_mismatch")
    current_authority.binding()
    event.binding()
    if event.authority != current_authority or event.authority.scope != scope:
        _fail("authority_changed")
    if type(history) not in (tuple, list):
        _fail("invalid_history")
    state = RequestState()
    seen = {}
    attempts = set()
    for prior in history:
        if type(prior) is not Event:
            _fail("invalid_history")
        prior.binding()
        if prior.action_id in seen:
            _fail("invalid_history")
        state = _step(scope, state, prior, attempts)
        seen[prior.action_id] = prior
    if event.action_id in seen:
        if event != seen[event.action_id]:
            _fail("action_conflict")
        return Transition(state, seen[event.action_id], True)
    return Transition(_step(scope, state, event, attempts), event, False)


def generic_notice():
    """A nonpersonalized notice: no names, records, document labels or links."""
    return _NOTICE


def _aad(scope, authority, action_id, purpose):
    if (type(scope) is not RequestScope or type(authority) is not Authority
            or authority.scope != scope or type(purpose) is not Action
            or purpose not in (Action.DRAFT, Action.RESPOND)):
        _fail("invalid_content_binding")
    expected = Role.DIRECTOR if purpose is Action.DRAFT else Role.FAMILY
    if authority.role is not expected:
        _fail("role_mismatch")
    return json.dumps(["jireh:information-request:v1", authority.binding(),
                       _uuid(action_id), purpose.value], separators=(",", ":")).encode("ascii")


def seal_content(*, scope, authority, action_id, purpose, text, key):
    """Encrypt portal-only request/response text; key custody stays with caller."""
    aad = _aad(scope, authority, action_id, purpose)
    if type(text) is not str or not text.strip() or type(key) is not bytes or len(key) != 32:
        _fail("invalid_content_or_key")
    try:
        plain = text.encode("utf-8")
    except UnicodeError:
        _fail("invalid_content_or_key")
    # Match the existing correction-reason envelope's byte bound.
    if len(plain) > 16384 or len(text) > 4096:
        _fail("invalid_content_or_key")
    nonce = os.urandom(12)
    encrypted = nonce + AESGCM(key).encrypt(nonce, plain, aad)
    return encrypted, sha256(encrypted).hexdigest()


def open_content(*, scope, authority, action_id, purpose, ciphertext, digest, key):
    """Authenticate historical bytes. Caller must separately authorize reading."""
    aad = _aad(scope, authority, action_id, purpose)
    if (type(ciphertext) is not bytes or not 28 < len(ciphertext) <= 16412
            or type(key) is not bytes or len(key) != 32
            or not compare_digest(sha256(ciphertext).hexdigest(), _digest(digest))):
        _fail("content_integrity_failed")
    try:
        plain = AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], aad).decode("utf-8")
    except (InvalidTag, UnicodeError):
        _fail("content_integrity_failed")
    if not plain.strip() or len(plain) > 4096:
        _fail("content_integrity_failed")
    return plain
