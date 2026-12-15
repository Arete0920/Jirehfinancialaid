"""Synthetic award-response evidence contract; never writes financial records.

The transactional adapter MUST authenticate current school/household grants,
validate the existing decision and its audit, lock the school/year and case,
verify the current slot, enforce one offer lifecycle per decision and serialize
competing offers, then atomically persist the event and any authorized
zero-dollar successor in the existing student/bucket journal. A digest is not
an authorization token. A family response never writes the award journal.
"""
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
import json
from re import fullmatch
from uuid import UUID

from .buckets import AidBucket


_MAX_CENTS = (1 << 63) - 1
_BUCKETS = frozenset(item.value for item in AidBucket)


class AwardResponseError(ValueError):
    """Stable diagnostic codes without financial values or identifiers."""


class Role(StrEnum):
    FAMILY = "FAMILY"
    DIRECTOR = "DIRECTOR"


class Action(StrEnum):
    PUBLISH = "PUBLISH"
    ACCEPT = "ACCEPT"
    DECLINE = "DECLINE"
    RELEASE = "RELEASE"
    REVERSE = "REVERSE"


class Status(StrEnum):
    UNPUBLISHED = "UNPUBLISHED"
    OFFERED = "OFFERED"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    REVERSED = "REVERSED"


def _fail(code):
    raise AwardResponseError("award_response_" + code)


def _uuid(value):
    if type(value) is not UUID or not value.int:
        _fail("identifier_invalid")


def _integer(value, minimum=0):
    if type(value) is not int or not minimum <= value <= _MAX_CENTS:
        _fail("integer_invalid")


