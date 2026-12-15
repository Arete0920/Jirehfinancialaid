"""Typed calls to reviewed PostgreSQL transitions on the caller's transaction.

These wrappers do not replace service authorization, full_clean(), AES-GCM
authentication, calculation, idempotency or the outer transaction.atomic.
They never open another connection, change roles, commit, or fall back to ORM
writes. The restricted admission integration remains a separate required gate.
"""
from datetime import datetime
import json
import re
from uuid import UUID

from django.db import DatabaseError, connection
from psycopg import sql

from .restricted_admission import restricted_profile_configured
from .restricted_transition_contract import CORE_OPERATIONS, SUBMITTED_AID_OPERATIONS


class RestrictedTransitionUnavailable(DatabaseError):
    """Invalid transition context or contract; contains no submitted payload."""


_OPERATIONS = {operation.name.removeprefix("jireh_restricted_").removesuffix("_v1"): operation
               for operation in (*CORE_OPERATIONS, *SUBMITTED_AID_OPERATIONS)}
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_OPAQUE_PROOF = re.compile(r"[A-Za-z0-9_-]{64}\Z")


def _require(condition):
    if not condition:
        raise RestrictedTransitionUnavailable("Restricted transition unavailable")


def _execute(name, values):
    _require(restricted_profile_configured("customer"))
    _require(connection.vendor == "postgresql" and connection.alias == "default"
             and connection.in_atomic_block is True)
    operation = _OPERATIONS[name]
    _require(len(values) == len(operation.argument_types))
    nullable = {("submit", 9), ("amend_propose", 6), ("private_contributor_collect_read", 10),
                ("information_request_append_evidence", 13),
                ("information_request_append_evidence", 14), ("information_request_append_evidence", 15),
                ("award_response_append", 17), ("award_response_append", 20)}
    zero_revisions = {("need_decide", 3), ("policy_publish", 6), ("plan_publish", 4), ("question_publish", 5), ("student_decide", 7),
                      ("private_contributor_collect_append", 12), ("geographic_student_decide", 7)}
    encoded = list(values)
    for index, (value, kind) in enumerate(zip(values, operation.argument_types)):
        if value is None:
            _require((name, index) in nullable)
        elif kind == "uuid":
            _require(type(value) is UUID and value.int != 0)
        elif kind == "integer":
            _require(type(value) is int and (0 if (name, index) in zero_revisions else 1) <= value < 2**31)
        elif kind == "bigint":
            _require(type(value) is int and 0 <= value < 2**63)
        elif kind == "timestamp with time zone":
            _require(type(value) is datetime and value.utcoffset() is not None)
        elif kind == "bytea":
            maximum = 262172 if name in ("assessment_append", "geographic_assessment_append", "director_session_append") else (
                65564 if (name, index) in (("submit", 10), ("amend_propose", 9), ("information_request_append", 12),
                                  ("information_request_append_evidence", 12)) else (
                    32796 if (name, index) in (("amend_propose", 8), ("tax_review_append", 7),
                                                ("private_contributor_collect_append", 13)) else 16412))
            _require(type(value) is bytes and 29 <= len(value) <= maximum)
        elif kind == "text":
            if name == "redeem_household":
                _require(type(value) is str and _OPAQUE_PROOF.fullmatch(value) is not None)
            elif name == "amend_decide":
                _require(type(value) is str and value in ("APPROVED", "REJECTED"))
            elif name == "lock_authority":
                _require(type(value) is str and value in ("NEED_DECISION", "AMENDMENT_REVIEW",
                    "CONFIGURE_POLICY", "ASSESS_SUBMITTED", "DECIDE_STUDENT", "CONTRIBUTOR_REVIEW",
                    "PRIVATE_CONTRIBUTOR_REVIEW"))
            elif name == "contributor_decide":
                _require(type(value) is str and value in ("alternate_evidence_accepted", "contributor_exception_approved"))
            elif name in ("award_response_read", "award_response_append", "award_response_economic_append") and index == 4:
                _require(type(value) is str and value in ("DIRECTOR", "FAMILY"))
            elif name == "award_response_economic_append" and index == 13:
                _require(type(value) is str and value in ("RELEASE", "REVERSE"))
            elif name == "award_response_append" and index == 13:
                _require(type(value) is str and value in ("PUBLISH", "ACCEPT", "DECLINE"))
            elif name.startswith("information_request_") and index == 5:
                _require(type(value) is str and value in ("DIRECTOR", "FAMILY"))
            elif name == "information_request_read" and index == 6:
                _require(type(value) is str and value in ("list", "history"))
            elif name in ("information_request_append", "information_request_append_evidence") and index == 9:
                _require(type(value) is str and value in (
                    "DRAFT", "PUBLISH", "RESPOND", "RESUME", "DELIVERY_ATTEMPT", "DELIVERY_OUTCOME"))
            elif name == "information_request_append_evidence" and index == 15:
                _require(type(value) is str and value in (
                    "SMTP_ACCEPTED", "AMBIGUOUS", "FAILED", "CONFIRMED", "BOUNCED"))
            elif name == "director_session_read":
                _require(type(value) is str and value in ("head", "action", "event", "staged", "sessions"))
            elif name == "director_session_append":
                _require(type(value) is str and value in (
                    "CONFIGURED", "BUCKETS_SAVED", "AWARDS_STAGED", "PREVIEWED", "COMMITTED", "VERIFIED"))
            elif name == "policy_publish":
                _require(type(value) is str and _VERSION.fullmatch(value) is not None)
            elif name in ("student_decide", "geographic_student_decide") and index == 6:
                _require(type(value) is str and value in ("need", "mission", "marketing", "merit", "hardship"))
            elif name in ("private_contributor_collect_read", "private_contributor_collect_append") and index == 8:
                _require(type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is not None)
            elif name == "private_contributor_reconciliation_append" and index == 8:
                _require(type(value) is str and value in ("INCLUDED", "NEEDS_CORRECTION"))
            elif name == "private_contributor_review_append" and index == 6:
                _require(type(value) is str and value in ("VERIFIED", "NEEDS_CORRECTION"))
            else:
                _require(type(value) is str and _DIGEST.fullmatch(value) is not None)
        elif kind == "jsonb":
            _require(type(value) is dict)
            try:
                encoded[index] = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                encoded[index].encode("utf-8")
            except (TypeError, ValueError, UnicodeError, RecursionError):
                raise RestrictedTransitionUnavailable("Restricted transition unavailable") from None
        else:
            _require(False)
    placeholders = sql.SQL(", ").join(
        sql.SQL("%s::{}").format(sql.SQL(kind)) for kind in operation.argument_types)
    # The function identifier and casts come only from the fixed code contract.
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("SELECT {}({})").format(
            sql.Identifier("public", operation.name), placeholders), tuple(encoded))
        result = cursor.fetchone()
    _require(type(result) is tuple and len(result) == 1)
    if operation.result_type == "jsonb":
        value = result[0]
        if type(value) is str:  # Django's PostgreSQL driver may return raw JSON text.
            try:
                value = json.loads(value)
            except (TypeError, ValueError, RecursionError):
                raise RestrictedTransitionUnavailable("Restricted transition unavailable") from None
        _require(type(value) is dict and set(value) == {"receipt"}
                 and (value["receipt"] is None or type(value["receipt"]) is dict))
        return value["receipt"]
    _require(type(result[0]) is (UUID if operation.result_type == "uuid" else bool))
    if operation.result_type == "uuid":
        _require(result[0].int != 0)
    return result[0]


