"""Internal E06 preview/readback contract for the existing award journal.

Inputs MUST be assembled from current, scoped and authorized server-side
records. This module does not grant permission, check assessment eligibility,
enforce policy caps, persist a session, or commit an award. The caller must
rebuild the preview under the existing school/year/authority locks in the same
transaction as the atomic award batch and persist a matching commit receipt.
No family evidence or plaintext rationale is included in the preview digest.
"""
from dataclasses import dataclass, fields
from hashlib import sha256
from hmac import compare_digest
import json
from re import fullmatch
from uuid import UUID

from .buckets import AidBucket


_MAX_CENTS = (1 << 63) - 1  # Existing positive-bigint journal representation.
_BUCKETS = frozenset(bucket.value for bucket in AidBucket)
_SCHEMA = "synthetic-director-award-preview-v1"


class DirectorAwardPreviewError(ValueError):
    """Stable diagnostic codes; never include identifiers or financial values."""


def _fail(code):
    raise DirectorAwardPreviewError("director_award_preview_" + code)


def _uuid(value):
    if type(value) is not UUID or value.int == 0:
        _fail("identifier_invalid")


def _integer(value, *, minimum=0):
    if type(value) is not int or not minimum <= value <= _MAX_CENTS:
        _fail("integer_invalid")


def _digest(value):
    if type(value) is not str or fullmatch(r"[0-9a-f]{64}", value) is None:
        _fail("digest_invalid")


def _wire(record):
    return {field.name: (str(value) if type(value) is UUID else value)
            for field in fields(record) for value in (getattr(record, field.name),)}


@dataclass(frozen=True, slots=True, repr=False)
class DirectorPreviewScope:
    session_id: UUID
    school_id: UUID
    academic_year_id: UUID
    actor_id: int
    actor_grant_id: UUID
    policy_id: UUID
    policy_sha256: str
    plan_id: UUID
    # Digest of the complete authoritative latest decision-slot inventory,
    # not just the selected cases or aggregate totals; same-total changes matter.
    allocation_sha256: str
    budget_cents: int
    allocated_cents: int
    authority_epoch: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class DirectorStagedAward:
    action_id: UUID
    application_id: UUID
    submission_id: UUID
    assessment_id: UUID
    assessment_evidence_sha256: str
    source_version: int
    selection_id: UUID
    bucket: str
    expected_revision: int
    previous_decision_id: UUID | None
    previous_amount_cents: int
    amount_cents: int
    # Hash of the exact stored encrypted staged evidence containing the rationale.
    reason_ciphertext_sha256: str
    historical_policy_id: UUID | None = None


@dataclass(frozen=True, slots=True, repr=False)
class DirectorAwardPreview:
    scope: DirectorPreviewScope
    buckets: tuple[str, ...]
    awards: tuple[DirectorStagedAward, ...]
    projected_allocated_cents: int
    digest: str


@dataclass(frozen=True, slots=True, repr=False)
class DirectorDecisionReadback:
    """Authenticated projection of an existing decision and its required audit."""

    decision_id: UUID
    action_id: UUID
    school_id: UUID
    academic_year_id: UUID
    application_id: UUID
    submission_id: UUID
    assessment_id: UUID
    source_version: int
    selection_id: UUID
    bucket: str
    revision: int
    supersedes_id: UUID | None
    previous_amount_cents: int
    amount_cents: int
    actor_id: int
    actor_grant_id: UUID
    policy_id: UUID


