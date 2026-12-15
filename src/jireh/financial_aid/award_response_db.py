"""Transactional storage for the existing authenticated E08 journal.

This private adapter is confined to the disposable acceptance profile. Its
caller must authenticate the actor and decision/audit, hold the school/year
and case locks, and own the encompassing transaction. No portal uses it yet.
It cannot write a financial award, fee, or settlement. Release/reversal stay
unavailable until the existing authorized zero-successor writer is integrated.
"""
from uuid import UUID

from .award_response_contract import Action, AwardResponseError, AwardScope, Event, Offer
from .award_response_journal import JournalRecord, MAX_EVENTS
from .award_response_interlock import verify_event_links
from .award_response_persistence import (
    OfferIdentity, StoredHead, StoredOffer, prepare_append, prepare_publication,
    read_persisted_response,
)

OFFER_TABLE = "financial_aid_syntheticawardresponseoffer"
HEAD_TABLE = "financial_aid_syntheticawardresponsehead"
EVENT_TABLE = "financial_aid_syntheticawardresponseevent"
DECISION_TABLE = "financial_aid_syntheticstudentaiddecision"


def _fail(code):
    raise AwardResponseError("award_response_db_" + code)


def _uuid(value):
    return value if type(value) is UUID else UUID(str(value))


def _id(value, lock):
    # Django PostgreSQL accepts native UUIDs; SQLite stores UUIDField as hex.
    return value if lock else value.hex


def _scope(cursor, identity, *, lock):
    if lock:
        cursor.execute(
            "SELECT a.school_id,a.academic_year_id,a.household_id,a.id,s.id,d.amount_cents,"
            "NOT EXISTS(SELECT 1 FROM financial_aid_syntheticstudentaiddecision n WHERE n.supersedes_id=d.id) "
            "FROM financial_aid_syntheticstudentaiddecision d "
            "JOIN financial_aid_syntheticfinalsubmission s ON s.id=d.submission_id "
            "JOIN financial_aid_aidapplication a ON a.id=s.application_id "
            "WHERE d.id=%s FOR UPDATE OF d", (_id(identity.decision_id, lock),))
    else:
        cursor.execute(
            "SELECT a.school_id,a.academic_year_id,a.household_id,a.id,s.id,d.amount_cents,"
            "NOT EXISTS(SELECT 1 FROM financial_aid_syntheticstudentaiddecision n WHERE n.supersedes_id=d.id) "
            "FROM financial_aid_syntheticstudentaiddecision d "
            "JOIN financial_aid_syntheticfinalsubmission s ON s.id=d.submission_id "
            "JOIN financial_aid_aidapplication a ON a.id=s.application_id "
            "WHERE d.id=%s", (_id(identity.decision_id, lock),))
    row = cursor.fetchone()
    if row is None or AwardScope(*map(_uuid, row[:5])) != identity.scope:
        _fail("decision_scope_mismatch")
    return row[5], row[6]


def _load(cursor, identity, *, lock):
    identity.validate()
    if lock:
        cursor.execute("SELECT id,offer_sha256,ciphertext FROM financial_aid_syntheticawardresponseoffer WHERE decision_id=%s FOR UPDATE", (_id(identity.decision_id, lock),))
    else:
        cursor.execute("SELECT id,offer_sha256,ciphertext FROM financial_aid_syntheticawardresponseoffer WHERE decision_id=%s", (_id(identity.decision_id, lock),))
    row = cursor.fetchone()
    if row is None:
        return None
    if _uuid(row[0]) != identity.offer_id:
        _fail("offer_conflict")
    stored = StoredOffer(identity, row[1], bytes(row[2]))
    if lock:
        cursor.execute("SELECT count,tail_sha256,authenticator FROM financial_aid_syntheticawardresponsehead WHERE offer_id=%s FOR UPDATE", (_id(identity.offer_id, lock),))
    else:
        cursor.execute("SELECT count,tail_sha256,authenticator FROM financial_aid_syntheticawardresponsehead WHERE offer_id=%s", (_id(identity.offer_id, lock),))
    head = cursor.fetchone()
    if head is None:
        _fail("head_missing")
    cursor.execute("SELECT revision,action_id,previous_sha256,ciphertext FROM financial_aid_syntheticawardresponseevent "
                   "WHERE offer_id=%s ORDER BY revision LIMIT %s", (_id(identity.offer_id, lock), MAX_EVENTS + 1))
    records = tuple(JournalRecord(row[0], _uuid(row[1]), row[2], bytes(row[3])) for row in cursor.fetchall())
    return stored, StoredHead(*head), records