def redeem_household(*, actor_id, school_id, household_id, invitation_token, mailbox_token):
    return _execute("redeem_household", (actor_id, school_id, household_id, invitation_token, mailbox_token))


def private_contributor_hold(*, actor_id, application_id):
    return _execute("private_contributor_hold", (actor_id, application_id))


def private_contributor_collect_read(*, actor_id, application_id, grant_id, member_id, questionnaire_revision,
                                     grant_sha256, policy_sha256, reporting_year, balance_date, expires_at, action_id):
    return _execute("private_contributor_collect_read", (actor_id, application_id, grant_id, member_id,
        questionnaire_revision, grant_sha256, policy_sha256, reporting_year, balance_date, expires_at, action_id))


def private_contributor_collect_append(*, actor_id, application_id, grant_id, member_id, questionnaire_revision,
                                       grant_sha256, policy_sha256, reporting_year, balance_date, expires_at,
                                       action_id, evidence_id, expected_revision, ciphertext):
    return _execute("private_contributor_collect_append", (actor_id, application_id, grant_id, member_id,
        questionnaire_revision, grant_sha256, policy_sha256, reporting_year, balance_date, expires_at,
        action_id, evidence_id, expected_revision, ciphertext))


def private_contributor_reconciliation_read(*, actor_id, application_id, basis_sha256):
    return _execute("private_contributor_reconciliation_read", (actor_id, application_id, basis_sha256))


