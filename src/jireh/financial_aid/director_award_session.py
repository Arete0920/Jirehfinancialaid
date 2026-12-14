"""Persist and verify the fictional director workflow using the award journal."""
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
from hmac import compare_digest
import json
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.utils import timezone

from jireh.runtime.restricted_admission import restricted_profile_configured, restricted_profile_requested
from .director_award_preview import (
    DirectorDecisionReadback, DirectorPreviewScope, DirectorStagedAward,
    build_director_award_preview, director_preview_snapshot, require_current_director_preview,
    restore_director_award_preview, verify_director_decision_readback,
)
from .models import (
    SyntheticDirectorAwardSessionEvent as Event, SyntheticStudentAidDecision,
)
from .submitted_aid import (
    _actor, _assessment, _assessment_evidence, _case, _decrypt, _effective,
    _enabled, _encrypt, _is_current, _key, _latest, _not_family, _policy,
    _policy_head, _read_reason, _reason, _require_audits, _restricted_client, _retry_aborted_assessment, _year,
    record_student_bucket_decision,
)
from .submitted_aid_policy import BUCKETS, PERMISSIONS, canonical, digest_value, fail, integer, uuid_string, uuid_value


_SCHEMA = "synthetic-director-award-session-v1"
_TRANSITIONS = {
    None: (Event.CONFIGURED,),
    Event.CONFIGURED: (Event.BUCKETS_SAVED,),
    Event.BUCKETS_SAVED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED),
    Event.AWARDS_STAGED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED, Event.PREVIEWED),
    Event.PREVIEWED: (Event.BUCKETS_SAVED, Event.AWARDS_STAGED, Event.PREVIEWED, Event.COMMITTED),
    Event.COMMITTED: (Event.VERIFIED,),
    Event.VERIFIED: (),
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
    commit_digest: str | None
    decision_ids: tuple[UUID, ...]
    budget_cents: int | None


def _admit(user, school_id, academic_year_id, session_id, key):
    if restricted_profile_requested() and not restricted_profile_configured("customer"):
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
            or payload["schema"] != _SCHEMA or type(payload["state"]) is not dict):
        fail("director_session_integrity")
    fields = {"policy_id", "policy_sha256", "plan_id", "buckets", "awards",
              "staged_ciphertext_sha256", "preview_digest", "projected_allocated_cents"}
    if row.stage in (Event.COMMITTED, Event.VERIFIED):
        fields |= {"commit"}
    state = payload["state"]
    if row.stage in (Event.PREVIEWED, Event.COMMITTED, Event.VERIFIED) and "preview" in state:
        fields.add("preview")
    if set(state) != fields:
        fail("director_session_integrity")
    return payload


def _same_scope(row, school_id, year_id, actor, grant, session_id):
    return (row.school_id, row.academic_year_id, row.actor_user_id, row.actor_grant_id, row.session_id) == (
        school_id, year_id, actor.pk, grant.pk, session_id)


@dataclass(frozen=True, slots=True)
class _History:
    school_id: UUID
    year_id: UUID
    session_id: UUID
    actor_id: int
    grant_id: UUID

    def _args(self):
        return dict(school_id=self.school_id, academic_year_id=self.year_id, session_id=self.session_id,
                    actor_id=self.actor_id, grant_id=self.grant_id)

    def find(self, lookup, *, identity=None, before=1):
        client = _restricted_client()
        if client is not None:
            data = client.director_session_read(**self._args(), lookup=lookup,
                                                identity=identity or self.session_id, before=before)
            if data is None or lookup == "sessions":
                return data
            return Event(pk=uuid_string(data["id"]), session_id=self.session_id, school_id=self.school_id,
                         academic_year_id=self.year_id, actor_user_id=self.actor_id, actor_grant_id=self.grant_id,
                         action_id=uuid_string(data["action_id"]), revision=data["revision"],
                         stage=data["stage"], payload_ciphertext=bytes.fromhex(data["ciphertext"]))
        rows = Event.objects.filter(session_id=self.session_id).order_by("-revision")
        if lookup == "sessions":
            scoped = Event.objects.filter(school_id=self.school_id, academic_year_id=self.year_id,
                actor_user_id=self.actor_id, actor_grant_id=self.grant_id)
            latest = scoped.filter(session_id=OuterRef("session_id")).order_by("-revision").values("pk")
            return {"sessions": list(scoped.filter(pk=Subquery(latest[:1])).order_by("-created_at", "session_id")
                                     .values("session_id", "revision", "stage")[:25])}
        if lookup == "action":
            return Event.objects.filter(action_id=identity).first()
        if lookup == "event":
            return rows.filter(pk=identity).first()
        if lookup == "staged":
            return rows.filter(revision__lt=before, stage=Event.AWARDS_STAGED).first()
        return rows.first()

    def append(self, row):
        client = _restricted_client()
        if client is None:
            row.save(force_insert=True)
            return
        row.clean()
        identity = client.director_session_append(**self._args(), event_id=row.pk, action_id=row.action_id,
            revision=row.revision, stage=row.stage, ciphertext=bytes(row.payload_ciphertext))
        saved = self.find("event", identity=identity)
        if (identity != row.pk or saved is None or saved.action_id != row.action_id
                or saved.revision != row.revision or saved.stage != row.stage
                or not compare_digest(saved.payload_ciphertext, row.payload_ciphertext)):
            raise client.RestrictedTransitionUnavailable("Restricted director session readback mismatch")


