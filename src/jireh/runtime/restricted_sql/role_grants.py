"""Prepared, database-free ACL candidate for the mounted restricted profiles.

This module returns SQL; it never opens a connection or executes a statement.
Root owns installation, role creation, ownership, memberships, and actual-role
acceptance. These are fixed reviewed privileges, not runtime-discovered grants.
"""
from dataclasses import asdict, dataclass
import json
from importlib.resources import files
import re

from ..restricted_transition_contract import (
    AWARD_RESPONSE_APPEND, AWARD_RESPONSE_ECONOMIC_APPEND, AWARD_RESPONSE_READ, INFORMATION_REQUEST_OPERATIONS,
)


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SCHEMA_PATH = files(__package__).joinpath("schema_snapshot.json")


@dataclass(frozen=True, slots=True)
class TableGrant:
    select: bool | tuple[str, ...] = True
    insert: tuple[str, ...] = ()
    update: tuple[str, ...] = ()
    delete: bool = False
    purpose: str = "Scoped readback and model validation."


def _columns(value):
    return tuple(value.split())


def _write(*, insert="", update="", delete=False, purpose):
    return TableGrant(insert=_columns(insert), update=_columns(update),
                      delete=delete, purpose=purpose)


def _reads(tables):
    return {table: TableGrant() for table in tables.split()}


PROTECTED_TABLES = frozenset("""
financial_aid_syntheticfinalsubmission
financial_aid_syntheticfinalsubmissionaudit
financial_aid_syntheticamendmentreceipt
financial_aid_syntheticamendmentproposal
financial_aid_syntheticamendmentdecision
financial_aid_fictionalneeddecision
financial_aid_fictionalschoolplanrevision
financial_aid_syntheticschoolquestionrevision
financial_aid_fictionalincomeevidencereview
financial_aid_syntheticpaymentevent
financial_aid_syntheticintakewindow
financial_aid_syntheticaidpolicyrevision
financial_aid_syntheticsubmittedassessment
financial_aid_syntheticstudentaiddecision
financial_aid_syntheticstudentaiddecisionaudit
schools_fictionalcontributordecision
schools_granttransitionevent
""".split())

_SESSION_COLUMNS = ("session_key", "session_data", "expire_date")
_SESSION = TableGrant(insert=_SESSION_COLUMNS, update=("session_data", "expire_date"), delete=True,
                      purpose="This surface's stored sessions, rotation and logout.")


_COMMON = {
    "auth_user": _write(update="last_login", purpose="Existing-account login timestamp and account row lock; no identity, password, or authority writes."),
    "schools_loginattemptbudget": _write(
        insert="id created_at updated_at identifier_digest window_started_at attempt_count",
        update="window_started_at attempt_count updated_at", purpose="Login/challenge attempt budget."),
}