def private_contributor_reconciliation_append(*, actor_id, application_id, decision_id, action_id, basis,
                                              basis_sha256, registry_sha256, expires_at, outcome):
    return _execute("private_contributor_reconciliation_append", (actor_id, application_id, decision_id, action_id,
        basis, basis_sha256, registry_sha256, expires_at, outcome))


def private_contributor_reconciliation_current(*, actor_id, application_id, registry_sha256):
    return _execute("private_contributor_reconciliation_current", (actor_id, application_id, registry_sha256))


def private_contributor_review_list(*, actor_id, application_id):
    return _execute("private_contributor_review_list", (actor_id, application_id))


def private_contributor_review_read(*, actor_id, application_id, evidence_id):
    return _execute("private_contributor_review_read", (actor_id, application_id, evidence_id))


def private_contributor_review_append(*, actor_id, application_id, evidence_id, review_id, action_id,
                                      evidence_digest, outcome):
    return _execute("private_contributor_review_append", (actor_id, application_id, evidence_id,
        review_id, action_id, evidence_digest, outcome))


def tax_review_read(*, actor_id, submission_id, policy_id, confirmation_digest):
    return _execute("tax_review_read", (actor_id, submission_id, policy_id, confirmation_digest))


def tax_review_append(*, review_id, action_id, actor_id, submission_id, policy_id,
                      confirmation_digest, reviewed_at, review_ciphertext):
    return _execute("tax_review_append", (review_id, action_id, actor_id, submission_id, policy_id,
        confirmation_digest, reviewed_at, review_ciphertext))


def residence_review_read(*, actor_id, submission_id, source_version):
    return _execute("residence_review_read", (actor_id, submission_id, source_version))


def residence_review_append(*, review_id, action_id, actor_id, submission_id, source_version,
                            document_id, source_digest, evidence_authenticator):
    return _execute("residence_review_append", (review_id, action_id, actor_id, submission_id,
        source_version, document_id, source_digest, evidence_authenticator))


def submit(*, snapshot_id, action_id, actor_id, application_id, consent_id, settlement_id,
           questionnaire_id, questionnaire_revision, review_digest, plan_id, evidence_ciphertext):
    return _execute("submit", (snapshot_id, action_id, actor_id, application_id, consent_id,
        settlement_id, questionnaire_id, questionnaire_revision, review_digest, plan_id, evidence_ciphertext))


def amend_collect(*, receipt_id, action_id, submission_id, actor_id, grant_id, expected_grant_epoch):
    return _execute("amend_collect", (receipt_id, action_id, submission_id, actor_id, grant_id, expected_grant_epoch))


def amend_propose(*, proposal_id, action_id, submission_id, actor_id, collection_id,
                  expected_base_version, expected_base_decision_id, review_digest,
                  answers_ciphertext, evidence_ciphertext):
    return _execute("amend_propose", (proposal_id, action_id, submission_id, actor_id, collection_id,
        expected_base_version, expected_base_decision_id, review_digest, answers_ciphertext, evidence_ciphertext))