def _receipt(row, payload):
    state = payload["state"]
    commit = state.get("commit")
    return DirectorSessionReceipt(row.pk, row.session_id, row.revision, row.stage,
        state["preview_digest"], state["projected_allocated_cents"], commit["digest"] if commit else None,
        tuple(uuid_string(item) for item in commit["decision_ids"]) if commit else (),
        state["preview"]["scope"]["budget_cents"] if "preview" in state else None)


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
        policy.plan.as_plan().annual_aid_budget_cents, sum(row.amount_cents for row in latest),
        grant.updated_at.astimezone(UTC).isoformat())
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
            data["amount_cents"], state["staged_ciphertext_sha256"],
            assessment.policy_id if assessment.policy_id != policy.pk else None))
    return build_director_award_preview(scope=scope, buckets=tuple(state["buckets"]), awards=tuple(staged))


def _historical_identity(*, preview, state, key):
    actions = [award.action_id for award in preview.awards]
    rows = SyntheticStudentAidDecision.objects.filter(action_id__in=actions,
        submission__application__school_id=preview.scope.school_id,
        submission__application__academic_year_id=preview.scope.academic_year_id).select_related(
            "submission__application", "assessment", "supersedes", "audit").in_bulk(field_name="action_id")
    projections, audit_digests = [], []
    for award, data in zip(preview.awards, state["awards"], strict=True):
        row = rows.get(award.action_id)
        if row is None or not hasattr(row, "audit"):
            fail("director_session_audit_missing")
        audit = row.audit
        previous_amount = row.supersedes.amount_cents if row.supersedes_id else 0
        expected = dict(schema="synthetic-student-aid-decision-audit-v1", submission_id=str(row.submission_id),
            assessment_id=str(row.assessment_id), policy_id=str(row.assessment.policy_id),
            selection_id=str(row.selection_id), bucket=row.bucket, revision=row.revision,
            supersedes_id=str(row.supersedes_id) if row.supersedes_id else None,
            source_version=row.assessment.source_version, previous_amount_cents=previous_amount,
            amount_cents=row.amount_cents)
        if (audit.actor_user_id != row.actor_user_id or audit.action_id != row.action_id
                or type(audit.metadata) is not dict
                or any(audit.metadata.get(name) != value for name, value in expected.items())
                or row.assessment.evidence_sha256 != award.assessment_evidence_sha256
                or _read_reason(row, key) != data["reason"]):
            fail("director_session_audit_mismatch")
        app = row.submission.application
        projections.append(DirectorDecisionReadback(row.pk, row.action_id, app.school_id, app.academic_year_id,
            app.pk, row.submission_id, row.assessment_id, row.assessment.source_version, row.selection_id,
            row.bucket, row.revision, row.supersedes_id, previous_amount, row.amount_cents,
            row.actor_user_id, row.actor_grant_id, row.assessment.policy_id))
        audit_digests.append(sha256(canonical([str(audit.pk), audit.metadata])).hexdigest())
    ids = verify_director_decision_readback(preview=preview, decisions=tuple(projections))
    return [str(identity) for identity in ids], audit_digests


