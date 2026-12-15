"""Director-only restricted economic transition; one transaction, existing ledger."""
from datetime import UTC
from hashlib import sha256

from django.db import transaction

from .award_response_contract import Authority, Role
from .award_response_economics import _DjangoLedger, _economic_transition, _fail
from .award_response_restricted import _authorized_scope, _decode_receipt, _receipt_components
from .submitted_aid import _key, _reason


class _RestrictedJournal:
    def __init__(self, client, args, identity, key, action, offer_sha256):
        self.client, self.args, self.identity, self.key = client, args, identity, key
        self.action, self.offer_sha256 = action, offer_sha256
        self.links = ()
        self.events = ()

    def load(self):
        values = self.client.award_response_read(**self.args)
        if values is None:
            return None
        result = _decode_receipt(self.identity, values, self.key)
        stored, head, records, self.links = _receipt_components(self.identity, values)
        self.events = result.readback.events
        return stored, head, records

    def action_exists(self, action_id):
        # The globally unique action column and the SQL append reject any
        # collision outside this offer without exposing another case's data.
        return any(event.action_id == action_id for event in self.events)

    def verify_links(self, events):
        expected = tuple(event.release.decision.decision_id if event.release else None for event in events)
        if self.links != expected:
            _fail("restricted_link_mismatch")

    def apply(self, plan, successor_id):
        row, head, previous = plan.event_to_insert, plan.replacement_head, plan.previous_head
        result = self.client.award_response_economic_append(**self.args,
            action_id=row.action_id, successor_id=successor_id, action=self.action.value,
            revision=row.revision, offer_sha256=self.offer_sha256, previous_sha256=row.previous_sha256,
            event_ciphertext=row.ciphertext, previous_authenticator=previous.authenticator,
            tail_sha256=head.tail_sha256, authenticator=head.authenticator)
        if result != row.action_id:
            _fail("restricted_write_identity")


@transaction.atomic
def record_restricted_director_economic_response(*, user, identity, action_id, action, revision,
                                                 offer_sha256, confirmed, reason):
    """Reconcile an authorized release/reversal with an exact audited zero successor."""
    from .award_response_contract import Action
    from .models import SyntheticStudentAidDecision

    if type(action) is not Action or action not in (Action.RELEASE, Action.REVERSE):
        _fail("restricted_action")
    client, args, actor, grant = _authorized_scope(user, identity, Role.DIRECTOR)
    _reason(reason)
    key = _key()
    epoch = sha256(grant.updated_at.astimezone(UTC).isoformat(timespec="microseconds").encode("ascii")).hexdigest()
    authority = Authority(identity.scope, Role.DIRECTOR, actor.pk, grant.pk, epoch)
    ledger = _DjangoLedger(user=actor, scope=identity.scope, key=key)
    prior = ledger.receipt(identity.decision_id).decision
    current = not SyntheticStudentAidDecision.objects.filter(supersedes_id=identity.decision_id).exists()
    journal = _RestrictedJournal(client, args, identity, key, action, offer_sha256)
    return _economic_transition(identity=identity, action_id=action_id, action=action, revision=revision,
        authority=authority, offer_sha256=offer_sha256, confirmed=confirmed, reason=reason, key=key,
        ledger=ledger, journal=journal, amount=prior.amount_cents, current=current)
