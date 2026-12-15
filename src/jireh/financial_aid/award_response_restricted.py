"""Scoped read of existing encrypted offers under the restricted customer role.

No disposable fallback, direct journal table access, financial mutation or route
activation. The caller must enforce the existing signed portal session.
"""
from uuid import UUID

from django.db import transaction
from django.http import Http404

from jireh.runtime.customer_financial_policy import financial_profile_available

from .award_response_contract import AwardResponseError, Role
from .award_response_journal import JournalRecord, MAX_EVENTS
from .award_response_persistence import OfferIdentity, StoredHead, StoredOffer, read_persisted_response
from .submitted_aid import _actor, _case, _key, _not_family
from .submitted_aid_policy import PERMISSIONS
from .synthetic_amendments import _family
from .synthetic_final_submission import _restricted_client


def _receipt_components(identity, values):
    if values is None:
        raise Http404()
    try:
        if set(values) != {"amount_cents", "offer_sha256", "ciphertext", "count",
                           "tail_sha256", "authenticator", "events"}:
            raise ValueError()
        events = values["events"]
        if type(events) is not list or not 1 <= len(events) <= MAX_EVENTS:
            raise ValueError()
        if any(set(row) != {"revision", "action_id", "previous_sha256", "ciphertext", "successor_id"}
               for row in events):
            raise ValueError()
        stored = StoredOffer(identity, values["offer_sha256"], bytes.fromhex(values["ciphertext"]))
        head = StoredHead(values["count"], values["tail_sha256"], values["authenticator"])
        records = tuple(JournalRecord(row["revision"], UUID(row["action_id"]),
            row["previous_sha256"], bytes.fromhex(row["ciphertext"])) for row in events)
        links = tuple(UUID(row["successor_id"]) if row["successor_id"] is not None else None for row in events)
        return stored, head, records, links
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise AwardResponseError("award_response_restricted_integrity") from None


def _decode_receipt(identity, values, key):
    stored, head, records, links = _receipt_components(identity, values)
    result = read_persisted_response(stored_offer=stored, trusted_head=head, records=records,
                                     expected_identity=identity, key=key)
    expected = tuple(event.release.decision.decision_id if event.release else None
                     for event in result.readback.events)
    if (type(values["amount_cents"]) is not int
            or values["amount_cents"] != result.offer.decision.amount_cents or links != expected):
        raise AwardResponseError("award_response_restricted_integrity")
    return result


def _authorized_scope(user, identity, role):
    """Resolve current authority inside the caller-owned transaction."""
    if type(identity) is not OfferIdentity or type(role) is not Role:
        raise Http404()
    identity.validate()
    client = _restricted_client()
    if client is None or not financial_profile_available():
        raise Http404()
    scope = identity.scope
    if role is Role.DIRECTOR:
        _, actor, grant = _actor(user, scope.school_id, PERMISSIONS["decide"])
        app, original = _case(scope.school_id, scope.academic_year_id, scope.application_id)
        _not_family(actor, original)
    else:
        app, grant, original = _family(dict(user=user, school_id=scope.school_id,
            household_id=scope.household_id, academic_year_id=scope.academic_year_id))
        actor = grant.user
    if (app.pk != scope.application_id or app.household_id != scope.household_id
            or original.pk != scope.submission_id):
        raise Http404()
    args = dict(actor_id=actor.pk, submission_id=original.pk,
        grant_id=grant.pk, epoch=grant.updated_at, role=role.value, school_id=scope.school_id,
        academic_year_id=scope.academic_year_id, household_id=scope.household_id,
        application_id=app.pk, offer_id=identity.offer_id, decision_id=identity.decision_id)
    return client, args, actor, grant


@transaction.atomic
def read_restricted_award_response(*, user, identity, role):
    """Read one published offer/history using a current actor and grant."""
    client, args, _, _ = _authorized_scope(user, identity, role)
    return _decode_receipt(identity, client.award_response_read(**args), _key())