CUSTOMER = {
    "financial_aid_syntheticgeographicassessmentadmission": TableGrant(
        purpose="Read authenticated assessment input; issuance and revocation are migration-owned."),
    "financial_aid_synthetictaxpackadmission": TableGrant(purpose="Read encrypted synthetic tax pack; no issuance or revocation."),
    **_COMMON,
    "schools_restrictedcustomersession": _SESSION,
    "schools_syntheticfinancialscopeadmission": TableGrant(purpose="Read migration-owned synthetic scope receipts; no issuance or revocation."),
    "financial_aid_syntheticcontributorgrant": TableGrant(purpose="Read trusted contributor grant identity; no issuance or revocation."),
    "financial_aid_syntheticsupportingdocumentadmission": TableGrant(purpose="Read trusted supporting document authorization; no issuance or revocation."),
    **_reads("""
    auth_permission django_content_type auth_group auth_user_user_permissions
    auth_user_groups auth_group_permissions schools_student schools_householdstudent
    financial_aid_syntheticaidsubmission
    """),
    **{table: TableGrant(purpose="Protected historical read; mutations only through the fixed operations.")
       for table in PROTECTED_TABLES},
    "schools_school": _write(update="updated_at", purpose="School scope serialization; no school identity/active mutation."),
    "schools_academicyear": _write(update="updated_at", purpose="Year scope row lock; no year definition mutation."),
    "schools_household": _write(update="updated_at", purpose="Joined household row lock; no household identity/active mutation."),
    "schools_schoolstaffaccess": _write(update="id", purpose="Staff authority row lock; existing identity trigger refuses id changes."),
    "schools_householdaccess": _write(
        update="id", purpose="Identity-guarded row lock only; first-grant redemption is a private operation."),
    "schools_redemptionattemptbudget": _write(
        insert="id created_at updated_at user_id window_started_at attempt_count",
        update="window_started_at attempt_count updated_at", purpose="Invitation redemption attempt budget."),
    "schools_householdinvitation": TableGrant(purpose="Read pre-issued invitation; private redemption consumes it."),
    "schools_mailboxchallenge": TableGrant(purpose="Read pre-issued mailbox proof; private redemption consumes it."),
    "schools_schoolinvitationevent": TableGrant(purpose="Read invitation history; private redemption appends its event."),
    "schools_directorwebauthncredential": _write(update="sign_count updated_at",
        purpose="Existing credential counter; no enrollment/key/revocation mutation."),
    "schools_directorwebauthnchallenge": _write(
        insert="id created_at updated_at credential_id session_digest challenge expires_at closed_at verified_at verified_sign_count",
        update="closed_at verified_at verified_sign_count updated_at", purpose="Director sign-in challenge lifecycle."),
    "financial_aid_aidapplication": _write(
        insert="id created_at updated_at school_id academic_year_id household_id created_by_id status",
        update="updated_at", purpose="Create DRAFT application and lock it; final status UPDATE is function-only."),
    "financial_aid_aidapplicationstudent": _write(
        insert="id created_at updated_at application_id household_student_id generation removed_at removed_by_id",
        update="removed_at removed_by_id updated_at", purpose="Append selection episode and record its one-way removal."),
    "financial_aid_aidauditevent": _write(
        insert="id created_at updated_at school_id application_id actor_user_id action student_selection_id",
        purpose="Append draft/selection audit event."),
    "financial_aid_financialdocument": _write(
        insert="id created_at updated_at school_id household_id application_id created_by_id object_key request_key version category detected_media_type byte_count sha256 state deleted_at",
        update="state deleted_at updated_at", purpose="Append validated document metadata; two-phase removal marker, no row DELETE."),
    "financial_aid_financialdocumentevent": _write(
        insert="id created_at updated_at document_id school_id actor_user_id action",
        purpose="Append document lifecycle audit event."),
    "financial_aid_syntheticquestionnairedraft": _write(
        insert="id created_at updated_at application_id revision ciphertext",
        update="revision ciphertext updated_at", purpose="Save encrypted DRAFT answers with optimistic revision."),
    "financial_aid_syntheticquestionnaireevent": _write(
        insert="id created_at updated_at questionnaire_id actor_user_id revision",
        purpose="Append encrypted questionnaire save audit metadata."),
    "financial_aid_syntheticapplicationreview": _write(
        insert="id created_at updated_at questionnaire_id actor_user_id questionnaire_revision state_digest school_question_revision disclosure_version",
        purpose="Append exact review confirmation."),
    "financial_aid_syntheticprepaymenthandoff": _write(
        insert="id created_at updated_at confirmation_id notice_version", purpose="Append prepayment handoff."),
    "financial_aid_syntheticconsentreceipt": _write(
        insert="id created_at updated_at application_id grant_id grant_epoch action_id collection_id review_id use_version use_digest accuracy_version accuracy_digest withdrawn_at",
        update="withdrawn_at updated_at", purpose="Append collection/review consent; one-way withdrawal marker."),
    "financial_aid_syntheticpendingpayment": _write(
        insert="id created_at updated_at application_id handoff_id consent_receipt_id disclosure_version fee_amount_cents fee_currency fee_obligation_key invalidated_at intake_window_id",
        update="invalidated_at updated_at", purpose="Append pending fixture attempt; invalidate it on evidence/consent/window changes."),
    "schools_fictionalcontributorexception": _write(
        insert="id created_at updated_at application_id requested_by_id", purpose="Append reason-free family contributor marker."),
}