def amend_correct(*, receipt_id, action_id, submission_id, actor_id, grant_id, expected_grant_epoch,
                  proposal_id, expected_review_digest, reason_ciphertext):
    return _execute("amend_correct", (receipt_id, action_id, submission_id, actor_id, grant_id,
        expected_grant_epoch, proposal_id, expected_review_digest, reason_ciphertext))


def amend_request_withdraw(*, receipt_id, action_id, submission_id, actor_id, grant_id,
                          expected_grant_epoch, expected_base_version, reason_ciphertext):
    return _execute("amend_request_withdraw", (receipt_id, action_id, submission_id, actor_id, grant_id,
        expected_grant_epoch, expected_base_version, reason_ciphertext))


def amend_decide(*, decision_id, action_id, request_id, reviewer_id, reviewer_grant_id,
                 expected_base_version, outcome, reason_ciphertext):
    return _execute("amend_decide", (decision_id, action_id, request_id, reviewer_id, reviewer_grant_id,
        expected_base_version, outcome, reason_ciphertext))


def amend_revoke(*, receipt_id, actor_id, expected_grant_epoch):
    return _execute("amend_revoke", (receipt_id, actor_id, expected_grant_epoch))


def need_decide(*, decision_id, actor_id, application_id, expected_revision, questionnaire_id,
                expected_questionnaire_revision, plan_id, expected_plan_revision, handoff_id,
                amount_cents, need_cents):
    return _execute("need_decide", (decision_id, actor_id, application_id, expected_revision,
        questionnaire_id, expected_questionnaire_revision, plan_id, expected_plan_revision,
        handoff_id, amount_cents, need_cents))


def income_review(*, review_id, actor_id, application_id, expected_questionnaire_revision,
                  expected_plan_revision, evidence_id):
    return _execute("income_review", (review_id, actor_id, application_id,
        expected_questionnaire_revision, expected_plan_revision, evidence_id))


def lock_authority(*, actor_id, school_id, authority):
    return _execute("lock_authority", (actor_id, school_id, authority))


def contributor_decide(*, decision_id, actor_id, application_id, academic_year_id, outcome):
    return _execute("contributor_decide", (decision_id, actor_id, application_id, academic_year_id, outcome))


def plan_publish(*, action_id, actor_id, school_id, academic_year_id, expected_revision, plan_payload):
    return _execute("plan_publish", (action_id, actor_id, school_id, academic_year_id, expected_revision, plan_payload))


def question_publish(*, catalog_id, action_id, actor_id, school_id, academic_year_id,
                     expected_revision, catalog_payload):
    return _execute("question_publish", (catalog_id, action_id, actor_id, school_id, academic_year_id,
        expected_revision, catalog_payload))


def policy_publish(*, policy_id, action_id, actor_id, school_id, academic_year_id,
                   plan_id, expected_revision, version, policy_payload):
    return _execute("policy_publish", (policy_id, action_id, actor_id, school_id, academic_year_id,
        plan_id, expected_revision, version, policy_payload))


def assessment_append(*, assessment_id, action_id, actor_id, submission_id, expected_source_version,
                      policy_id, fixture_id, fixture_revision, assessed_at, valid_until,
                      evidence_ciphertext, result_payload):
    return _execute("assessment_append", (assessment_id, action_id, actor_id, submission_id, expected_source_version,
        policy_id, fixture_id, fixture_revision, assessed_at, valid_until, evidence_ciphertext, result_payload))


def geographic_assessment_append(*, assessment_id, action_id, actor_id, submission_id, expected_source_version,
                                 policy_id, fixture_id, fixture_revision, assessed_at, valid_until,
                                 evidence_ciphertext, result_payload, residence_receipt_id, tax_receipt_id,
                                 tax_confirmation_digest):
    return _execute("geographic_assessment_append", (assessment_id, action_id, actor_id, submission_id,
        expected_source_version, policy_id, fixture_id, fixture_revision, assessed_at, valid_until,
        evidence_ciphertext, result_payload, residence_receipt_id, tax_receipt_id, tax_confirmation_digest))


