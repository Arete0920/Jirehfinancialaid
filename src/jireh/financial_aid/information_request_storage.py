"""Persist E07 portal correspondence using authenticated submitted-case authority.

Journal access is confined to submitted cases within admitted synthetic scopes.
"""
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
import json
import os
from uuid import UUID, uuid5

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils.dateparse import parse_datetime

from jireh.schools.models import HouseholdAccess

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.runtime.customer_financial_policy import financial_profile_available
from jireh.runtime.restricted_admission import restricted_profile_configured, restricted_profile_requested

from .information_request_contract import (
    Action, Authority, Delivery, Event, InformationRequestError, RequestScope, Role,
    open_content, seal_content, transition,
)
from .models import SyntheticInformationRequestEvent as Record
from .synthetic_amendments import _effective, _family, _key, _review_authority, _review_case
from .synthetic_final_submission import _restricted_client


_SCHEMA = "jireh:information-request:event:v1"
MAX_EVENTS = 13
MAX_REQUESTS = 50
_DOCUMENT_NAMESPACE = UUID("02e7e3be-cd0f-4bf3-b3f8-de148be6622b")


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


def information_requests_available():
    if restricted_profile_requested():
        return restricted_profile_configured("customer") and financial_profile_available()
    return (getattr(settings, "JIREH_SYNTHETIC_INFORMATION_REQUEST_ACCEPTANCE", False) is True
            and financial_profile_available())


def _enabled():
    if not information_requests_available():
        raise Http404()
    return _key(None)


def _admit(*, user, school_id, academic_year_id, application_id, request_id, role, household_id=None):
    key = _enabled()
    for value in (school_id, academic_year_id, application_id):
        _uuid(value)
    if request_id is not None:
        _uuid(request_id)
    if role is Role.DIRECTOR and household_id is None:
        actor, grant = _review_authority(user, school_id)
        app, original = _review_case(school_id, academic_year_id, application_id)
        if original.actor_user_id == actor.pk or HouseholdAccess.objects.filter(
                household_id=app.household_id, user=actor, is_active=True).exists():
            raise PermissionDenied()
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
    elif row.stage in (Action.DRAFT.value, Action.PUBLISH.value, Action.RESUME.value,
                       Action.DELIVERY_ATTEMPT.value, Action.DELIVERY_OUTCOME.value) and (
            row.director_grant_id and row.household_grant_id is None):
        role, grant = Role.DIRECTOR, row.director_grant_id
    else:
        _fail("invalid_event_role")
    return _authority(_row_scope(row), role, row.actor_user_id, grant, row.grant_epoch)


def _aad(row):
    return _json([_SCHEMA, str(row.pk), str(row.action_id), row.revision,
                  row.stage, _row_authority(row).binding(), _epoch(row.grant_epoch)])


def _encode(row, *, event, content, manifest, key):
    payload = _json({"digest": event.content_digest, "content": content.hex() if content is not None else None,
        "manifest": manifest, "manifest_digest": event.response_manifest_digest,
        "delivery_evidence": event.delivery_evidence_digest,
        "delivery": event.binding()[-4:-1]})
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
        if type(payload) is not dict:
            _fail("request_history_integrity")
        if set(payload) == {"digest", "content"}:
            payload.update(manifest=None, manifest_digest=None, delivery_evidence=None, delivery=[None, None, None])
        if set(payload) != {"digest", "content", "manifest", "manifest_digest", "delivery_evidence", "delivery"}:
            _fail("request_history_integrity")
        event = Event(row.action_id, _row_authority(row), row.revision, Action(row.stage),
                      content_digest=payload["digest"], response_manifest_digest=payload["manifest_digest"],
                      delivery_attempt_id=row.delivery_attempt_id, recipient_binding_digest=row.recipient_binding_digest,
                      delivery_outcome=Delivery(row.delivery_outcome) if row.delivery_outcome else None,
                      delivery_evidence_digest=payload["delivery_evidence"])
        if event.binding()[-4:-1] != payload["delivery"]:
            _fail("request_history_integrity")
        text = None
        if event.action in (Action.DRAFT, Action.RESPOND) and event.content_digest is not None:
            text = open_content(scope=event.authority.scope, authority=event.authority,
                action_id=event.action_id, purpose=event.action, ciphertext=bytes.fromhex(payload["content"]),
                digest=event.content_digest, key=key)
        elif payload["content"] is not None:
            _fail("request_history_integrity")
        manifest = payload["manifest"]
        if manifest is not None:
            if (event.action is not Action.RESPOND or type(manifest) is not dict
                    or set(manifest) != {"bytes", "sha256", "key"}
                    or manifest["key"] != str(_document_key(row.submission_id, row.action_id))
                    or sha256(_json(manifest)).hexdigest() != event.response_manifest_digest):
                _fail("request_history_integrity")
        elif event.action is Action.RESPOND and event.response_manifest_digest is not None:
            _fail("request_history_integrity")
        return event, text, manifest
    except (InvalidTag, ValueError, TypeError, KeyError, OverflowError, AttributeError):
        _fail("request_history_integrity")


