"""Persist the first four E06 stages in the existing synthetic award context.

No route, restricted SQL grant, award write, commit receipt or verification
transition is provided here. A persisted preview is NOT authorization to post.
The future commit must rebuild this preview under the same locks and invoke
existing atomic award services, retaining an independently verified receipt.
"""
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import json
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from jireh.runtime.restricted_admission import restricted_profile_requested
from .director_award_preview import (
    DirectorPreviewScope, DirectorStagedAward, build_director_award_preview,
)
from .models import (
    SyntheticDirectorAwardSessionEvent as Event, SyntheticStudentAidDecision,
)
from .submitted_aid import (
    _actor, _assessment, _assessment_evidence, _case, _decrypt, _effective,
    _enabled, _encrypt, _is_current, _key, _latest, _not_family, _policy,
    _policy_head, _reason, _require_audits, _year,
)
from .submitted_aid_policy import BUCKETS, PERMISSIONS, canonical, fail, integer, uuid_string, uuid_value


_SCHEMA = "synthetic-director-award-session-v1"
_TRANSITIONS = {
    None: (Event.CONFIGURED,),
    Event.CONFIGURED: (Event.BUCKETS_SAVED,),
    Event.BUCKETS_SAVED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED),
    Event.AWARDS_STAGED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED, Event.PREVIEWED),
    Event.PREVIEWED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED, Event.PREVIEWED),
}


@dataclass(frozen=True, slots=True, repr=False)
class DirectorAwardInput:
    action_id: UUID
    application_id: UUID
    assessment_id: UUID
    selection_id: UUID
    bucket: str
    expected_revision: int
    amount_cents: int
    reason: str


@dataclass(frozen=True, slots=True, repr=False)
class DirectorSessionReceipt:
    event_id: UUID
    session_id: UUID
    revision: int
    stage: str
    preview_digest: str | None
    projected_allocated_cents: int | None


def _admit(user, school_id, academic_year_id, session_id, key):
    # No ordinary/live or restricted database writes until separately reviewed
    # restricted session transitions exist. Reuse the existing synthetic gate.
    if restricted_profile_requested():
        raise Http404()
    _enabled()
    configured_key = _key(None)
    if key is not None and not compare_digest(_key(key), configured_key):
        fail("director_session_key_invalid")
    key = configured_key
    for value in (school_id, academic_year_id, session_id):
        uuid_value(value)
    _, actor, grant = _actor(user, school_id, PERMISSIONS["decide"])
    _year(school_id, academic_year_id)
    return actor, grant, key


def _aad(row):
    return (f"jireh:director-session:v1:{row.pk}:{row.session_id}:{row.school_id}:"
            f"{row.academic_year_id}:{row.actor_user_id}:{row.actor_grant_id}:"
            f"{row.action_id}:{row.revision}:{row.stage}").encode("ascii")


def _decode(row, key):
    try:
        payload = json.loads(_decrypt(row.payload_ciphertext, key, _aad(row), Event.MAX_CIPHERTEXT_BYTES))
    except (ValueError, UnicodeError):
        fail("director_session_integrity")
    if (type(payload) is not dict or set(payload) != {"schema", "request", "state"}
            or payload["schema"] != _SCHEMA or type(payload["state"]) is not dict
            or set(payload["state"]) != {"policy_id", "policy_sha256", "plan_id", "buckets", "awards",
                                          "staged_ciphertext_sha256", "preview_digest", "projected_allocated_cents"}):
        fail("director_session_integrity")
    return payload


def _same_scope(row, school_id, year_id, actor, grant, session_id):
    return (row.school_id, row.academic_year_id, row.actor_user_id, row.actor_grant_id, row.session_id) == (
        school_id, year_id, actor.pk, grant.pk, session_id)


def _head(session_id):
    return Event.objects.filter(session_id=session_id).order_by("-revision").first()


def _receipt(row, payload):
    state = payload["state"]
    return DirectorSessionReceipt(row.pk, row.session_id, row.revision, row.stage,
                                  state["preview_digest"], state["projected_allocated_cents"])


def _request(stage, expected_revision, data):
    return sha256(canonical([stage, expected_revision, data])).hexdigest()


def _active_policy(school_id, year_id, state=None):
    policy = _policy_head(school_id, year_id)
    if policy is None:
        fail("director_session_policy_required")
    policy = _policy(policy.pk, school_id, year_id)
    if state is not None and (str(policy.pk), policy.policy_sha256, str(policy.plan_id)) != (
            state["policy_id"], state["policy_sha256"], state["plan_id"]):
        fail("director_session_policy_changed")
    return policy


