"""Persist E07 portal correspondence using authenticated submitted-case authority.

Only the disposable fictional profile is admitted. Restricted-runtime journal
operations, document response admission, transport and signed HTTP routes are
separate integration boundaries; this service never sends mail or edits awards.
"""
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
import json
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.runtime.restricted_admission import restricted_profile_requested

from .information_request_contract import (
    Action, Authority, Event, InformationRequestError, RequestScope, Role,
    open_content, seal_content, transition,
)
from .models import SyntheticInformationRequestEvent as Record
from .synthetic_amendments import _effective, _family, _key, _review_authority, _review_case


_SCHEMA = "jireh:information-request:event:v1"


def _fail(code):
    raise InformationRequestError(code)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _uuid(value):
    if type(value) is not UUID or value.int == 0:
        _fail("invalid_identity")
    return value


def _epoch(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _enabled():
    if (restricted_profile_requested()
            or getattr(settings, "JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE", False) is not True):
        raise Http404()
    return _key(None)


def _admit(*, user, school_id, academic_year_id, application_id, request_id, role, household_id=None):
    key = _enabled()
    for value in (school_id, academic_year_id, application_id, request_id):
        _uuid(value)
    if role is Role.DIRECTOR and household_id is None:
        actor, grant = _review_authority(user, school_id)
        app, original = _review_case(school_id, academic_year_id, application_id)
    elif role is Role.FAMILY and household_id is not None:
        _uuid(household_id)
        app, grant, original = _family(dict(user=user, school_id=school_id,
            household_id=household_id, academic_year_id=academic_year_id))
        actor = get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True).first()
        if app.pk != application_id or actor is None or not nonprivileged_family_account(actor):
            raise Http404()
    else:
        raise Http404()
    return app, original, actor, grant, key


def _scope(original, request_id, key, version=None):
    current = _effective(original, key, version)
    proposal, decision = current["source_proposal"], current["decision"]
    source_digest = sha256(_json([
        "jireh:information-request:source:v1", str(original.pk), original.review_digest,
        sha256(bytes(original.questionnaire_ciphertext)).hexdigest(),
        sha256(bytes(original.evidence_ciphertext)).hexdigest(), current["version"],
        str(proposal.pk) if proposal else None, proposal.review_digest if proposal else None,
        str(decision.pk) if decision else None, current["withdrawn"],
    ])).hexdigest()
    app = original.application
    return RequestScope(request_id, app.school_id, app.academic_year_id, app.household_id,
                        app.pk, original.pk, current["version"], source_digest), current["withdrawn"]


def _row_scope(row):
    app = row.submission.application
    return RequestScope(row.request_id, app.school_id, app.academic_year_id, app.household_id,
                        app.pk, row.submission_id, row.source_version, row.source_digest)


def _authority(scope, role, actor_id, grant_id, epoch):
    return Authority(scope, role, actor_id, grant_id, sha256(_epoch(epoch).encode("ascii")).hexdigest())


def _row_authority(row):
    if row.stage == Action.RESPOND.value and row.household_grant_id and row.director_grant_id is None:
        role, grant = Role.FAMILY, row.household_grant_id
    elif row.stage in (Action.DRAFT.value, Action.PUBLISH.value, Action.RESUME.value) and (
            row.director_grant_id and row.household_grant_id is None):
        role, grant = Role.DIRECTOR, row.director_grant_id
    else:
        _fail("invalid_event_role")
    return _authority(_row_scope(row), role, row.actor_user_id, grant, row.grant_epoch)


def _aad(row):
    return _json([_SCHEMA, str(row.pk), str(row.action_id), row.revision,
                  row.stage, _row_authority(row).binding(), _epoch(row.grant_epoch)])


def _encode(row, *, digest, content, key):
    payload = _json({"digest": digest, "content": content.hex() if content is not None else None})
    nonce = os.urandom(12)
    ciphertext = nonce + AESGCM(key).encrypt(nonce, payload, _aad(row))
    if len(ciphertext) > Record.MAX_CIPHERTEXT_BYTES:
        _fail("request_payload_too_large")
    return ciphertext