OPERATOR = {
    **_COMMON,
    "schools_restrictedoperatorsession": _SESSION,
    **_reads("""
    schools_academicyear schools_schoolstaffaccess schools_firstdirectorbootstraprequest
    schools_schoolgrantdecisionevent schools_syntheticschoolprovisioningreceipt
    schools_operatorwebauthnactionintent
    """),
    "schools_school": _write(update="updated_at",
        purpose="Registry reads lock each saved school; no identity/active edits or school creation."),
    "schools_operatorwebauthncredential": _write(update="sign_count updated_at",
        purpose="Existing operator credential counter; no enrollment/revocation/key edit."),
    "schools_operatorwebauthnchallenge": _write(
        insert="id created_at updated_at operator_id rp_id origin credential_id_digest challenge expires_at closed_at verified_at",
        update="closed_at verified_at updated_at", purpose="Operator sign-in challenge lifecycle."),
    "schools_schoolsetupintent": _write(
        insert="id created_at updated_at proposed_by_id idempotency_key candidate_digest", update="id",
        purpose="Append proposal receipt; id-only preparation row lock, with immutable UPDATE/DELETE trigger required."),
    "schools_schoolpreparationevent": _write(
        insert="id created_at updated_at intent_id actor_id request_key sequence attempt action reason",
        purpose="Append bounded preparation history; no provisioning or activation."),
}

