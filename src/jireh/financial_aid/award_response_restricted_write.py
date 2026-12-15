"""Restricted non-economic E08 publication and family response.

The signed portal caller must authenticate its session and bind explicit
confirmation. This module derives evidence and authority from the live case;
it never accepts a prepared encrypted envelope from a browser. Economic
release/reversal are deliberately not exposed here.
"""
from datetime import UTC
from hashlib import sha256

from django.db import transaction

from .award_response_contract import Action, Authority, AwardResponseError, Event, Offer, Role
from .award_response_economics import _DjangoLedger
from .award_response_persistence import prepare_append, prepare_publication
from .award_response_restricted import _authorized_scope, _decode_receipt, _receipt_components
from .submitted_aid import _key


def _record(*, user, identity, action_id, action, revision, confirmed, notice_sha256=None, offer_sha256=None):
    if type(action) is not Action or action not in (Action.PUBLISH, Action.ACCEPT, Action.DECLINE):
        raise AwardResponseError("award_response_restricted_action")
    role = Role.DIRECTOR if action is Action.PUBLISH else Role.FAMILY
    if type(revision) is not int or revision != (1 if role is Role.DIRECTOR else 2) or confirmed is not True:
        raise AwardResponseError("award_response_restricted_confirmation")
    client, args, actor, grant = _authorized_scope(user, identity, role)
    values = client.award_response_read(**args)
    key = _key()
    decision = _DjangoLedger(user=actor, scope=identity.scope, key=key).receipt(identity.decision_id).decision
    saved = _decode_receipt(identity, values, key) if values is not None else None
    if role is Role.DIRECTOR:
        offer = Offer(identity.offer_id, decision, notice_sha256)
        digest = offer.digest()
    else:
        if saved is None:
            raise AwardResponseError("award_response_restricted_offer_missing")
        offer, digest = saved.offer, offer_sha256
    if offer.decision != decision or (saved is not None and saved.offer != offer):
        raise AwardResponseError("award_response_restricted_decision_changed")
    epoch = sha256(grant.updated_at.astimezone(UTC).isoformat(timespec="microseconds").encode("ascii")).hexdigest()
    authority = Authority(identity.scope, role, actor.pk, grant.pk, epoch)
    event = Event(action_id, revision, action, authority, digest, confirmed)
    if saved is None:
        plan = prepare_publication(offer=offer, event=event, current_authority=authority,
                                   current_decision=decision, key=key)
        history = ()
    else:
        stored, head, records, _ = _receipt_components(identity, values)
        history = saved.readback.events
        plan = prepare_append(stored_offer=stored, trusted_head=head, records=records,
            expected_identity=identity, event=event, current_authority=authority, current_decision=decision, key=key)
    if plan.replayed:
        return plan.state, True
    record, replacement = plan.event_to_insert, plan.replacement_head
    inserted = client.award_response_append(**args, source_version=decision.source_version,
        action_id=record.action_id, action=action.value, revision=record.revision, amount_cents=decision.amount_cents,
        offer_sha256=offer.digest(), offer_ciphertext=plan.offer_to_insert.ciphertext if plan.offer_to_insert else None,
        previous_sha256=record.previous_sha256, event_ciphertext=record.ciphertext,
        previous_authenticator=plan.previous_head.authenticator if plan.previous_head else None,
        tail_sha256=replacement.tail_sha256, authenticator=replacement.authenticator)
    persisted = _decode_receipt(identity, client.award_response_read(**args), key)
    if (inserted != event.action_id or persisted.offer != offer
            or persisted.readback.events != history + (event,) or persisted.readback.state != plan.state):
        raise AwardResponseError("award_response_restricted_write_readback")
    return plan.state, False


@transaction.atomic
def publish_restricted_award(*, user, identity, action_id, notice_sha256, confirmed):
    """Publish the exact current positive approved decision under director authority."""
    return _record(user=user, identity=identity, action_id=action_id, action=Action.PUBLISH,
                   revision=1, confirmed=confirmed, notice_sha256=notice_sha256)


@transaction.atomic
def respond_restricted_award(*, user, identity, action_id, action, revision, offer_sha256, confirmed):
    """Accept or decline without changing the financial reservation or fee."""
    if type(action) is not Action or action not in (Action.ACCEPT, Action.DECLINE):
        raise AwardResponseError("award_response_restricted_action")
    return _record(user=user, identity=identity, action_id=action_id, action=action,
                   revision=revision, confirmed=confirmed, offer_sha256=offer_sha256)