def _db_scope(original, request_id, role, actor, grant):
    return dict(submission_id=original.pk, actor_id=actor.pk, grant_id=grant.pk,
                epoch=grant.updated_at, role=role.value, request_id=request_id)


def _restricted_rows(values, original):
    rows = []
    try:
        for value in values:
            attrs = {field.attname: value[field.attname] for field in Record._meta.concrete_fields
                     if field.name != "payload_ciphertext"}
            for name in ("id", "submission_id", "request_id", "action_id", "director_grant_id", "household_grant_id", "delivery_attempt_id"):
                if attrs[name] is not None:
                    attrs[name] = UUID(attrs[name])
            for name in ("grant_epoch", "created_at", "updated_at"):
                attrs[name] = parse_datetime(attrs[name])
            attrs["payload_ciphertext"] = bytes.fromhex(value["ciphertext"])
            if attrs.pop("submission_id") != original.pk:
                _fail("request_history_integrity")
            rows.append(Record(submission=original, **attrs))
    except (ValueError, KeyError, TypeError, AttributeError):
        _fail("request_history_integrity")
    return rows


def _history(original, request_id, key, role, actor, grant):
    client = _restricted_client()
    if client is None:
        rows = list(Record.objects.filter(submission=original, request_id=request_id)
                    .select_related("submission__application").order_by("revision")[:MAX_EVENTS + 1])
    else:
        values = client.information_request_read(**_db_scope(original, request_id, role, actor, grant))["events"]
        rows = _restricted_rows(values, original)
    if len(rows) > MAX_EVENTS:
        _fail("request_history_integrity")
    decoded = tuple(_decode(row, key) for row in rows)
    events = tuple(event for event, _, _ in decoded)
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
    response_manifest_digest: str | None
    delivery: Delivery | None
    attempt_id: UUID | None


def _receipt(row, state, *, current_source=True):
    return InformationRequestReceipt(row.request_id, row.pk, state.revision, state.stage,
        state.request_digest, state.response_digest, row.source_version, current_source,
        state.response_manifest_digest, state.delivery, state.attempt_id)


