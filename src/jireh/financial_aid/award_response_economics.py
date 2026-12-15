"""Disposable E08 economic transition using the existing authorized award ledger.

No route or restricted-runtime grant is enabled here. PostgreSQL interlock
acceptance is required before E08 can be accepted.
"""
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256

from .award_response_contract import (
    Action, Authority, AwardResponseError, DecisionEvidence, Event,
    ReleaseEvidence, Role, Status, _digest, _integer, _uuid,
)
from .award_response_db import _apply, _disposable_transaction, _id, _load, _scope
from .award_response_interlock import permit_exact_zero, verify_event_links
from .award_response_persistence import OfferIdentity, prepare_append, read_persisted_response


def _fail(code):
    raise AwardResponseError("award_response_economics_" + code)


@dataclass(frozen=True, slots=True, repr=False)
class _LedgerReceipt:
    decision: DecisionEvidence
    reason: str
    allocated_cents: int
    released: bool


def _receipt(ledger, decision_id):
    row = ledger.receipt(decision_id)
    if type(row) is not _LedgerReceipt or type(row.decision) is not DecisionEvidence:
        _fail("ledger_evidence_invalid")
    row.decision.validate()
    _integer(row.allocated_cents)
    if row.decision.decision_id != decision_id or type(row.released) is not bool or type(row.reason) is not str:
        _fail("ledger_evidence_invalid")
    return row


def _inventory(ledger):
    rows = ledger.inventory()
    if type(rows) is not dict:
        _fail("allocation_inventory_invalid")
    for identity, amount in rows.items():
        _uuid(identity)
        _integer(amount)
    _integer(sum(rows.values()))
    return rows


class _CursorJournal:
    def __init__(self, cursor, lock, identity):
        self.cursor, self.lock, self.identity = cursor, lock, identity

    def load(self):
        return _load(self.cursor, self.identity, lock=self.lock)

    def action_exists(self, action_id):
        self.cursor.execute("SELECT 1 FROM financial_aid_syntheticawardresponseevent WHERE action_id=%s",
                            (_id(action_id, self.lock),))
        return self.cursor.fetchone() is not None

    def verify_links(self, events):
        verify_event_links(self.cursor, self.identity, events, lock=self.lock)

    def apply(self, plan, successor_id):
        _apply(self.cursor, self.identity, plan, lock=self.lock, successor_id=successor_id)


def _transition(cursor, *, identity, action_id, action, revision, authority, offer_sha256,
                confirmed, reason, key, lock, ledger):
    amount, current = _scope(cursor, identity, lock=lock)
    return _economic_transition(identity=identity, action_id=action_id, action=action, revision=revision,
        authority=authority, offer_sha256=offer_sha256, confirmed=confirmed, reason=reason, key=key,
        ledger=ledger, journal=_CursorJournal(cursor, lock, identity), amount=amount, current=current)