JOURNAL_OWNER = {
    "financial_aid_syntheticawardresponseoffer": _write(
        insert="id decision_id offer_sha256 ciphertext", update="id",
        purpose="Authorized immutable publication; identity-column lock only."),
    "financial_aid_syntheticawardresponseevent": _write(
        insert="action_id offer_id successor_id revision previous_sha256 ciphertext",
        purpose="Authorized append of encrypted response evidence; no history mutation."),
    "financial_aid_syntheticawardresponsehead": _write(
        insert="offer_id count tail_sha256 authenticator", update="count tail_sha256 authenticator",
        purpose="Independent authenticated head creation and compare-and-swap advancement."),
    "schools_verifiedrecoverycontact": TableGrant(
        select=_columns("id user_id proof_id email superseded_at"),
        purpose="Resolve the current synthetic mailbox from a scoped correspondence operation."),
    "financial_aid_syntheticinformationrequestevent": _write(
        insert="id created_at updated_at submission_id request_id action_id revision stage source_version source_digest "
               "actor_user_id grant_epoch director_grant_id household_grant_id payload_ciphertext "
               "delivery_attempt_id recipient_binding_digest delivery_outcome",
        purpose="Authorized correspondence history reads and immutable event append."),
    "financial_aid_syntheticdirectorawardsessionevent": _write(
        insert="id created_at updated_at action_id session_id revision stage payload_ciphertext academic_year_id actor_grant_id actor_user_id school_id",
        purpose="Scoped fictional director cycle reads and immutable event append."),
    "financial_aid_syntheticgeographicassessmentadmission": TableGrant(select=_columns(
        "scope_id submission_id source_version source_decision_id policy_id policy_revision plan_id created_at "
        "fixture_id fixture_revision fixture_sha256 result_sha256 expires_at revoked_at"),
        purpose="Validate exact assessment admission metadata and approved result digest."),
    "financial_aid_synthetictaxpackadmission": TableGrant(select=_columns("scope_id application_id inventory revoked_at"),
        purpose="Check exact tax inventory without accessing encrypted contents."),
    "financial_aid_syntheticcontributorgrant": TableGrant(
        select=_columns("id application_id user_id member_id questionnaire_revision expires_at binding_sha256 revoked_at"),
        purpose="Independently verify current contributor grant; no issuance or revocation."),
    "schools_syntheticfinancialscopeadmission": TableGrant(
        select=_columns("id school_id household_id academic_year_id revoked_at"), update=_columns("id"),
        purpose="Check and lock current durable scope; the guard prevents identity edits."),
    "financial_aid_synthetictaxwagereview": _write(
        insert="id created_at updated_at action_id submission_id policy_id reviewer_id reviewer_grant_id source_version tax_year confirmation_digest reviewed_at review_ciphertext",
        purpose="Append authenticated original fictional tax review; immutable private history."),
    "financial_aid_syntheticresidencereview": _write(
        insert="id created_at updated_at action_id submission_id amendment_id document_id reviewer_id reviewer_grant_id source_version source_digest document_sha256 evidence_authenticator evidence_method effective_on",
        purpose="Append authenticated original fictional residence review metadata; immutable history."),
    "financial_aid_syntheticcontributorevidence": TableGrant(
        select=_columns("id application_id actor_user_id grant_id member_id action_id questionnaire_revision revision "
                        "grant_sha256 policy_sha256 reporting_year balance_date ciphertext"),
        insert=_columns("id created_at updated_at application_id actor_user_id grant_id member_id action_id "
                        "questionnaire_revision revision grant_sha256 policy_sha256 reporting_year balance_date ciphertext"),
        purpose="Read and append immutable encrypted evidence through scoped collection and reviewer operations."),
    "financial_aid_syntheticcontributorreconciliation": TableGrant(
        select=_columns("id created_at updated_at application_id reviewer_id reviewer_grant_id action_id basis basis_sha256 registry_sha256 expires_at outcome"),
        insert=_columns("id created_at updated_at application_id reviewer_id reviewer_grant_id action_id basis basis_sha256 registry_sha256 expires_at outcome"),
        purpose="Append exact private reconciliation receipts and return only scoped opaque proof."),
    "financial_aid_syntheticcontributorevidencereview": TableGrant(
        select=_columns("id created_at evidence_id reviewer_id reviewer_grant_id action_id evidence_sha256 outcome"),
        insert=_columns("id created_at updated_at evidence_id reviewer_id reviewer_grant_id action_id evidence_sha256 outcome"),
        purpose="Append and verify a scoped private contributor review."),
    **_reads("""
    auth_group_permissions auth_permission auth_user auth_user_groups auth_user_user_permissions
    django_content_type financial_aid_aidapplication financial_aid_aidapplicationstudent
    financial_aid_fictionalincomeevidencereview financial_aid_fictionalneeddecision
    financial_aid_fictionalschoolplanrevision financial_aid_financialdocument
    financial_aid_syntheticaidpolicyrevision financial_aid_syntheticaidsubmission
    financial_aid_syntheticamendmentdecision financial_aid_syntheticamendmentproposal
    financial_aid_syntheticamendmentreceipt financial_aid_syntheticapplicationreview
    financial_aid_syntheticconsentreceipt financial_aid_syntheticfinalsubmission
    financial_aid_syntheticfinalsubmissionaudit financial_aid_syntheticintakewindow
    financial_aid_syntheticpaymentevent financial_aid_syntheticpendingpayment
    financial_aid_syntheticprepaymenthandoff financial_aid_syntheticquestionnairedraft
    financial_aid_syntheticstudentaiddecision financial_aid_syntheticstudentaiddecisionaudit
    financial_aid_syntheticsubmittedassessment schools_academicyear
    schools_fictionalcontributordecision schools_fictionalcontributorexception
    schools_granttransitionevent schools_household schools_householdaccess
    schools_school schools_schoolstaffaccess
    """),
    "auth_user": _write(update="last_login", purpose="Account row lock only in reviewed operations."),
    "auth_permission": _write(update="id", purpose="Private named-permission row lock."),
    "auth_user_user_permissions": _write(update="id", purpose="Private direct-permission assignment row lock."),
    "auth_user_groups": _write(update="id", purpose="Private group-membership row lock."),
    "auth_group_permissions": _write(update="id", purpose="Private group-permission assignment row lock."),
    "schools_school": _write(update="updated_at", purpose="School-first transition serialization."),
    "schools_household": _write(update="updated_at", purpose="Lock active household during private redemption."),
    "schools_academicyear": _write(update="updated_at", purpose="School-year transition row lock."),
    "schools_schoolstaffaccess": _write(update="id", purpose="Staff-grant row lock."),
    "schools_householdaccess": _write(
        insert="id created_at updated_at household_id user_id is_active", update="id",
        purpose="Private dual-proof first-household grant and family-grant row lock."),
    "schools_householdinvitation": _write(update="redeemed_at redeemed_by_id updated_at",
        purpose="Private one-use redemption of an exact pre-issued invitation."),
    "schools_mailboxchallenge": _write(update="consumed_at updated_at",
        purpose="Private one-use consumption of the actor-bound mailbox proof."),
    "schools_schoolinvitationevent": _write(
        insert="id created_at updated_at school_id invitation_id actor_user_id action",
        purpose="Atomic private invitation-redemption audit event."),
    "financial_aid_aidapplication": _write(update="status updated_at", purpose="Locked final DRAFT-to-SUBMITTED transition."),
    "financial_aid_syntheticfinalsubmission": _write(
        insert="id created_at updated_at application_id action_id actor_user_id consent_id settlement_id questionnaire_id questionnaire_revision review_digest questionnaire_ciphertext evidence_ciphertext selection_ids document_ids plan_id",
        purpose="Append authenticated immutable final evidence."),
    "financial_aid_syntheticfinalsubmissionaudit": _write(
        insert="id created_at updated_at submission_id actor_user_id", purpose="Atomic final submission audit."),
    "financial_aid_syntheticamendmentreceipt": _write(
        insert="id created_at updated_at submission_id action_id purpose actor_user_id grant_id grant_epoch base_version collection_id proposal_id review_digest use_version use_digest accuracy_version accuracy_digest reason_ciphertext withdrawn_at",
        update="withdrawn_at updated_at", purpose="Append amendment consent/request and apply one-way withdrawal marker."),
    "financial_aid_syntheticamendmentproposal": _write(
        insert="id created_at updated_at submission_id action_id collection_id base_version base_decision_id review_digest answers_ciphertext evidence_ciphertext selection_ids document_ids",
        purpose="Append immutable authenticated correction proposal."),
    "financial_aid_syntheticamendmentdecision": _write(
        insert="id created_at updated_at submission_id action_id request_id reviewer_user_id reviewer_grant_id outcome applied_version reason_ciphertext",
        purpose="Append separately authorized amendment review."),
    "financial_aid_fictionalschoolplanrevision": _write(
        insert="id created_at updated_at school_id academic_year_id created_by_id revision plan_payload",
        purpose="Append a validated annual plan revision before school policy publication."),
    "financial_aid_syntheticschoolquestionrevision": _write(
        insert="id created_at updated_at action_id school_id academic_year_id revision created_by_id actor_grant_id catalog_payload catalog_sha256",
        purpose="Append explicit scoped synthetic school-question catalog history."),
    "financial_aid_syntheticaidpolicyrevision": _write(
        insert="id created_at updated_at action_id school_id academic_year_id plan_id revision version created_by_id actor_grant_id policy_payload policy_sha256",
        purpose="Append explicit school-year policy revision."),
    "financial_aid_syntheticsubmittedassessment": _write(
        insert="id created_at updated_at action_id submission_id source_version source_decision_id policy_id plan_id actor_user_id actor_grant_id fixture_id fixture_revision assessed_at valid_until evidence_ciphertext evidence_sha256 result_payload",
        purpose="Append authenticated submitted-version assessment."),
    "financial_aid_syntheticstudentaiddecision": _write(
        insert="id created_at updated_at action_id submission_id assessment_id selection_id bucket revision supersedes_id amount_cents actor_user_id actor_grant_id reason_ciphertext",
        update="id", purpose="Append authorized decisions; immutable identity-column lock for deferred award interlock."),
    "financial_aid_syntheticstudentaiddecisionaudit": _write(
        insert="id created_at updated_at action_id decision_id actor_user_id metadata",
        purpose="Atomic canonical student decision audit."),
    "financial_aid_fictionalneeddecision": _write(
        insert="id created_at updated_at application_id questionnaire_id questionnaire_revision plan_id receipt_id handoff_id actor_user_id revision amount_cents need_cents remaining_budget_cents calculation_version dataset_sha256",
        purpose="Append pre-existing fictional saved-need decision."),
    "financial_aid_fictionalincomeevidencereview": _write(
        insert="id created_at updated_at questionnaire_id questionnaire_revision plan_id actor_user_id evidence_id accepted_on reassess_on",
        purpose="Append explicit legacy fictional income-review evidence."),
    "schools_fictionalcontributordecision": _write(
        insert="id created_at updated_at marker_id decided_by_id outcome", purpose="Append existing authorized contributor decision."),
    "schools_granttransitionevent": _write(
        insert="id created_at updated_at school_id grant_kind grant_id scope_id subject_user_id action is_active database_role",
        purpose="SECURITY DEFINER trigger capture with SESSION_USER attribution; HTTP cannot append raw events."),
}