def geographic_student_decide(*, decision_id, action_id, actor_id, submission_id, assessment_id,
                              selection_id, bucket, expected_revision, amount_cents, reason_ciphertext,
                              residence_authenticator, tax_receipt_id, tax_confirmation_digest):
    return _execute("geographic_student_decide", (decision_id, action_id, actor_id, submission_id,
        assessment_id, selection_id, bucket, expected_revision, amount_cents, reason_ciphertext,
        residence_authenticator, tax_receipt_id, tax_confirmation_digest))


def student_decide(*, decision_id, action_id, actor_id, submission_id, assessment_id,
                   selection_id, bucket, expected_revision, amount_cents, reason_ciphertext):
    return _execute("student_decide", (decision_id, action_id, actor_id, submission_id, assessment_id,
        selection_id, bucket, expected_revision, amount_cents, reason_ciphertext))


def director_session_read(*, actor_id, school_id, academic_year_id, grant_id, session_id,
                          lookup, identity, before):
    return _execute("director_session_read",
                    (actor_id, school_id, academic_year_id, grant_id, session_id, lookup, identity, before))


def director_session_append(*, actor_id, school_id, academic_year_id, grant_id, session_id,
                            event_id, action_id, revision, stage, ciphertext):
    return _execute("director_session_append", (actor_id, school_id, academic_year_id, grant_id,
        session_id, event_id, action_id, revision, stage, ciphertext))


def information_request_read(*, submission_id, actor_id, grant_id, epoch, role, request_id, mode="history"):
    return _execute("information_request_read",
                    (actor_id, submission_id, grant_id, epoch, request_id, role, mode))


def information_request_append(*, submission_id, actor_id, grant_id, epoch, role, request_id,
                               event_id, action_id, revision, stage, source_version, source_digest, payload,
                               attempt_id=None, recipient_digest=None, outcome=None):
    values = (actor_id, submission_id, grant_id, epoch, request_id, role,
              event_id, action_id, revision, stage, source_version, source_digest, payload)
    if attempt_id is not None:
        return _execute("information_request_append_evidence", (*values, attempt_id, recipient_digest, outcome))
    return _execute("information_request_append", values)


def information_request_recipient(*, submission_id, actor_id, grant_id, epoch, role, request_id):
    return _execute("information_request_recipient", (actor_id, submission_id, grant_id, epoch, request_id, role))


def information_request_hold(*, submission_id, actor_id):
    return _execute("information_request_hold", (submission_id, actor_id))


def award_response_read(*, actor_id, submission_id, grant_id, epoch, role,
                        school_id, academic_year_id, household_id, application_id, offer_id, decision_id):
    return _execute("award_response_read", (actor_id, submission_id, grant_id, epoch, role,
        school_id, academic_year_id, household_id, application_id, offer_id, decision_id))


def award_response_append(*, actor_id, submission_id, grant_id, epoch, role,
                          school_id, academic_year_id, household_id, application_id, offer_id, decision_id,
                          source_version, action_id, action, revision, amount_cents, offer_sha256,
                          offer_ciphertext, previous_sha256, event_ciphertext, previous_authenticator,
                          tail_sha256, authenticator):
    return _execute("award_response_append", (actor_id, submission_id, grant_id, epoch, role,
        school_id, academic_year_id, household_id, application_id, offer_id, decision_id,
        source_version, action_id, action, revision, amount_cents, offer_sha256,
        offer_ciphertext, previous_sha256, event_ciphertext, previous_authenticator,
        tail_sha256, authenticator))


def award_response_economic_append(*, actor_id, submission_id, grant_id, epoch, role,
                                   school_id, academic_year_id, household_id, application_id,
                                   offer_id, decision_id, action_id, successor_id, action, revision,
                                   offer_sha256, previous_sha256, event_ciphertext,
                                   previous_authenticator, tail_sha256, authenticator):
    return _execute("award_response_economic_append", (actor_id, submission_id, grant_id, epoch, role,
        school_id, academic_year_id, household_id, application_id, offer_id, decision_id,
        action_id, successor_id, action, revision, offer_sha256, previous_sha256, event_ciphertext,
        previous_authenticator, tail_sha256, authenticator))