def _apply(cursor, identity, plan, *, lock, successor_id=None):
    if plan.replayed:
        return
    if plan.offer_to_insert is not None:
        stored = plan.offer_to_insert
        cursor.execute("INSERT INTO financial_aid_syntheticawardresponseoffer (id,decision_id,offer_sha256,ciphertext) VALUES (%s,%s,%s,%s)",
                       (_id(identity.offer_id, lock), _id(identity.decision_id, lock), stored.offer_sha256, stored.ciphertext))
    record = plan.event_to_insert
    head = plan.replacement_head
    cursor.execute("INSERT INTO financial_aid_syntheticawardresponseevent (action_id,offer_id,revision,previous_sha256,ciphertext,successor_id) "
                   "VALUES (%s,%s,%s,%s,%s,%s)",
                   (_id(record.action_id, lock), _id(identity.offer_id, lock), record.revision, record.previous_sha256,
                    record.ciphertext, _id(successor_id, lock) if successor_id is not None else None))
    if plan.previous_head is None:
        cursor.execute("INSERT INTO financial_aid_syntheticawardresponsehead (offer_id,count,tail_sha256,authenticator) VALUES (%s,%s,%s,%s)",
                       (_id(identity.offer_id, lock), head.count, head.tail_sha256, head.authenticator))
    else:
        previous = plan.previous_head
        cursor.execute("UPDATE financial_aid_syntheticawardresponsehead SET count=%s,tail_sha256=%s,authenticator=%s "
                       "WHERE offer_id=%s AND count=%s AND tail_sha256=%s AND authenticator=%s",
                       (head.count, head.tail_sha256, head.authenticator, _id(identity.offer_id, lock),
                        previous.count, previous.tail_sha256, previous.authenticator))
        if cursor.rowcount != 1:
            _fail("head_changed")


def _record(cursor, *, offer, event, current_authority, current_decision, key, lock):
    if type(offer) is not Offer or type(event) is not Event:
        _fail("request_invalid")
    if event.action not in (Action.PUBLISH, Action.ACCEPT, Action.DECLINE):
        _fail("economic_writer_unavailable")
    offer.digest()
    identity = OfferIdentity(offer.decision.scope, offer.offer_id, offer.decision.decision_id)
    amount, current = _scope(cursor, identity, lock=lock)
    if amount != offer.decision.amount_cents or amount <= 0:
        _fail("decision_amount_mismatch")
    loaded = _load(cursor, identity, lock=lock)
    if loaded is None:
        plan = prepare_publication(offer=offer, event=event, current_authority=current_authority,
                                   current_decision=current_decision, key=key)
    else:
        stored, head, records = loaded
        saved = read_persisted_response(stored_offer=stored, trusted_head=head, records=records,
                                        expected_identity=identity, key=key)
        verify_event_links(cursor, identity, saved.readback.events, lock=lock)
        if saved.offer != offer:
            _fail("offer_conflict")
        plan = prepare_append(stored_offer=stored, trusted_head=head, records=records, expected_identity=identity,
                              event=event, current_authority=current_authority, current_decision=current_decision, key=key)
    if not plan.replayed and not current:
        _fail("decision_not_current")
    _apply(cursor, identity, plan, lock=lock)
    stored, head, records = _load(cursor, identity, lock=lock)
    saved = read_persisted_response(stored_offer=stored, trusted_head=head, records=records,
                                    expected_identity=identity, key=key)
    verify_event_links(cursor, identity, saved.readback.events, lock=lock)
    if saved.offer != offer or saved.readback.state != plan.state:
        _fail("write_readback_mismatch")
    return plan.state, plan.replayed


def _read(cursor, *, identity, key, lock):
    if type(identity) is not OfferIdentity:
        _fail("identity_invalid")
    identity.validate()
    amount, _ = _scope(cursor, identity, lock=lock)
    loaded = _load(cursor, identity, lock=lock)
    if loaded is None:
        _fail("offer_missing")
    stored, head, records = loaded
    result = read_persisted_response(stored_offer=stored, trusted_head=head, records=records,
                                     expected_identity=identity, key=key)
    verify_event_links(cursor, identity, result.readback.events, lock=lock)
    if amount != result.offer.decision.amount_cents or amount <= 0:
        _fail("decision_amount_mismatch")
    return result


def _disposable_transaction():
    from django.conf import settings
    from django.db import connection
    from jireh.runtime.customer_financial_policy import financial_profile_available, _disposable_database
    from jireh.runtime.restricted_admission import restricted_profile_requested

    if (restricted_profile_requested() or not connection.in_atomic_block
            or not _disposable_database() or not financial_profile_available()):
        _fail("runtime_unavailable")
    return connection, settings.JIREH_SYNTHETIC_QUESTIONNAIRE_KEY


def record_award_response(*, offer, event, current_authority, current_decision):
    """Save only in a preauthorized disposable transaction; nested rollback on error."""
    from django.db import transaction

    connection, key = _disposable_transaction()
    with transaction.atomic(), connection.cursor() as cursor:
        return _record(cursor, offer=offer, event=event, current_authority=current_authority,
                       current_decision=current_decision, key=key, lock=connection.vendor == "postgresql")


def read_award_response(*, identity):
    """Read a caller-authorized identity from the actual independent head."""
    from django.db import transaction

    connection, key = _disposable_transaction()
    with transaction.atomic(), connection.cursor() as cursor:
        return _read(cursor, identity=identity, key=key, lock=connection.vendor == "postgresql")