def _wire_awards(awards):
    if type(awards) is not tuple:
        fail("director_session_awards_invalid")
    result, actions, slots = [], set(), set()
    for award in awards:
        if type(award) is not DirectorAwardInput:
            fail("director_session_awards_invalid")
        for value in (award.action_id, award.application_id, award.assessment_id, award.selection_id):
            uuid_value(value)
        if type(award.bucket) is not str or award.bucket not in BUCKETS:
            fail("bucket_invalid")
        integer(award.expected_revision, maximum=2147483646)
        integer(award.amount_cents)
        _reason(award.reason)
        slot = (award.application_id, award.selection_id, award.bucket)
        if award.action_id in actions or slot in slots:
            fail("director_session_duplicate_award")
        actions.add(award.action_id)
        slots.add(slot)
        result.append(dict(action_id=str(award.action_id), application_id=str(award.application_id),
            assessment_id=str(award.assessment_id), selection_id=str(award.selection_id), bucket=award.bucket,
            expected_revision=award.expected_revision, amount_cents=award.amount_cents, reason=award.reason))
    return result


def _build_preview(*, school_id, academic_year_id, session_id, actor, grant, key, policy, state):
    _require_audits(school_id, academic_year_id)
    latest = list(_latest(school_id, academic_year_id))
    inventory = sorted((str(row.submission_id), str(row.selection_id), row.bucket, str(row.pk),
                        row.revision, row.amount_cents) for row in latest)
    by_slot = {(row.submission_id, row.selection_id, row.bucket): row for row in latest}
    scope = DirectorPreviewScope(session_id, school_id, academic_year_id, actor.pk, grant.pk,
        policy.pk, policy.policy_sha256, policy.plan_id, sha256(canonical(inventory)).hexdigest(),
        policy.plan.as_plan().annual_aid_budget_cents, sum(row.amount_cents for row in latest))
    staged = []
    for data in state["awards"]:
        action = uuid_string(data["action_id"])
        selection = uuid_string(data["selection_id"])
        app, original = _case(school_id, academic_year_id, uuid_string(data["application_id"]))
        _not_family(actor, original)
        assessment = _assessment(uuid_string(data["assessment_id"]), original)
        evidence = _assessment_evidence(assessment, key)
        source = _effective(original, key)
        prior = by_slot.get((original.pk, selection, data["bucket"]))
        if (prior.revision if prior else 0) != data["expected_revision"]:
            fail("revision_changed")
        if SyntheticStudentAidDecision.objects.filter(action_id=action).exists():
            fail("action_conflict")
        if (data["bucket"] not in state["buckets"] or str(selection) not in original.selection_ids
                or not any(item["selection_id"] == str(selection) for item in evidence["students"])):
            fail("selection_mismatch")
        # Preserve the existing historical zero-release exception in the
        # preview, but leave its definitive financial checks to the journal.
        release = (data["amount_cents"] == 0 and prior is not None and prior.amount_cents > 0
            and prior.assessment_id == assessment.pk
            and assessment.policy.policy_payload["adjustments"]["allow_zero_release_from_historical_assessment"] is True)
        if not (_is_current(assessment, source, policy, timezone.now()) and evidence["ready"]) and not release:
            fail("assessment_not_current")
        staged.append(DirectorStagedAward(action, app.pk, original.pk, assessment.pk,
            assessment.evidence_sha256, assessment.source_version, selection, data["bucket"],
            data["expected_revision"], prior.pk if prior else None, prior.amount_cents if prior else 0,
            data["amount_cents"], state["staged_ciphertext_sha256"]))
    return build_director_award_preview(scope=scope, buckets=tuple(state["buckets"]), awards=tuple(staged))