def _economic_transition(*, identity, action_id, action, revision, authority, offer_sha256,
                         confirmed, reason, key, ledger, journal, amount, current):
    """Shared economic core; caller owns one transaction and current school/actor locks."""
    if type(identity) is not OfferIdentity or type(authority) is not Authority:
        _fail("authority_invalid")
    identity.validate()
    authority.validate()
    _uuid(action_id)
    _integer(revision, 1)
    _digest(offer_sha256)
    if (type(action) is not Action or action not in (Action.RELEASE, Action.REVERSE)
            or authority.role is not Role.DIRECTOR or authority.scope != identity.scope
            or confirmed is not True or type(reason) is not str or not reason.strip()):
        _fail("request_invalid")
    loaded = journal.load()
    if loaded is None:
        _fail("offer_missing")
    stored, head, records = loaded
    saved = read_persisted_response(stored_offer=stored, trusted_head=head, records=records,
                                    expected_identity=identity, key=key)
    offer, history = saved.offer, saved.readback.events
    journal.verify_links(history)
    prior = _receipt(ledger, identity.decision_id)
    if (offer.digest() != offer_sha256 or prior.decision != offer.decision
            or prior.released or amount != offer.decision.amount_cents):
        _fail("offer_changed")
    replay = next((event for event in history if event.action_id == action_id), None)
    if replay is not None:
        event = Event(action_id, revision, action, authority, offer_sha256, confirmed, replay.release)
        if replay != event or type(event.release) is not ReleaseEvidence:
            _fail("action_conflict")
        successor = _receipt(ledger, event.release.decision.decision_id)
        if (successor.decision != event.release.decision or successor.reason != reason or not successor.released
                or successor.allocated_cents != event.release.allocated_after_cents):
            _fail("retry_evidence_mismatch")
        plan = prepare_append(stored_offer=stored, trusted_head=head, records=records, expected_identity=identity,
            event=event, current_authority=authority, current_decision=successor.decision, key=key)
        if not plan.replayed:
            _fail("retry_mismatch")
        return plan.state, True
    state = saved.readback.state
    permitted = (action is Action.RELEASE and state.status is Status.DECLINED and state.release_required
                 or action is Action.REVERSE and state.status in (Status.OFFERED, Status.ACCEPTED))
    if not current or not permitted or revision != head.count + 1:
        _fail("transition_invalid")
    if journal.action_exists(action_id) or ledger.action_exists(action_id):
        _fail("action_conflict")
    before = _inventory(ledger)
    if before.get(identity.decision_id) != amount:
        _fail("allocation_inventory_mismatch")
    successor = _receipt(ledger, ledger.write_zero(offer, action_id, reason))
    after = _inventory(ledger)
    expected = before.copy()
    del expected[identity.decision_id]
    if successor.decision.decision_id in expected:
        _fail("allocation_inventory_mismatch")
    expected[successor.decision.decision_id] = 0
    if (after != expected or not successor.released or successor.reason != reason
            or successor.allocated_cents != sum(after.values())):
        _fail("allocation_inventory_mismatch")
    event = Event(action_id, revision, action, authority, offer_sha256, confirmed,
                  ReleaseEvidence(successor.decision, sum(before.values()), sum(after.values())))
    plan = prepare_append(stored_offer=stored, trusted_head=head, records=records, expected_identity=identity,
        event=event, current_authority=authority, current_decision=successor.decision, key=key)
    if plan.replayed:
        _fail("unexpected_retry")
    journal.apply(plan, successor.decision.decision_id)
    saved = read_persisted_response(stored_offer=stored, trusted_head=plan.replacement_head,
        records=records + (plan.event_to_insert,), expected_identity=identity, key=key)
    persisted = journal.load()
    if persisted != (stored, plan.replacement_head, records + (plan.event_to_insert,)) or saved.readback.events != history + (event,):
        _fail("write_readback_mismatch")
    journal.verify_links(saved.readback.events)
    return plan.state, False


