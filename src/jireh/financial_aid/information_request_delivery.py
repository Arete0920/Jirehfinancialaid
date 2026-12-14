"""Synthetic notice delivery with an immutable claim before transport."""
from hashlib import sha256
from hmac import digest, compare_digest
from uuid import uuid5

from django.core import mail
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, get_connection
from django.core.validators import validate_email
from django.db import transaction

from jireh.runtime.customer_family_sessions import nonprivileged_family_account
from jireh.schools.models import HouseholdAccess, VerifiedRecoveryContact

from .information_request_contract import Action, Delivery, Role, generic_notice
from .information_request_storage import _admit, _db_scope, _fail, _history, _json, _scope, _write
from .local_encrypted_backend import PrivateDocumentStorageError
from .synthetic_document_views import _backend
from .synthetic_final_submission import _restricted_client


_SENDER = "notices@jireh.example.invalid"
_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


def _recipient(original, request_id, actor, grant):
    client = _restricted_client()
    if client is not None:
        contact = client.information_request_recipient(**_db_scope(original, request_id, Role.DIRECTOR, actor, grant))
    else:
        family = HouseholdAccess.objects.select_related("user").filter(
            household_id=original.application.household_id, user_id=original.actor_user_id, is_active=True,
        ).first()
        contact = None
        if family and nonprivileged_family_account(family.user):
            proof = VerifiedRecoveryContact.objects.filter(user=family.user, superseded_at__isnull=True,
                proof__user=family.user, proof__consumed_at__isnull=False).select_related("proof").first()
            if proof and proof.email == proof.proof.email:
                contact = dict(contact_id=str(proof.pk), proof_id=str(proof.proof_id), email=proof.email,
                               grant_id=str(family.pk), grant_epoch=family.updated_at.isoformat())
    if contact is None:
        _fail("verified_synthetic_recipient_unavailable")
    address = contact["email"]
    try:
        validate_email(address)
    except ValidationError:
        _fail("verified_synthetic_recipient_unavailable")
    if address != address.strip().casefold() or not address.endswith(".invalid"):
        _fail("verified_synthetic_recipient_unavailable")
    return contact


def _binding(key, request_id, contact):
    return digest(key, _json(["jireh:information-request:recipient:v1", str(request_id), contact]), "sha256").hex()


def _message_id(attempt_id):
    return f"<{attempt_id}@jireh.example.invalid>"


def _mailbox_receipts(state, address):
    subject, body = generic_notice()
    return [message for message in getattr(mail, "outbox", ())
        if message.extra_headers.get("Message-ID") == _message_id(state.attempt_id)
        and message.subject == subject and message.body == body
        and message.from_email == _SENDER and message.recipients() == [address]]


def _observation(state):
    return (str(uuid5(state.attempt_id, "jireh:synthetic-mailbox-observation:v1")),
            _json([_message_id(state.attempt_id), state.recipient_binding_digest, *generic_notice()]))


def _retain_observation(state, address):
    if len(_mailbox_receipts(state, address)) == 1:
        key, payload = _observation(state)
        try:
            _backend().put(key, payload)
        except PrivateDocumentStorageError:
            # The encrypted journal still records the transport observation.
            # Reconciliation can use the current worker's mailbox if available.
            pass


def _has_observation(state, address):
    key, expected = _observation(state)
    try:
        captured = _backend().get(key)
    except PrivateDocumentStorageError:
        return len(_mailbox_receipts(state, address)) == 1
    return compare_digest(captured, expected)


def _outcome(scope, state, outcome, evidence):
    return _write(**scope, action=Action.DELIVERY_OUTCOME, expected_revision=state.revision,
        action_id=uuid5(state.attempt_id, outcome.value), delivery_attempt_id=state.attempt_id,
        recipient_binding_digest=state.recipient_binding_digest, delivery_outcome=outcome,
        delivery_evidence_digest=sha256(_json(["jireh:synthetic-notice:v1",
            _message_id(state.attempt_id), state.recipient_binding_digest, outcome.value, evidence])).hexdigest())


def _state(scope):
    _, original, actor, grant, key = _admit(**scope, role=Role.DIRECTOR)
    _, decoded, state = _history(original, scope["request_id"], key, Role.DIRECTOR, actor, grant)
    if state is None:
        _fail("delivery_request_unavailable")
    return original, actor, grant, key, decoded, state


@transaction.atomic
def _send_claim(scope, attempt_id):
    original, actor, grant, key, decoded, state = _state(scope)
    if state.attempt_id != attempt_id or state.delivery is not Delivery.PENDING:
        return
    current, withdrawn = _scope(original, scope["request_id"], key)
    if withdrawn or current != decoded[0][0].authority.scope:
        return
    contact = _recipient(original, scope["request_id"], actor, grant)
    if not compare_digest(_binding(key, scope["request_id"], contact), state.recipient_binding_digest):
        _outcome(scope, state, Delivery.FAILED, "recipient_changed_before_send")
        return
    subject, body = generic_notice()
    try:
        message = EmailMessage(subject, body, _SENDER, [contact["email"]],
            headers={"Message-ID": _message_id(attempt_id)}, connection=get_connection(backend=_BACKEND))
        count = message.send()
    except Exception:
        _retain_observation(state, contact["email"])
        _outcome(scope, state, Delivery.AMBIGUOUS, "synthetic_transport_exception")
        return
    _retain_observation(state, contact["email"])
    if count == 1:
        _outcome(scope, state, Delivery.SMTP_ACCEPTED, "synthetic_transport_accepted")
    else:
        _outcome(scope, state, Delivery.AMBIGUOUS, "synthetic_transport_unconfirmed")


@transaction.atomic
def claim_information_request_notice(*, action_id, expected_revision, **scope):
    original, actor, grant, key, decoded, _ = _state(scope)
    contact = _recipient(original, scope["request_id"], actor, grant)
    receipt = _write(**scope, action=Action.DELIVERY_ATTEMPT, action_id=action_id,
        expected_revision=expected_revision, delivery_attempt_id=action_id,
        recipient_binding_digest=_binding(key, scope["request_id"], contact))
    if not any(event.action_id == action_id for event, _, _ in decoded):
        # Commit the claim before any transport side effect. A process exit
        # after the claim leaves the attempt pending and suppresses resends.
        transaction.on_commit(lambda: _send_claim(scope, action_id), robust=True)
    return receipt


@transaction.atomic
def reconcile_information_request_notice(*, expected_revision, **scope):
    original, actor, grant, key, _, state = _state(scope)
    if state.revision != expected_revision or state.delivery not in (
            Delivery.PENDING, Delivery.AMBIGUOUS, Delivery.SMTP_ACCEPTED):
        _fail("delivery_reconciliation_unavailable")
    contact = _recipient(original, scope["request_id"], actor, grant)
    if not compare_digest(_binding(key, scope["request_id"], contact), state.recipient_binding_digest):
        _fail("delivery_recipient_changed")
    observed = _has_observation(state, contact["email"])
    if state.delivery is Delivery.PENDING:
        _outcome(scope, state, Delivery.AMBIGUOUS, "send_result_not_recorded")
        _, _, _, _, _, state = _state(scope)
    if observed:
        return _outcome(scope, state, Delivery.CONFIRMED, "matching_synthetic_mailbox_receipt")
    # Absence in a process-local mailbox proves neither loss nor delivery.
    # Keep the unresolved delivery state and its retry protection.
    return None