def _decode(row, key):
    try:
        ciphertext = bytes(row.payload_ciphertext)
        if not 28 < len(ciphertext) <= Record.MAX_CIPHERTEXT_BYTES:
            _fail("request_history_integrity")
        payload = json.loads(AESGCM(key).decrypt(ciphertext[:12], ciphertext[12:], _aad(row)))
        if type(payload) is not dict or set(payload) != {"digest", "content"}:
            _fail("request_history_integrity")
        event = Event(row.action_id, _row_authority(row), row.revision, Action(row.stage),
                      content_digest=payload["digest"])
        event.binding()
        text = None
        if event.action in (Action.DRAFT, Action.RESPOND):
            text = open_content(scope=event.authority.scope, authority=event.authority,
                action_id=event.action_id, purpose=event.action, ciphertext=bytes.fromhex(payload["content"]),
                digest=event.content_digest, key=key)
        elif payload["content"] is not None:
            _fail("request_history_integrity")
        return event, text
    except (InvalidTag, ValueError, TypeError, KeyError, OverflowError, AttributeError):
        _fail("request_history_integrity")


def _history(original, request_id, key):
    rows = list(Record.objects.filter(submission=original, request_id=request_id)
                .select_related("submission__application").order_by("revision")[:5])
    # Only the four persisted portal events are admitted; delivery stays closed.
    if len(rows) > 4:
        _fail("request_history_integrity")
    decoded = tuple(_decode(row, key) for row in rows)
    events = tuple(event for event, _ in decoded)
    if events:
        actors = {role: {event.authority.actor_id for event in events if event.authority.role is role}
                  for role in Role}
        if actors[Role.FAMILY] & actors[Role.DIRECTOR]:
            _fail("request_history_integrity")
        last = events[-1]
        result = transition(scope=last.authority.scope, history=events[:-1], event=last,
            current_scope=last.authority.scope, current_authority=last.authority)
        return rows, decoded, result.state
    return rows, decoded, None


@dataclass(frozen=True, slots=True, repr=False)
class InformationRequestReceipt:
    request_id: UUID
    event_id: UUID
    revision: int
    stage: Action
    request_digest: str | None
    response_digest: str | None
    source_version: int
    current_source: bool


def _receipt(row, state, *, current_source=True):
    return InformationRequestReceipt(row.request_id, row.pk, state.revision, state.stage,
        state.request_digest, state.response_digest, row.source_version, current_source)


@transaction.atomic
def _write(*, action, action_id, expected_revision, text=None, expected_digest=None, **scope_args):
    _uuid(action_id)
    if type(expected_revision) is not int or not 0 <= expected_revision <= 3:
        _fail("invalid_revision")
    role = Role.FAMILY if action is Action.RESPOND else Role.DIRECTOR
    _, original, actor, grant, key = _admit(role=role, **scope_args)
    scope, withdrawn = _scope(original, scope_args["request_id"], key)
    if withdrawn:
        _fail("withdrawn")
    authority = _authority(scope, role, actor.pk, grant.pk, grant.updated_at)
    rows, decoded, state = _history(original, scope.request_id, key)
    events = tuple(event for event, _ in decoded)
    if events and events[0].authority.scope != scope:
        _fail("source_changed")
    if any(event.authority.actor_id == actor.pk and event.authority.role is not role for event in events):
        raise PermissionDenied()
    prior = next(((row, pair) for row, pair in zip(rows, decoded, strict=True)
                  if pair[0].action_id == action_id), None)
    if prior is not None:
        row, (event, previous_text) = prior
        # Ciphertext has a random nonce: retries compare authenticated original
        # plaintext, not a freshly encrypted value. Never append a second row.
        if (event.authority != authority or event.action is not action or event.revision != expected_revision + 1
                or (action in (Action.DRAFT, Action.RESPOND) and previous_text != text)
                or (action in (Action.PUBLISH, Action.RESUME) and event.content_digest != expected_digest)):
            _fail("action_conflict")
        transition(scope=scope, history=events, event=event, current_scope=scope, current_authority=authority)
        previous = transition(scope=scope, history=events[:event.revision - 1], event=event,
                              current_scope=scope, current_authority=authority)
        return _receipt(row, previous.state)
    if expected_revision != (state.revision if state else 0):
        _fail("stale_revision")
    content = None
    if action in (Action.DRAFT, Action.RESPOND):
        if expected_digest is not None:
            _fail("invalid_event_fields")
        content, digest = seal_content(scope=scope, authority=authority, action_id=action_id,
                                      purpose=action, text=text, key=key)
    else:
        if text is not None:
            _fail("invalid_event_fields")
        digest = expected_digest
    event = Event(action_id, authority, expected_revision + 1, action, content_digest=digest)
    result = transition(scope=scope, history=events, event=event, current_scope=scope, current_authority=authority)
    row = Record(submission=original, request_id=scope.request_id, action_id=action_id,
        revision=event.revision, stage=action.value, source_version=scope.source_version,
        source_digest=scope.source_digest, actor_user=actor, grant_epoch=grant.updated_at,
        director_grant=grant if role is Role.DIRECTOR else None,
        household_grant=grant if role is Role.FAMILY else None)
    row.payload_ciphertext = _encode(row, digest=digest, content=content, key=key)
    try:
        with transaction.atomic():
            row.save(force_insert=True)
    except (IntegrityError, ValidationError):
        _fail("request_write_conflict")
    return _receipt(row, result.state)