@transaction.atomic
def _write(*, action, action_id, expected_revision, text=None, expected_digest=None,
           response_manifest_digest=None, document=None, delivery_attempt_id=None, recipient_binding_digest=None,
           delivery_outcome=None, delivery_evidence_digest=None, **scope_args):
    _uuid(action_id)
    if type(expected_revision) is not int or not 0 <= expected_revision < MAX_EVENTS:
        _fail("invalid_revision")
    role = Role.FAMILY if action is Action.RESPOND else Role.DIRECTOR
    _, original, actor, grant, key = _admit(role=role, **scope_args)
    scope, withdrawn = _scope(original, scope_args["request_id"], key)
    if withdrawn:
        _fail("withdrawn")
    authority = _authority(scope, role, actor.pk, grant.pk, grant.updated_at)
    rows, decoded, state = _history(original, scope.request_id, key, role, actor, grant)
    events = tuple(event for event, _, _ in decoded)
    if events and events[0].authority.scope != scope:
        _fail("source_changed")
    if any(event.authority.actor_id == actor.pk and event.authority.role is not role for event in events):
        raise PermissionDenied()
    manifest = _document_manifest(original.pk, action_id, document) if document is not None else None
    if action is Action.RESPOND and manifest is not None:
        response_manifest_digest = sha256(_json(manifest)).hexdigest()
    event_details = dict(response_manifest_digest=response_manifest_digest, delivery_attempt_id=delivery_attempt_id,
        recipient_binding_digest=recipient_binding_digest, delivery_outcome=delivery_outcome,
        delivery_evidence_digest=delivery_evidence_digest)
    prior = next(((row, pair) for row, pair in zip(rows, decoded, strict=True)
                  if pair[0].action_id == action_id), None)
    if prior is not None:
        row, (event, previous_text, _) = prior
        # Ciphertext has a random nonce: retries compare authenticated original
        # plaintext, not a freshly encrypted value. Never append a second row.
        if (event.authority != authority or event.action is not action or event.revision != expected_revision + 1
                or (action in (Action.DRAFT, Action.RESPOND) and previous_text != text)
                or (action in (Action.PUBLISH, Action.RESUME) and event.content_digest != expected_digest)
                or any(getattr(event, name) != value for name, value in event_details.items())):
            _fail("action_conflict")
        transition(scope=scope, history=events, event=event, current_scope=scope, current_authority=authority)
        previous = transition(scope=scope, history=events[:event.revision - 1], event=event,
                              current_scope=scope, current_authority=authority)
        return _receipt(row, previous.state)
    if expected_revision != (state.revision if state else 0):
        _fail("stale_revision")
    if action is Action.DRAFT and len(_request_ids(original, role, actor, grant)) >= MAX_REQUESTS:
        _fail("request_limit")
    if (action is Action.DELIVERY_ATTEMPT
            and sum(event.action is Action.DELIVERY_ATTEMPT for event in events) >= 3):
        _fail("delivery_attempt_limit")
    content = None
    if action is Action.DRAFT or (action is Action.RESPOND and text is not None):
        if expected_digest is not None:
            _fail("invalid_event_fields")
        content, digest = seal_content(scope=scope, authority=authority, action_id=action_id,
                                      purpose=action, text=text, key=key)
    else:
        if text is not None:
            _fail("invalid_event_fields")
        digest = expected_digest
    event = Event(action_id, authority, expected_revision + 1, action, content_digest=digest, **event_details)
    result = transition(scope=scope, history=events, event=event, current_scope=scope, current_authority=authority)
    if action is Action.RESUME and response_manifest_digest is not None:
        _read_document(next(item for prior, _, item in decoded if prior.action is Action.RESPOND))
    row = Record(submission=original, request_id=scope.request_id, action_id=action_id,
        revision=event.revision, stage=action.value, source_version=scope.source_version,
        source_digest=scope.source_digest, actor_user=actor, grant_epoch=grant.updated_at,
        director_grant=grant if role is Role.DIRECTOR else None,
        household_grant=grant if role is Role.FAMILY else None, delivery_attempt_id=delivery_attempt_id,
        recipient_binding_digest=recipient_binding_digest,
        delivery_outcome=delivery_outcome.value if delivery_outcome else None)
    row.payload_ciphertext = _encode(row, event=event, content=content, manifest=manifest, key=key)
    try:
        with transaction.atomic():
            client = _restricted_client()
            if client is None:
                row.save(force_insert=True)
            else:
                event_id = client.information_request_append(**_db_scope(original, row.request_id, role, actor, grant),
                    event_id=row.pk, action_id=action_id, revision=row.revision, stage=row.stage,
                    source_version=row.source_version, source_digest=row.source_digest, payload=row.payload_ciphertext,
                    attempt_id=delivery_attempt_id, recipient_digest=recipient_binding_digest,
                    outcome=row.delivery_outcome)
                saved = _history(original, row.request_id, key, role, actor, grant)[0][-1]
                if (saved.pk != event_id or saved.pk != row.pk
                        or any(getattr(saved, f.attname) != getattr(row, f.attname)
                               for f in Record._meta.concrete_fields if f.name not in ("created_at", "updated_at"))):
                    _fail("request_write_conflict")
            if manifest is not None:
                _store_document(original.application, manifest, document)
    except (IntegrityError, ValidationError):
        _fail("request_write_conflict")
    return _receipt(row, result.state)


def draft_information_request(*, text, **scope):
    return _write(action=Action.DRAFT, text=text, **scope)


def publish_information_request(*, expected_digest, **scope):
    return _write(action=Action.PUBLISH, expected_digest=expected_digest, **scope)


def respond_to_information_request(*, text=None, document=None, **scope):
    return _write(action=Action.RESPOND, text=text, document=document, **scope)


def resume_information_request_review(*, expected_digest, confirmed, expected_manifest_digest=None, **scope):
    if confirmed is not True:
        _fail("response_review_confirmation_required")
    return _write(action=Action.RESUME, expected_digest=expected_digest,
                  response_manifest_digest=expected_manifest_digest, **scope)


def _read(*, role, **scope_args):
    _, original, actor, grant, key = _admit(role=role, **scope_args)
    rows, decoded, state = _history(original, scope_args["request_id"], key, role, actor, grant)
    if not rows or (role is Role.FAMILY and state.stage is Action.DRAFT):
        raise Http404()
    historical, _ = _scope(original, rows[0].request_id, key, rows[0].source_version)
    if historical != decoded[0][0].authority.scope:
        _fail("request_history_integrity")
    current, withdrawn = _scope(original, rows[0].request_id, key)
    return _receipt(rows[-1], state, current_source=not withdrawn and current == historical), decoded


@transaction.atomic
def read_information_request(*, role, **scope_args):
    receipt, decoded = _read(role=role, **scope_args)
    return (receipt, next(text for event, text, _ in decoded if event.action is Action.DRAFT),
            next((text for event, text, _ in decoded if event.action is Action.RESPOND), None))


@transaction.atomic
def read_information_request_document(*, role, **scope_args):
    _, decoded = _read(role=role, **scope_args)
    manifest = next((item for event, _, item in decoded if event.action is Action.RESPOND), None)
    if manifest is None:
        raise Http404()
    return _read_document(manifest)