def _commit(*, head, history, state, data, actor, grant, key, policy, action_id):
    scope = dict(school_id=head.school_id, academic_year_id=head.academic_year_id)
    staged = history.find("staged", before=head.revision)
    if (staged is None or _decode(staged, key)["state"]["awards"] != state["awards"]
            or sha256(bytes(staged.payload_ciphertext)).hexdigest() != state["staged_ciphertext_sha256"]):
        fail("director_session_integrity")
    if not compare_digest(data["preview_digest"], state["preview_digest"]):
        fail("director_award_preview_changed")
    preview = _build_preview(**scope, session_id=head.session_id, actor=actor, grant=grant, key=key,
                             policy=policy, state=state)
    # Earlier preparation events have no captured grant epoch. A fresh
    # preview adds that binding without replacing the original history.
    if "preview" not in state:
        fail("director_session_preview_refresh_required")
    saved = restore_director_award_preview(state["preview"])
    require_current_director_preview(saved=saved, current=preview,
                                     expected_digest=state["preview_digest"], confirm=data["confirm"])
    if preview.projected_allocated_cents > preview.scope.budget_cents:
        fail("budget_exceeded")
    # Apply releases before increases so an offsetting change never dips into
    # an unapproved budget or an intermediate stacking/cap violation.
    ordered = sorted(zip(preview.awards, state["awards"], strict=True),
                     key=lambda item: item[0].amount_cents - item[0].previous_amount_cents)
    for award, staged_data in ordered:
        record_student_bucket_decision(user=actor, **scope, application_id=award.application_id,
            action_id=award.action_id, assessment_id=award.assessment_id, selection_id=award.selection_id,
            bucket=award.bucket, expected_revision=award.expected_revision, amount_cents=award.amount_cents,
            reason=staged_data["reason"], key=key)
    allocated = sum(row.amount_cents for row in _latest(head.school_id, head.academic_year_id))
    if allocated != preview.projected_allocated_cents:
        fail("director_session_allocation_mismatch")
    decision_ids, audits = _historical_identity(preview=preview, state=state, key=key)
    evidence = dict(schema="synthetic-director-award-commit-v1", action_id=str(action_id),
        preview_event_id=str(head.pk), preview_digest=preview.digest, decision_ids=decision_ids, audit_sha256=audits)
    state["commit"] = evidence | {"digest": sha256(canonical(evidence)).hexdigest()}


def _verify(head, history, state, key, expected_digest):
    commit = state["commit"]
    evidence = {name: value for name, value in commit.items() if name != "digest"}
    if (commit["schema"] != "synthetic-director-award-commit-v1" or commit["action_id"] != str(head.action_id)
            or not compare_digest(expected_digest, commit["digest"])
            or not compare_digest(commit["digest"], sha256(canonical(evidence)).hexdigest())):
        fail("director_session_commit_mismatch")
    saved = history.find("event", identity=uuid_string(commit["preview_event_id"]))
    if saved is None or saved.revision != head.revision - 1 or saved.stage != Event.PREVIEWED:
        fail("director_session_commit_mismatch")
    if _decode(saved, key)["state"] != {name: value for name, value in state.items() if name != "commit"}:
        fail("director_session_commit_mismatch")
    preview = restore_director_award_preview(state["preview"])
    if (not compare_digest(preview.digest, state["preview_digest"])
            or not compare_digest(preview.digest, commit["preview_digest"])
            or preview.projected_allocated_cents != state["projected_allocated_cents"]):
        fail("director_session_commit_mismatch")
    decisions, audits = _historical_identity(preview=preview, state=state, key=key)
    if (decisions, audits) != (commit["decision_ids"], commit["audit_sha256"]):
        fail("director_session_commit_mismatch")


