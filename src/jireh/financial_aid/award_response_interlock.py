"""Bind published award supersession to its exact encrypted economic event."""
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from .award_response_contract import AwardResponseError


_allowed_zero = ContextVar("jireh_award_response_exact_zero", default=None)


@contextmanager
def permit_exact_zero(prior, action_id, actor_id):
    """Private synchronous scope for the existing authorized economic writer."""
    if _allowed_zero.get() is not None:
        raise AwardResponseError("award_response_interlock_nested")
    identity = (prior.decision_id, action_id, actor_id, prior.assessment_id,
                prior.selection_id, prior.bucket, prior.revision + 1, 0)
    token = _allowed_zero.set(identity)
    try:
        yield
    finally:
        _allowed_zero.reset(token)


def check_successor(row, prior, *, published):
    if published and _allowed_zero.get() != (
            prior.pk, row.action_id, row.actor_user_id, row.assessment_id,
            row.selection_id, row.bucket, row.revision, row.amount_cents):
        raise AwardResponseError("award_response_interlock_published_offer")


def require_disposable_successor(row, prior):
    """The restricted PostgreSQL path is enforced by the database trigger."""
    from jireh.runtime.customer_financial_policy import _disposable_database
    from jireh.runtime.restricted_admission import restricted_profile_requested
    from .award_response_db_models import SyntheticAwardResponseOffer

    from .submitted_aid_policy import fail

    if prior is not None and not restricted_profile_requested() and _disposable_database():
        try:
            check_successor(row, prior, published=SyntheticAwardResponseOffer.objects.filter(decision_id=prior.pk).exists())
        except AwardResponseError:
            fail("published_offer_requires_response")


def verify_event_links(cursor, identity, events, *, lock):
    """Compare relational pointers to the independently authenticated history."""
    from .award_response_db import _id
    from .award_response_journal import MAX_EVENTS

    cursor.execute("SELECT action_id,successor_id FROM financial_aid_syntheticawardresponseevent WHERE offer_id=%s ORDER BY revision LIMIT %s",
                   (_id(identity.offer_id, lock), MAX_EVENTS + 1))
    actual = tuple((UUID(str(action)), UUID(str(successor)) if successor is not None else None)
                   for action, successor in cursor.fetchall())
    expected = tuple((event.action_id, event.release.decision.decision_id if event.release else None)
                     for event in events)
    if actual != expected:
        raise AwardResponseError("award_response_interlock_link_mismatch")