def build_director_award_preview(*, scope, buckets, awards):
    """Bind exact staged order and trusted pre-commit state; never approve it."""
    if type(scope) is not DirectorPreviewScope:
        _fail("scope_invalid")
    for name in ("session_id", "school_id", "academic_year_id",
                 "actor_grant_id", "policy_id", "plan_id"):
        _uuid(getattr(scope, name))
    _integer(scope.actor_id, minimum=1)
    _digest(scope.policy_sha256)
    _digest(scope.allocation_sha256)
    _integer(scope.budget_cents)
    _integer(scope.allocated_cents)
    if scope.authority_epoch is not None and (type(scope.authority_epoch) is not str
            or fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?\+00:00", scope.authority_epoch) is None):
        _fail("authority_epoch_invalid")
    if (type(buckets) is not tuple or not buckets
            or any(type(bucket) is not str or bucket not in _BUCKETS for bucket in buckets)
            or len(set(buckets)) != len(buckets)):
        _fail("buckets_invalid")
    if type(awards) is not tuple:
        _fail("awards_invalid")
    slots, actions, predecessors = set(), set(), set()
    previous_total = 0
    projected = scope.allocated_cents
    for award in awards:
        if type(award) is not DirectorStagedAward:
            _fail("awards_invalid")
        for name in ("action_id", "application_id", "submission_id", "assessment_id", "selection_id"):
            _uuid(getattr(award, name))
        _digest(award.assessment_evidence_sha256)
        _digest(award.reason_ciphertext_sha256)
        if award.historical_policy_id is not None:
            _uuid(award.historical_policy_id)
        _integer(award.source_version, minimum=1)
        _integer(award.expected_revision)
        _integer(award.previous_amount_cents)
        _integer(award.amount_cents)
        if award.expected_revision:
            _uuid(award.previous_decision_id)
            if award.previous_decision_id in predecessors:
                _fail("duplicate_award")
            predecessors.add(award.previous_decision_id)
        elif award.previous_decision_id is not None or award.previous_amount_cents != 0:
            _fail("predecessor_invalid")
        if type(award.bucket) is not str or award.bucket not in buckets:
            _fail("bucket_not_selected")
        slot = (award.submission_id, award.selection_id, award.bucket)
        if slot in slots or award.action_id in actions:
            _fail("duplicate_award")
        slots.add(slot)
        actions.add(award.action_id)
        previous_total += award.previous_amount_cents
        projected += award.amount_cents - award.previous_amount_cents
    if previous_total > scope.allocated_cents:
        _fail("allocation_inconsistent")
    _integer(projected)
    payload = {"schema": _SCHEMA, **director_preview_snapshot(scope, buckets, awards),
               "projected_allocated_cents": projected}
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
    return DirectorAwardPreview(scope, buckets, awards, projected, digest)


def director_preview_snapshot(scope, buckets, awards):
    wire_awards = []
    for award in awards:
        row = _wire(award)
        if row["historical_policy_id"] is None:
            del row["historical_policy_id"]
        wire_awards.append(row)
    wire_scope = _wire(scope)
    if wire_scope["authority_epoch"] is None:
        del wire_scope["authority_epoch"]
    return {"scope": wire_scope, "buckets": buckets, "awards": wire_awards}


def restore_director_award_preview(snapshot):
    def hydrate(model, data, ids):
        return model(**{name: UUID(value) if name in ids and value is not None else value
                        for name, value in data.items()})

    try:
        scope = hydrate(DirectorPreviewScope, snapshot["scope"],
                        {"session_id", "school_id", "academic_year_id", "actor_grant_id", "policy_id", "plan_id"})
        awards = tuple(hydrate(DirectorStagedAward, row,
            {"action_id", "application_id", "submission_id", "assessment_id", "selection_id",
             "previous_decision_id", "historical_policy_id"}) for row in snapshot["awards"])
        return build_director_award_preview(scope=scope, buckets=tuple(snapshot["buckets"]), awards=awards)
    except (AttributeError, KeyError, TypeError, ValueError):
        _fail("preview_invalid")


def require_current_director_preview(*, saved, current, expected_digest, confirm):
    """Compare a persisted preview and freshly rebuilt trusted preview.

    Call only inside the authorized atomic commit boundary. A digest is a
    content identifier, not a signature, authorization token or CSRF defense.
    """
    if confirm is not True:
        _fail("confirmation_required")
    _digest(expected_digest)
    for preview in (saved, current):
        if type(preview) is not DirectorAwardPreview:
            _fail("preview_invalid")
        rebuilt = build_director_award_preview(scope=preview.scope, buckets=preview.buckets,
                                               awards=preview.awards)
        if preview != rebuilt:
            _fail("preview_invalid")
    if not compare_digest(saved.digest, expected_digest) or saved != current:
        _fail("preview_changed")
    return saved


def verify_director_decision_readback(*, preview, decisions):
    """Match canonical audited decision identities to the exact preview.

    Empty batches can be matched, but this cannot certify that a zero-award
    cycle was actually committed: a separate persisted session receipt is
    mandatory. The caller authenticates the rows and audit evidence first,
    including comparing the decrypted journal reason to the exact staged
    encrypted rationale (the journal uses independent encryption).
    Historical rows (rather than current latest decisions) are required.
    """
    preview = require_current_director_preview(saved=preview, current=preview,
                                               expected_digest=getattr(preview, "digest", None), confirm=True)
    if type(decisions) is not tuple or len(decisions) != len(preview.awards):
        _fail("readback_mismatch")
    by_action, seen = {}, set()
    for row in decisions:
        if type(row) is not DirectorDecisionReadback:
            _fail("readback_mismatch")
        _uuid(row.decision_id)
        _uuid(row.action_id)
        _integer(row.actor_id, minimum=1)
        for name in ("revision", "source_version"):
            _integer(getattr(row, name), minimum=1)
        _integer(row.previous_amount_cents)
        _integer(row.amount_cents)
        if row.action_id in by_action or row.decision_id in seen:
            _fail("readback_mismatch")
        by_action[row.action_id] = row
        seen.add(row.decision_id)
    result = []
    scope = preview.scope
    for award in preview.awards:
        row = by_action.get(award.action_id)
        if row is None or row != DirectorDecisionReadback(
                row.decision_id, award.action_id, scope.school_id, scope.academic_year_id,
                award.application_id, award.submission_id, award.assessment_id, award.source_version,
                award.selection_id, award.bucket, award.expected_revision + 1,
                award.previous_decision_id, award.previous_amount_cents, award.amount_cents,
                scope.actor_id, scope.actor_grant_id, award.historical_policy_id or scope.policy_id):
            _fail("readback_mismatch")
        result.append(row.decision_id)
    return tuple(result)