@transaction.atomic
def _transition(*, user, school_id, academic_year_id, session_id, action_id, expected_revision,
                stage, data, key=None):
    actor, grant, key = _admit(user, school_id, academic_year_id, session_id, key)
    uuid_value(action_id)
    integer(expected_revision, maximum=2147483646)
    request = _request(stage, expected_revision, data)
    prior_action = Event.objects.filter(action_id=action_id).first()
    if prior_action is not None:
        if not _same_scope(prior_action, school_id, academic_year_id, actor, grant, session_id):
            fail("action_conflict")
        payload = _decode(prior_action, key)
        if (prior_action.stage != stage or prior_action.revision != expected_revision + 1
                or not compare_digest(payload["request"], request)):
            fail("action_conflict")
        return _receipt(prior_action, payload)
    head = _head(session_id)
    if head is not None and not _same_scope(head, school_id, academic_year_id, actor, grant, session_id):
        raise Http404()
    if expected_revision != (head.revision if head else 0):
        fail("revision_changed")
    if stage not in _TRANSITIONS[head.stage if head else None]:
        fail("director_session_stage_invalid")
    if stage == Event.CONFIGURED:
        policy = _active_policy(school_id, academic_year_id)
        state = dict(policy_id=str(policy.pk), policy_sha256=policy.policy_sha256, plan_id=str(policy.plan_id),
                     buckets=[], awards=[], staged_ciphertext_sha256=None, preview_digest=None,
                     projected_allocated_cents=None)
    else:
        state = _decode(head, key)["state"]
        policy = _active_policy(school_id, academic_year_id, state)
        if stage == Event.BUCKETS_SAVED:
            state.update(buckets=data, awards=[], staged_ciphertext_sha256=None,
                         preview_digest=None, projected_allocated_cents=None)
        elif stage == Event.AWARDS_STAGED:
            if any(award["bucket"] not in state["buckets"] for award in data):
                fail("bucket_invalid")
            state.update(awards=data, staged_ciphertext_sha256=None, preview_digest=None,
                         projected_allocated_cents=None)
            # Validate scoped source and staged predecessor identities before
            # storing any new encrypted financial data. The final preview
            # binds the actual saved ciphertext, not this transient digest.
            _build_preview(school_id=school_id, academic_year_id=academic_year_id, session_id=session_id,
                actor=actor, grant=grant, key=key, policy=policy,
                state=state | {"staged_ciphertext_sha256": "0" * 64})
        else:
            if head.stage == Event.AWARDS_STAGED:
                state["staged_ciphertext_sha256"] = sha256(bytes(head.payload_ciphertext)).hexdigest()
            preview = _build_preview(school_id=school_id, academic_year_id=academic_year_id, session_id=session_id,
                actor=actor, grant=grant, key=key, policy=policy, state=state)
            state.update(preview_digest=preview.digest, projected_allocated_cents=preview.projected_allocated_cents)
    row = Event(session_id=session_id, school_id=school_id, academic_year_id=academic_year_id,
        actor_user=actor, actor_grant=grant, action_id=action_id, revision=expected_revision + 1, stage=stage)
    payload = {"schema": _SCHEMA, "request": request, "state": state}
    row.payload_ciphertext = _encrypt(canonical(payload), key, _aad(row))
    if len(row.payload_ciphertext) > Event.MAX_CIPHERTEXT_BYTES:
        fail("director_session_payload_too_large")
    row.save(force_insert=True)
    return _receipt(row, payload)


def configure_director_session(**scope):
    return _transition(stage=Event.CONFIGURED, data=None, **scope)


def save_director_session_buckets(*, buckets, **scope):
    if (type(buckets) is not tuple or not buckets or any(type(bucket) is not str or bucket not in BUCKETS
            for bucket in buckets) or len(buckets) != len(set(buckets))):
        fail("bucket_invalid")
    return _transition(stage=Event.BUCKETS_SAVED, data=list(buckets), **scope)


def stage_director_session_awards(*, awards, **scope):
    return _transition(stage=Event.AWARDS_STAGED, data=_wire_awards(awards), **scope)


def preview_director_session(**scope):
    return _transition(stage=Event.PREVIEWED, data=None, **scope)


@transaction.atomic
def read_director_session(*, user, school_id, academic_year_id, session_id, key=None):
    actor, grant, key = _admit(user, school_id, academic_year_id, session_id, key)
    row = _head(session_id)
    if row is None or not _same_scope(row, school_id, academic_year_id, actor, grant, session_id):
        raise Http404()
    # Historical receipt only; no decrypted rationale or financial payload in
    # the return value and no implication of current commit authorization.
    return _receipt(row, _decode(row, key))


def validate_session_event(row):
    """Model-level boundary for internal writes; PostgreSQL guard is separate."""
    try:
        actor, grant, key = _admit(row.actor_user, row.school_id, row.academic_year_id, row.session_id, None)
        uuid_value(row.action_id)
        if row.actor_grant_id != grant.pk or not row._state.adding:
            fail("director_session_integrity")
        head = _head(row.session_id)
        if (row.revision != (head.revision + 1 if head else 1)
                or row.stage not in _TRANSITIONS[head.stage if head else None]
                or (head is not None and not _same_scope(head, row.school_id, row.academic_year_id, actor, grant, row.session_id))):
            fail("director_session_integrity")
        _decode(row, key)
    except (ValueError, PermissionDenied, Http404) as error:
        raise ValidationError("Invalid fictional director session event.") from error