@_retry_aborted_assessment
@transaction.atomic
def _transition(*, user, school_id, academic_year_id, session_id, action_id, expected_revision,
                stage, data, key=None):
    actor, grant, key = _admit(user, school_id, academic_year_id, session_id, key)
    uuid_value(action_id)
    integer(expected_revision, maximum=2147483646)
    request = _request(stage, expected_revision, data)
    history = _History(school_id, academic_year_id, session_id, actor.pk, grant.pk)
    prior_action = history.find("action", identity=action_id)
    if prior_action is not None:
        if not _same_scope(prior_action, school_id, academic_year_id, actor, grant, session_id):
            fail("action_conflict")
        payload = _decode(prior_action, key)
        if (prior_action.stage != stage or prior_action.revision != expected_revision + 1
                or not compare_digest(payload["request"], request)):
            fail("action_conflict")
        return _receipt(prior_action, payload)
    head = history.find("head")
    if head is not None and not _same_scope(head, school_id, academic_year_id, actor, grant, session_id):
        raise Http404()
    if expected_revision != (head.revision if head else 0):
        fail("revision_changed")
    if stage not in _TRANSITIONS[head.stage if head else None]:
        fail("director_session_stage_invalid")
    if stage == Event.VERIFIED:
        state = _decode(head, key)["state"]
        _verify(head, history, state, key, data)
    elif stage == Event.CONFIGURED:
        policy = _active_policy(school_id, academic_year_id)
        state = dict(policy_id=str(policy.pk), policy_sha256=policy.policy_sha256, plan_id=str(policy.plan_id),
                     buckets=[], awards=[], staged_ciphertext_sha256=None, preview_digest=None,
                     projected_allocated_cents=None)
    else:
        state = _decode(head, key)["state"]
        policy = _active_policy(school_id, academic_year_id, state)
        if stage == Event.COMMITTED:
            _commit(head=head, history=history, state=state, data=data, actor=actor, grant=grant, key=key, policy=policy,
                    action_id=action_id)
        elif stage == Event.BUCKETS_SAVED:
            state.pop("preview", None)
            state.update(buckets=data, awards=[], staged_ciphertext_sha256=None,
                         preview_digest=None, projected_allocated_cents=None)
        elif stage == Event.AWARDS_STAGED:
            state.pop("preview", None)
            awards = data
            if isinstance(data, dict):
                if "add" in data:
                    award = data["add"]
                    slot = ("application_id", "selection_id", "bucket")
                    awards = [item for item in state["awards"]
                              if any(item[name] != award[name] for name in slot)] + [award]
                else:
                    awards = [item for item in state["awards"] if item["action_id"] != data["remove"]]
                    if len(awards) == len(state["awards"]):
                        fail("director_session_award_missing")
            if any(award["bucket"] not in state["buckets"] for award in awards):
                fail("bucket_invalid")
            state.update(awards=awards, staged_ciphertext_sha256=None, preview_digest=None,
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
            state.update(preview_digest=preview.digest, projected_allocated_cents=preview.projected_allocated_cents,
                         preview=director_preview_snapshot(preview.scope, preview.buckets, preview.awards))
    row = Event(session_id=session_id, school_id=school_id, academic_year_id=academic_year_id,
        actor_user=actor, actor_grant=grant, action_id=action_id, revision=expected_revision + 1, stage=stage)
    payload = {"schema": _SCHEMA, "request": request, "state": state}
    row.payload_ciphertext = _encrypt(canonical(payload), key, _aad(row))
    if len(row.payload_ciphertext) > Event.MAX_CIPHERTEXT_BYTES:
        fail("director_session_payload_too_large")
    history.append(row)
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


def add_director_session_award(*, award, **scope):
    return _transition(stage=Event.AWARDS_STAGED, data={"add": _wire_awards((award,))[0]}, **scope)


def remove_director_session_award(*, award_action_id, **scope):
    uuid_value(award_action_id)
    return _transition(stage=Event.AWARDS_STAGED, data={"remove": str(award_action_id)}, **scope)


def preview_director_session(**scope):
    return _transition(stage=Event.PREVIEWED, data=None, **scope)


def commit_director_session(*, preview_digest, confirm, **scope):
    digest_value(preview_digest)
    if confirm is not True:
        fail("director_award_preview_confirmation_required")
    return _transition(stage=Event.COMMITTED, data={"preview_digest": preview_digest, "confirm": confirm}, **scope)


def verify_director_session(*, commit_digest, **scope):
    digest_value(commit_digest)
    return _transition(stage=Event.VERIFIED, data=commit_digest, **scope)


@transaction.atomic
def _read_session(*, user, school_id, academic_year_id, session_id, key=None):
    actor, grant, key = _admit(user, school_id, academic_year_id, session_id, key)
    row = _History(school_id, academic_year_id, session_id, actor.pk, grant.pk).find("head")
    if row is None or not _same_scope(row, school_id, academic_year_id, actor, grant, session_id):
        raise Http404()
    return row, _decode(row, key)


def read_director_session(**scope):
    return _receipt(*_read_session(**scope))


def read_director_session_details(**scope):
    row, payload = _read_session(**scope)
    state = payload["state"]
    awards = tuple({name: award[name] for name in ("action_id", "application_id", "bucket", "amount_cents")}
                   for award in state["awards"])
    return _receipt(row, payload), tuple(state["buckets"]), awards


@transaction.atomic
def list_director_sessions(*, user, school_id, academic_year_id):
    # The read routine uses the school identifier only as a nonzero placeholder
    # in list mode; rows remain bound to this school, year, account and grant.
    actor, grant, _ = _admit(user, school_id, academic_year_id, school_id, None)
    history = _History(school_id, academic_year_id, school_id, actor.pk, grant.pk)
    return history.find("sessions")["sessions"]


def validate_session_event(row):
    """Model-level boundary for internal writes; PostgreSQL guard is separate."""
    try:
        actor, grant, key = _admit(row.actor_user, row.school_id, row.academic_year_id, row.session_id, None)
        uuid_value(row.action_id)
        if row.actor_grant_id != grant.pk or not row._state.adding:
            fail("director_session_integrity")
        history = _History(row.school_id, row.academic_year_id, row.session_id, actor.pk, grant.pk)
        head = history.find("head")
        if (row.revision != (head.revision + 1 if head else 1)
                or row.stage not in _TRANSITIONS[head.stage if head else None]
                or (head is not None and not _same_scope(head, row.school_id, row.academic_year_id, actor, grant, row.session_id))):
            fail("director_session_integrity")
        _decode(row, key)
    except (ValueError, PermissionDenied, Http404) as error:
        raise ValidationError("Invalid fictional director session event.") from error