ROLE_GRANTS = {"customer": CUSTOMER, "operator": OPERATOR, "journal_owner": JOURNAL_OWNER}

OPERATION_SIGNATURES = (
    AWARD_RESPONSE_READ.signature,
    AWARD_RESPONSE_APPEND.signature,
    AWARD_RESPONSE_ECONOMIC_APPEND.signature,
    *(operation.signature for operation in INFORMATION_REQUEST_OPERATIONS),
    "public.jireh_restricted_director_session_read_v1(integer,uuid,uuid,uuid,uuid,text,uuid,integer)",
    "public.jireh_restricted_director_session_append_v1(integer,uuid,uuid,uuid,uuid,uuid,uuid,integer,text,bytea)",
    "public.jireh_restricted_tax_review_read_v1(integer,uuid,uuid,text)",
    "public.jireh_restricted_tax_review_append_v1(uuid,uuid,integer,uuid,uuid,text,timestamp with time zone,bytea)",
    "public.jireh_restricted_residence_review_read_v1(integer,uuid,integer)",
    "public.jireh_restricted_residence_review_append_v1(uuid,uuid,integer,uuid,integer,uuid,text,text)",
    "public.jireh_restricted_private_contributor_hold_v1(integer,uuid)",
    "public.jireh_restricted_redeem_household_v1(integer,uuid,uuid,text,text)",
    "public.jireh_restricted_lock_authority_v1(integer,uuid,text)",
    "public.jireh_restricted_submit_v1(uuid,uuid,integer,uuid,uuid,uuid,uuid,integer,text,uuid,bytea)",
    "public.jireh_restricted_amend_collect_v1(uuid,uuid,uuid,integer,uuid,timestamp with time zone)",
    "public.jireh_restricted_amend_propose_v1(uuid,uuid,uuid,integer,uuid,integer,uuid,text,bytea,bytea)",
    "public.jireh_restricted_amend_correct_v1(uuid,uuid,uuid,integer,uuid,timestamp with time zone,uuid,text,bytea)",
    "public.jireh_restricted_amend_request_withdraw_v1(uuid,uuid,uuid,integer,uuid,timestamp with time zone,integer,bytea)",
    "public.jireh_restricted_amend_decide_v1(uuid,uuid,uuid,integer,uuid,integer,text,bytea)",
    "public.jireh_restricted_amend_revoke_v1(uuid,integer,timestamp with time zone)",
    "public.jireh_restricted_need_decide_v1(uuid,integer,uuid,integer,uuid,integer,uuid,integer,uuid,bigint,bigint)",
    "public.jireh_restricted_income_review_v1(uuid,integer,uuid,integer,integer,uuid)",
    "public.jireh_restricted_contributor_decide_v1(uuid,integer,uuid,uuid,text)",
    "public.jireh_restricted_plan_publish_v1(uuid,integer,uuid,uuid,integer,jsonb)",
    "public.jireh_restricted_question_publish_v1(uuid,uuid,integer,uuid,uuid,integer,jsonb)",
    "public.jireh_restricted_policy_publish_v1(uuid,uuid,integer,uuid,uuid,uuid,integer,text,jsonb)",
    "public.jireh_restricted_assessment_append_v1(uuid,uuid,integer,uuid,integer,uuid,uuid,integer,timestamp with time zone,timestamp with time zone,bytea,jsonb)",
    "public.jireh_restricted_geographic_assessment_append_v1(uuid,uuid,integer,uuid,integer,uuid,uuid,integer,timestamp with time zone,timestamp with time zone,bytea,jsonb,uuid,uuid,text)",
    "public.jireh_restricted_private_contributor_collect_read_v1(integer,uuid,uuid,uuid,integer,text,text,integer,text,timestamp with time zone,uuid)",
    "public.jireh_restricted_private_contributor_collect_append_v1(integer,uuid,uuid,uuid,integer,text,text,integer,text,timestamp with time zone,uuid,uuid,integer,bytea)",
    "public.jireh_restricted_private_contributor_reconciliation_read_v1(integer,uuid,text)",
    "public.jireh_restricted_private_contributor_reconciliation_append_v1(integer,uuid,uuid,uuid,jsonb,text,text,timestamp with time zone,text)",
    "public.jireh_restricted_private_contributor_reconciliation_current_v1(integer,uuid,text)",
    "public.jireh_restricted_private_contributor_review_list_v1(integer,uuid)",
    "public.jireh_restricted_private_contributor_review_read_v1(integer,uuid,uuid)",
    "public.jireh_restricted_private_contributor_review_append_v1(integer,uuid,uuid,uuid,uuid,text,text)",
    "public.jireh_restricted_student_decide_v1(uuid,uuid,integer,uuid,uuid,uuid,text,integer,bigint,bytea)",
    "public.jireh_restricted_geographic_student_decide_v1(uuid,uuid,integer,uuid,uuid,uuid,text,integer,bigint,bytea,text,uuid,text)",
)