def draft_information_request(*, text, **scope):
    return _write(action=Action.DRAFT, text=text, **scope)


def publish_information_request(*, expected_digest, **scope):
    return _write(action=Action.PUBLISH, expected_digest=expected_digest, **scope)


def respond_to_information_request(*, text, **scope):
    return _write(action=Action.RESPOND, text=text, **scope)


def resume_information_request_review(*, expected_digest, confirmed, **scope):
    if confirmed is not True:
        _fail("response_review_confirmation_required")
    return _write(action=Action.RESUME, expected_digest=expected_digest, **scope)


@transaction.atomic
def read_information_request(*, role, **scope_args):
    _, original, _, _, key = _admit(role=role, **scope_args)
    rows, decoded, state = _history(original, scope_args["request_id"], key)
    if not rows or (role is Role.FAMILY and state.stage is Action.DRAFT):
        raise Http404()
    historical, _ = _scope(original, rows[0].request_id, key, rows[0].source_version)
    if historical != decoded[0][0].authority.scope:
        _fail("request_history_integrity")
    current, withdrawn = _scope(original, rows[0].request_id, key)
    return (_receipt(rows[-1], state, current_source=not withdrawn and current == historical),
            next(text for event, text in decoded if event.action is Action.DRAFT),
            next((text for event, text in decoded if event.action is Action.RESPOND), None))


def validate_event_record(row):
    """Validate trusted ORM writes; raw database protection is separate."""
    try:
        key = _enabled()
        if not row._state.adding:
            _fail("request_history_integrity")
        event, _ = _decode(row, key)
        role = event.authority.role
        app = row.submission.application
        scope_args = dict(user=row.actor_user, school_id=app.school_id, academic_year_id=app.academic_year_id,
                          application_id=app.pk, request_id=row.request_id, role=role)
        if role is Role.FAMILY:
            scope_args["household_id"] = app.household_id
        _, original, actor, grant, _ = _admit(**scope_args)
        scope, withdrawn = _scope(original, row.request_id, key)
        if withdrawn or event.authority != _authority(scope, role, actor.pk, grant.pk, grant.updated_at):
            _fail("authority_changed")
        _, decoded, _ = _history(original, row.request_id, key)
        history = tuple(prior for prior, _ in decoded)
        if any(prior.authority.actor_id == actor.pk and prior.authority.role is not role for prior in history):
            _fail("role_mismatch")
        if transition(scope=scope, history=history, event=event, current_scope=scope,
                      current_authority=event.authority).is_retry:
            _fail("action_conflict")
    except (ValueError, PermissionDenied, Http404, TypeError, AttributeError):
        raise ValidationError("Invalid fictional information request event.") from None