class _DjangoLedger:
    """Fixed adapter to the existing submitted-aid writer; never supplied by a browser."""
    def __init__(self, *, user, scope, key):
        self.user, self.scope, self.key = user, scope, key

    def receipt(self, decision_id):
        from .models import SyntheticStudentAidDecision
        from .submitted_aid import _assessment_evidence, _read_reason
        from .submitted_aid_policy import canonical

        scope = self.scope
        row = SyntheticStudentAidDecision.objects.select_related(
            "submission__application", "assessment", "supersedes", "audit").filter(
            pk=decision_id, submission_id=scope.submission_id,
            submission__application_id=scope.application_id,
            submission__application__school_id=scope.school_id,
            submission__application__academic_year_id=scope.academic_year_id,
            submission__application__household_id=scope.household_id).first()
        if row is None or not hasattr(row, "audit"):
            _fail("ledger_evidence_missing")
        audit = row.audit
        assessment = row.assessment
        _assessment_evidence(assessment, self.key)
        previous = row.supersedes.amount_cents if row.supersedes_id else 0
        expected = dict(schema="synthetic-student-aid-decision-audit-v1", submission_id=str(row.submission_id),
            assessment_id=str(row.assessment_id), policy_id=str(assessment.policy_id), selection_id=str(row.selection_id),
            bucket=row.bucket, revision=row.revision, supersedes_id=str(row.supersedes_id) if row.supersedes_id else None,
            source_version=assessment.source_version, previous_amount_cents=previous, amount_cents=row.amount_cents)
        data = audit.metadata
        if (assessment.submission_id != row.submission_id or audit.actor_user_id != row.actor_user_id
                or audit.action_id != row.action_id or type(data) is not dict
                or any(data.get(k) != v for k, v in expected.items())
                or type(data.get("release")) is not bool):
            _fail("ledger_audit_mismatch")
        allocated = data.get("school_allocated_cents")
        _integer(allocated)
        evidence = DecisionEvidence(scope, row.pk, row.action_id, row.assessment_id, assessment.policy_id,
            row.selection_id, row.bucket, assessment.source_version, row.revision, row.supersedes_id, previous,
            row.amount_cents, row.actor_user_id, row.actor_grant_id, sha256(canonical([str(audit.pk), data])).hexdigest())
        return _LedgerReceipt(evidence, _read_reason(row, self.key), allocated, data["release"])

    def inventory(self):
        from .submitted_aid import _latest, _require_audits

        scope = self.scope
        _require_audits(scope.school_id, scope.academic_year_id)
        return {row.pk: row.amount_cents for row in _latest(scope.school_id, scope.academic_year_id)}

    def action_exists(self, action_id):
        from .models import SyntheticStudentAidDecision

        return SyntheticStudentAidDecision.objects.filter(action_id=action_id).exists()

    def write_zero(self, offer, action_id, reason):
        from .submitted_aid import record_student_bucket_decision

        prior, scope = offer.decision, self.scope
        with permit_exact_zero(prior, action_id, self.user.pk):
            return record_student_bucket_decision(user=self.user, school_id=scope.school_id,
                academic_year_id=scope.academic_year_id, application_id=scope.application_id,
                action_id=action_id, assessment_id=prior.assessment_id, selection_id=prior.selection_id,
                bucket=prior.bucket, expected_revision=prior.revision, amount_cents=0, reason=reason, key=self.key).pk


def record_director_economic_response(*, user, identity, action_id, action, revision, offer_sha256, confirmed, reason):
    """Release/reverse only through the authorized existing ledger in one atomic transaction."""
    from django.db import transaction
    from .submitted_aid import _actor, _case, _enabled, _not_family, _reason
    from .submitted_aid_policy import PERMISSIONS

    if type(identity) is not OfferIdentity:
        _fail("identity_invalid")
    identity.validate()
    scope = identity.scope
    with transaction.atomic():
        connection, key = _disposable_transaction()
        _enabled()
        _, actor, grant = _actor(user, scope.school_id, PERMISSIONS["decide"])
        app, original = _case(scope.school_id, scope.academic_year_id, scope.application_id)
        _not_family(actor, original)
        if app.household_id != scope.household_id or original.pk != scope.submission_id:
            _fail("scope_mismatch")
        _reason(reason)
        epoch = sha256(grant.updated_at.astimezone(UTC).isoformat(timespec="microseconds").encode("ascii")).hexdigest()
        authority = Authority(scope, Role.DIRECTOR, actor.pk, grant.pk, epoch)
        with connection.cursor() as cursor:
            return _transition(cursor, identity=identity, action_id=action_id, action=action, revision=revision,
                authority=authority, offer_sha256=offer_sha256, confirmed=confirmed, reason=reason, key=key,
                lock=connection.vendor == "postgresql", ledger=_DjangoLedger(user=actor, scope=scope, key=key))