def _digest(value):
    if type(value) is not str or fullmatch(r"[0-9a-f]{64}", value) is None:
        _fail("digest_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class AwardScope:
    school_id: UUID
    academic_year_id: UUID
    household_id: UUID
    application_id: UUID
    submission_id: UUID

    def validate(self):
        for value in (self.school_id, self.academic_year_id, self.household_id,
                      self.application_id, self.submission_id):
            _uuid(value)


@dataclass(frozen=True, slots=True, repr=False)
class DecisionEvidence:
    """Trusted projection of an existing authenticated decision and audit.

    The adapter constructs this from the existing journal, never request data.
    The audit digest identifies the exact validated audit, not a new audit.
    """
    scope: AwardScope
    decision_id: UUID
    action_id: UUID
    assessment_id: UUID
    policy_id: UUID
    selection_id: UUID
    bucket: str
    source_version: int
    revision: int
    supersedes_id: UUID | None
    previous_amount_cents: int
    amount_cents: int
    actor_id: int
    actor_grant_id: UUID
    audit_sha256: str

    def validate(self):
        if type(self.scope) is not AwardScope:
            _fail("scope_invalid")
        self.scope.validate()
        for value in (self.decision_id, self.action_id, self.assessment_id,
                      self.policy_id, self.selection_id, self.actor_grant_id):
            _uuid(value)
        for value in (self.source_version, self.revision, self.actor_id):
            _integer(value, 1)
        _integer(self.previous_amount_cents)
        _integer(self.amount_cents)
        if type(self.bucket) is not str or self.bucket not in _BUCKETS:
            _fail("bucket_invalid")
        _digest(self.audit_sha256)
        if self.revision == 1:
            if self.supersedes_id is not None or self.previous_amount_cents:
                _fail("predecessor_invalid")
        else:
            _uuid(self.supersedes_id)
            if self.supersedes_id == self.decision_id:
                _fail("predecessor_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class Offer:
    offer_id: UUID
    decision: DecisionEvidence
    notice_sha256: str

    def digest(self):
        _uuid(self.offer_id)
        if type(self.decision) is not DecisionEvidence:
            _fail("decision_invalid")
        self.decision.validate()
        # An explicit zero allocation remains in the existing award journal;
        # it is not a positive financial offer requiring acceptance/release.
        _integer(self.decision.amount_cents, 1)
        _digest(self.notice_sha256)
        payload = {"schema": "synthetic-award-response-offer-v1", **asdict(self)}
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                             default=str, allow_nan=False).encode("utf-8")
        return sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class Authority:
    scope: AwardScope
    role: Role
    actor_id: int
    grant_id: UUID
    grant_epoch_sha256: str

    def validate(self):
        if type(self.scope) is not AwardScope or type(self.role) is not Role:
            _fail("authority_invalid")
        self.scope.validate()
        _integer(self.actor_id, 1)
        _uuid(self.grant_id)
        _digest(self.grant_epoch_sha256)


@dataclass(frozen=True, slots=True, repr=False)
class ReleaseEvidence:
    """Exact zero successor and before/after totals from the locked transaction.

    The existing decision service owns caps, policy eligibility and audit.
    The adapter verifies the historical audit and complete allocation inventory;
    caller-supplied totals alone are not proof that a budget was reconciled.
    """
    decision: DecisionEvidence
    allocated_before_cents: int
    allocated_after_cents: int


@dataclass(frozen=True, slots=True, repr=False)
class Event:
    action_id: UUID
    revision: int
    action: Action
    authority: Authority
    offer_sha256: str
    confirmed: bool
    release: ReleaseEvidence | None = None


@dataclass(frozen=True, slots=True, repr=False)
class ResponseState:
    status: Status
    reserved_cents: int
    accepted_cents: int
    release_required: bool
    release_decision_id: UUID | None
    revision: int


def _verify_release(offer, event):
    proof = event.release
    if type(proof) is not ReleaseEvidence or type(proof.decision) is not DecisionEvidence:
        _fail("release_evidence_required")
    row, prior = proof.decision, offer.decision
    row.validate()
    if (row.scope != prior.scope or row.selection_id != prior.selection_id
            or row.bucket != prior.bucket or row.assessment_id != prior.assessment_id
            or row.policy_id != prior.policy_id or row.source_version != prior.source_version
            or row.supersedes_id != prior.decision_id or row.revision != prior.revision + 1
            or row.decision_id == prior.decision_id or row.action_id != event.action_id
            or row.action_id == prior.action_id or row.audit_sha256 == prior.audit_sha256
            or row.previous_amount_cents != prior.amount_cents or row.amount_cents != 0
            or row.actor_id != event.authority.actor_id or row.actor_grant_id != event.authority.grant_id):
        _fail("release_decision_mismatch")
    _integer(proof.allocated_before_cents)
    _integer(proof.allocated_after_cents)
    if (proof.allocated_before_cents < prior.amount_cents
            or proof.allocated_after_cents != proof.allocated_before_cents - prior.amount_cents):
        _fail("release_budget_mismatch")
    return row.decision_id


def _validate_event(offer, event, digest):
    if type(event) is not Event or type(event.action) is not Action or type(event.authority) is not Authority:
        _fail("event_invalid")
    _uuid(event.action_id)
    _integer(event.revision, 1)
    _digest(event.offer_sha256)
    event.authority.validate()
    if event.authority.scope != offer.decision.scope or not compare_digest(event.offer_sha256, digest):
        _fail("event_binding_mismatch")
    if event.confirmed is not True:
        _fail("confirmation_required")
    expected = Role.FAMILY if event.action in (Action.ACCEPT, Action.DECLINE) else Role.DIRECTOR
    if event.authority.role is not expected:
        _fail("role_invalid")
    if event.action in (Action.RELEASE, Action.REVERSE):
        return _verify_release(offer, event)
    if event.release is not None:
        _fail("unexpected_release_evidence")
    return None


def read_response_history(*, offer, history):
    """Validate ordered, already authenticated append-only history; no writes."""
    if type(offer) is not Offer or type(history) is not tuple:
        _fail("history_invalid")
    digest = offer.digest()
    status, reserved, accepted = Status.UNPUBLISHED, offer.decision.amount_cents, 0
    release_id, actors, actions = None, {}, set()
    for revision, event in enumerate(history, 1):
        verified_release = _validate_event(offer, event, digest)
        if event.revision != revision or event.action_id in actions:
            _fail("event_binding_mismatch")
        actor, role = event.authority.actor_id, event.authority.role
        if (actor in actors and actors[actor] is not role) or (
                role is Role.FAMILY and actor == offer.decision.actor_id):
            _fail("role_conflict")
        if event.action is Action.PUBLISH and status is Status.UNPUBLISHED:
            status = Status.OFFERED
        elif event.action is Action.ACCEPT and status is Status.OFFERED:
            status, accepted = Status.ACCEPTED, reserved
        elif event.action is Action.DECLINE and status is Status.OFFERED:
            # Record the family's response without releasing the reservation.
            status = Status.DECLINED
        elif (event.action is Action.RELEASE and status is Status.DECLINED and release_id is None
              or event.action is Action.REVERSE and status in (Status.OFFERED, Status.ACCEPTED)):
            release_id = verified_release
            if event.action is Action.REVERSE:
                status = Status.REVERSED
            reserved, accepted = 0, 0
        else:
            _fail("transition_invalid")
        actors[actor] = role
        actions.add(event.action_id)
    return ResponseState(status, reserved, accepted, status is Status.DECLINED and release_id is None,
                         release_id, len(history))


def append_response_event(*, offer, history, event, current_decision):
    """Return the exact proposed history after current-slot/transition checks.

    For RELEASE/REVERSE, current_decision is the authenticated new zero row
    read back inside the same transaction; for other actions it is the current
    approved positive decision. Exact retry returns history, not a new write.
    The caller MUST reauthorize even retries and roll back on any mismatch.
    """
    read_response_history(offer=offer, history=history)
    _validate_event(offer, event, offer.digest())
    for saved in history:
        if saved.action_id == event.action_id:
            if saved != event:
                _fail("action_conflict")
            return history
    candidate = history + (event,)
    read_response_history(offer=offer, history=candidate)
    expected = event.release.decision if event.action in (Action.RELEASE, Action.REVERSE) else offer.decision
    if type(current_decision) is not DecisionEvidence:
        _fail("current_decision_changed")
    current_decision.validate()
    if current_decision != expected:
        _fail("current_decision_changed")
    return candidate