def _request_ids(original, role, actor, grant):
    client = _restricted_client()
    if client is not None:
        records = client.information_request_read(**_db_scope(original, original.application_id, role, actor, grant),
                                                  mode="list")["requests"]
        return [UUID(item["request_id"]) for item in records]
    stage = Action.PUBLISH if role is Role.FAMILY else Action.DRAFT
    return list(Record.objects.filter(submission=original, stage=stage)
                .order_by("-created_at", "request_id").values_list("request_id", flat=True)[:MAX_REQUESTS])


@transaction.atomic
def list_information_request_receipts(*, role, **scope_args):
    _, original, actor, grant, key = _admit(role=role, request_id=None, **scope_args)
    ids = _request_ids(original, role, actor, grant)
    if not ids:
        return []
    current, withdrawn = _scope(original, ids[0], key)
    receipts = []
    for request_id in ids:
        rows, decoded, state = _history(original, request_id, key, role, actor, grant)
        if not rows:
            _fail("request_history_integrity")
        source = decoded[0][0].authority.scope
        receipts.append(_receipt(rows[-1], state, current_source=(
            not withdrawn and source.source_version == current.source_version
            and source.source_digest == current.source_digest)))
    return receipts



def list_information_requests(*, role, **scope_args):
    """Preserve the compact status projection used by existing callers."""
    return [{"request_id": str(receipt.request_id), "stage": receipt.stage.value}
            for receipt in list_information_request_receipts(role=role, **scope_args)]


def _document_key(submission_id, action_id):
    return uuid5(_DOCUMENT_NAMESPACE, f"{submission_id}:{action_id}")


def _document_manifest(submission_id, action_id, document):
    from jireh.runtime.restricted_fixtures import MAX_SUPPORTING_DOCUMENT_BYTES

    if type(document) is not bytes or not 0 < len(document) <= MAX_SUPPORTING_DOCUMENT_BYTES:
        _fail("invalid_supplemental_document")
    return {"key": str(_document_key(submission_id, action_id)), "bytes": len(document),
            "sha256": sha256(document).hexdigest()}


def _store_document(application, manifest, data):
    from jireh.runtime.restricted_fixtures import supporting_document_authorizations, supporting_document_matches
    from .document_lifecycle import _require_backend
    from .synthetic_document_views import _ALLOWED_FIXTURES, _backend

    if restricted_profile_requested():
        if not supporting_document_matches(data, supporting_document_authorizations(application)):
            _fail("supplemental_document_not_admitted")
    elif data not in _ALLOWED_FIXTURES:
        _fail("supplemental_document_not_admitted")
    backend = _backend()
    _require_backend(backend)
    if backend.inspect(data) != ("application/pdf", True):
        _fail("supplemental_document_scan_rejected")
    from .local_encrypted_backend import PrivateDocumentStorageError

    try:
        backend.put(manifest["key"], data)
    except PrivateDocumentStorageError as exc:
        # A retry can find the encrypted object written before an interrupted
        # database commit. Only the exact authenticated bytes may be reused.
        if str(exc) != "private_storage_object_exists" or _read_document(manifest) != data:
            raise


def _read_document(manifest):
    from .document_lifecycle import _require_backend, _verified_document_content
    from .synthetic_document_views import _backend

    backend = _backend()
    _require_backend(backend)
    return _verified_document_content(backend, manifest["key"], manifest["bytes"], manifest["sha256"])


def validate_event_record(row):
    """Validate trusted ORM writes; raw database protection is separate."""
    try:
        key = _enabled()
        if not row._state.adding:
            _fail("request_history_integrity")
        event, _, _ = _decode(row, key)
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
        _, decoded, _ = _history(original, row.request_id, key, role, actor, grant)
        history = tuple(prior for prior, _, _ in decoded)
        if any(prior.authority.actor_id == actor.pk and prior.authority.role is not role for prior in history):
            _fail("role_mismatch")
        if transition(scope=scope, history=history, event=event, current_scope=scope,
                      current_authority=event.authority).is_retry:
            _fail("action_conflict")
    except (ValueError, PermissionDenied, Http404, TypeError, AttributeError):
        raise ValidationError("Invalid fictional information request event.") from None


def correspondence_holds_assessment(original, user, source_version):
    """Called under the submitted-assessment service's case and actor locks."""
    if not information_requests_available():
        return False
    client = _restricted_client()
    if client is not None:
        return client.information_request_hold(submission_id=original.pk, actor_id=user.pk)
    return Record.objects.filter(submission=original, source_version=source_version, stage=Action.PUBLISH).exclude(
        request_id__in=Record.objects.filter(submission=original, stage=Action.RESUME).values("request_id")).exists()