def _quote(value):
    if type(value) is not str or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError("An explicit lowercase PostgreSQL identifier is required")
    return '"' + value + '"'


def _role(value):
    result = _quote(value)
    if value in {"public", "postgres", "current_user", "session_user", "current_role"} or value.startswith("pg_"):
        raise ValueError("A dedicated application role is required")
    return result


def _schema():
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    for table, data in schema.items():
        _quote(table)
        for column in data["columns"]:
            _quote(column["name"])
    return schema


def _guard_signatures():
    from . import manifest

    contract = manifest()
    operations = contract["operation_signatures"]
    if set(operations) != set(OPERATION_SIGNATURES) or len(operations) != len(OPERATION_SIGNATURES):
        raise ValueError("Reviewed operation contract changed; explicit review is required")
    guards = tuple(signature for signature in contract["routines"]
                   if signature not in OPERATION_SIGNATURES)
    allowed_types = {"uuid", "integer", "bigint", "text", "bytea", "boolean", "jsonb", "text[]", "timestamp with time zone", "public.financial_aid_syntheticfinalsubmission"}
    for signature in guards:
        match = re.fullmatch(r"public\.(jireh_[a-z0-9_]+)\(([^()]*)\)", signature)
        if match is None or any(kind not in allowed_types for kind in match[2].split(",") if kind):
            raise ValueError("Invalid reviewed guard signature")
    return guards


def privilege_inventory():
    """Machine-readable exact columns; an absent table means no grant."""
    schema = _schema()
    result = {}
    for surface, grants in ROLE_GRANTS.items():
        result[surface] = {}
        for table, grant in sorted(grants.items()):
            columns = {column["name"] for column in schema[table]["columns"]}
            select_columns = grant.select if isinstance(grant.select, tuple) else ()
            if not set((*select_columns, *grant.insert, *grant.update)) <= columns:
                raise ValueError("Privilege column missing from reviewed schema")
            if len(set(grant.insert)) != len(grant.insert) or len(set(grant.update)) != len(grant.update):
                raise ValueError("Duplicate privilege column")
            result[surface][table] = asdict(grant)
    return result


def acl_statements(*, customer_role, operator_role, journal_role, migration_role):
    """Return fixed ACL SQL for root's enclosing installation transaction.

    Clear direct/PUBLIC ACLs on each reviewed table, including column ACLs,
    then add only the allowlist. No roles, memberships, ownership, sequences,
    database privileges, arbitrary schemas, or transactions are changed here.
    The fourth role is required solely to reject accidental role aliasing.
    """
    names = (customer_role, operator_role, journal_role, migration_role)
    quoted = tuple(_role(name) for name in names)
    if len(set(names)) != 4:
        raise ValueError("Customer, operator, journal owner, and migration roles must differ")
    schema = _schema()
    inventory = privilege_inventory()
    guards = _guard_signatures()
    recipients = ", ".join(("PUBLIC", *quoted[:3]))
    statements = [f'REVOKE CREATE ON SCHEMA "public" FROM {recipients};',
                  f'GRANT USAGE ON SCHEMA "public" TO {", ".join(quoted[:3])};']
    for table, data in sorted(schema.items()):
        target = '"public".' + _quote(table)
        columns = ", ".join(_quote(column["name"]) for column in data["columns"])
        statements.extend((f"REVOKE ALL PRIVILEGES ON TABLE {target} FROM {recipients};",
            f"REVOKE ALL PRIVILEGES ({columns}) ON TABLE {target} FROM {recipients};"))
    for surface, principal in zip(("customer", "operator", "journal_owner"), quoted[:3], strict=True):
        for table, grant in inventory[surface].items():
            target = '"public".' + _quote(table)
            privileges = []
            if grant["select"]:
                if isinstance(grant["select"], tuple):
                    privileges.append("SELECT (" + ", ".join(_quote(name) for name in grant["select"]) + ")")
                elif table in ("schools_restrictedcustomersession", "schools_restrictedoperatorsession"):
                    privileges.append("SELECT (" + ", ".join(_quote(name) for name in _SESSION_COLUMNS) + ")")
                else:
                    privileges.append("SELECT")
            for operation in ("insert", "update"):
                if grant[operation]:
                    columns = ", ".join(_quote(column) for column in grant[operation])
                    privileges.append(f"{operation.upper()} ({columns})")
            if grant["delete"]:
                privileges.append("DELETE")
            statements.append(f"GRANT {', '.join(privileges)} ON TABLE {target} TO {principal};")
    http_recipients = ", ".join(("PUBLIC", *quoted[:2]))
    for signature in sorted((*OPERATION_SIGNATURES, *guards)):
        statements.append(f"REVOKE ALL PRIVILEGES ON FUNCTION {signature} FROM {http_recipients};")
    for signature in OPERATION_SIGNATURES:
        statements.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {quoted[0]};")
    return tuple(statements)
