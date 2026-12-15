"""Reviewed operation shapes, not SQL implementations or deployment evidence.

The installing migration must supply exact PostgreSQL ``prosrc`` fingerprints.
No source digest defaults to success, and additional operations augment the
mandatory contract rather than replacing it. Python remains trusted to verify
encrypted evidence and calculate need before invoking these operations.
"""
from dataclasses import dataclass
from hashlib import sha256


CONTRACT_VERSION = "jireh-restricted-transitions-v1"
# Reserved for a distinct nonfixture customer database LOGIN, not a caller flag.
DURABLE_CUSTOMER_ROLE_PREFIX = "jireh_durable_customer_"
SCHEMA = "public"
TIMESTAMP = "timestamp with time zone"
SEARCH_PATH = ("pg_catalog", SCHEMA, "pg_temp")


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    argument_types: tuple[str, ...]
    result_type: str = "uuid"
    surfaces: tuple[str, ...] = ("customer",)
    protected_tables: tuple[str, ...] = ()
    language: str = "plpgsql"

    @property
    def signature(self):
        return f"{SCHEMA}.{self.name}({','.join(self.argument_types)})"


@dataclass(frozen=True, slots=True)
class GuardRoutine:
    name: str
    argument_types: tuple[str, ...] = ()
    result_type: str = "trigger"
    language: str = "plpgsql"

    @property
    def signature(self):
        return f"{SCHEMA}.{self.name}({','.join(self.argument_types)})"


@dataclass(frozen=True, slots=True)
class RoutinePin:
    source_sha256: str
    security_definer: bool
    language: str = "plpgsql"
    argument_names: tuple[str, ...] = ()
    volatility: str = "v"
    set_returning: bool = False
    result_type: str | None = None


@dataclass(frozen=True, slots=True)
class Trigger:
    table: str
    name: str
    routine_signature: str
    trigger_type: int = 31  # Row-level BEFORE INSERT OR UPDATE OR DELETE.
    deferred: bool = False
    update_columns: tuple[str, ...] = ()


def source_sha256(source):
    """Hash the exact UTF-8 prosrc body, without whitespace normalization."""
    if type(source) is not str:
        raise TypeError("A routine source string is required")
    return sha256(source.encode("utf-8")).hexdigest()


CORE_OPERATIONS = (
    Operation("jireh_restricted_private_contributor_hold_v1", ("integer", "uuid"), "boolean"),
    Operation("jireh_restricted_redeem_household_v1",
        ("integer", "uuid", "uuid", "text", "text")),
    Operation("jireh_restricted_submit_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "uuid", "uuid", "integer", "text", "uuid", "bytea")),
    Operation("jireh_restricted_amend_collect_v1",
        ("uuid", "uuid", "uuid", "integer", "uuid", TIMESTAMP)),
    Operation("jireh_restricted_amend_propose_v1",
        ("uuid", "uuid", "uuid", "integer", "uuid", "integer", "uuid", "text", "bytea", "bytea")),
    Operation("jireh_restricted_amend_correct_v1",
        ("uuid", "uuid", "uuid", "integer", "uuid", TIMESTAMP, "uuid", "text", "bytea")),
    Operation("jireh_restricted_amend_request_withdraw_v1",
        ("uuid", "uuid", "uuid", "integer", "uuid", TIMESTAMP, "integer", "bytea")),
    Operation("jireh_restricted_amend_decide_v1",
        ("uuid", "uuid", "uuid", "integer", "uuid", "integer", "text", "bytea")),
    Operation("jireh_restricted_amend_revoke_v1", ("uuid", "integer", TIMESTAMP)),
    Operation("jireh_restricted_need_decide_v1",
        ("uuid", "integer", "uuid", "integer", "uuid", "integer", "uuid", "integer", "uuid", "bigint", "bigint")),
    Operation("jireh_restricted_income_review_v1", ("uuid", "integer", "uuid", "integer", "integer", "uuid")),
    Operation("jireh_restricted_contributor_decide_v1", ("uuid", "integer", "uuid", "uuid", "text")),
    Operation("jireh_restricted_lock_authority_v1", ("integer", "uuid", "text"), "boolean"),
)

DIRECTOR_SESSION_TABLE = "financial_aid_syntheticdirectorawardsessionevent"

INFORMATION_REQUEST_TABLE = "financial_aid_syntheticinformationrequestevent"
_INFORMATION_REQUEST_SCOPE = ("integer", "uuid", "uuid", TIMESTAMP, "uuid", "text")
_INFORMATION_REQUEST_APPEND = ("uuid", "uuid", "integer", "text", "integer", "text", "bytea")
INFORMATION_REQUEST_OPERATIONS = (
    Operation("jireh_restricted_information_request_hold_v1", ("uuid", "integer"), "boolean",
        protected_tables=(INFORMATION_REQUEST_TABLE,)),
    Operation("jireh_restricted_information_request_read_v1", (*_INFORMATION_REQUEST_SCOPE, "text"), "jsonb",
        protected_tables=(INFORMATION_REQUEST_TABLE,)),
    Operation("jireh_restricted_information_request_recipient_v1", _INFORMATION_REQUEST_SCOPE, "jsonb",
        protected_tables=(INFORMATION_REQUEST_TABLE,)),
    Operation("jireh_restricted_information_request_append_v1", (*_INFORMATION_REQUEST_SCOPE, *_INFORMATION_REQUEST_APPEND),
        protected_tables=(INFORMATION_REQUEST_TABLE,)),
    Operation("jireh_restricted_information_request_append_evidence_v1",
        (*_INFORMATION_REQUEST_SCOPE, *_INFORMATION_REQUEST_APPEND, "uuid", "text", "text"),
        protected_tables=(INFORMATION_REQUEST_TABLE,)),
)

AWARD_RESPONSE_TABLES = (
    "financial_aid_syntheticawardresponseoffer",
    "financial_aid_syntheticawardresponsehead",
    "financial_aid_syntheticawardresponseevent",
)
AWARD_RESPONSE_READ = Operation("jireh_restricted_award_response_read_v1",
    ("integer", "uuid", "uuid", TIMESTAMP, "text", "uuid", "uuid", "uuid", "uuid", "uuid", "uuid"),
    "jsonb", protected_tables=AWARD_RESPONSE_TABLES)


AWARD_RESPONSE_APPEND = Operation("jireh_restricted_award_response_append_v1",
    (*AWARD_RESPONSE_READ.argument_types, "integer", "uuid", "text", "integer", "bigint",
     "text", "bytea", "text", "bytea", "text", "text", "text"),
    protected_tables=AWARD_RESPONSE_TABLES)


AWARD_RESPONSE_ECONOMIC_APPEND = Operation("jireh_restricted_award_response_economic_append_v1",
    (*AWARD_RESPONSE_READ.argument_types, "uuid", "uuid", "text", "integer", "text",
     "text", "bytea", "text", "text", "text"),
    protected_tables=AWARD_RESPONSE_TABLES)


SUBMITTED_AID_OPERATIONS = (
    AWARD_RESPONSE_READ,
    AWARD_RESPONSE_APPEND,
    AWARD_RESPONSE_ECONOMIC_APPEND,
    *INFORMATION_REQUEST_OPERATIONS,
    Operation("jireh_restricted_director_session_read_v1",
        ("integer", "uuid", "uuid", "uuid", "uuid", "text", "uuid", "integer"), "jsonb",
        protected_tables=(DIRECTOR_SESSION_TABLE,)),
    Operation("jireh_restricted_director_session_append_v1",
        ("integer", "uuid", "uuid", "uuid", "uuid", "uuid", "uuid", "integer", "text", "bytea"),
        protected_tables=(DIRECTOR_SESSION_TABLE,)),
    Operation("jireh_restricted_tax_review_read_v1", ("integer", "uuid", "uuid", "text"), "jsonb",
        protected_tables=("financial_aid_synthetictaxwagereview",)),
    Operation("jireh_restricted_tax_review_append_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "text", TIMESTAMP, "bytea"),
        protected_tables=("financial_aid_synthetictaxwagereview",)),
    Operation("jireh_restricted_residence_review_read_v1", ("integer", "uuid", "integer"), "jsonb",
        protected_tables=("financial_aid_syntheticresidencereview",)),
    Operation("jireh_restricted_residence_review_append_v1",
        ("uuid", "uuid", "integer", "uuid", "integer", "uuid", "text", "text"),
        protected_tables=("financial_aid_syntheticresidencereview",)),
    Operation("jireh_restricted_plan_publish_v1", ("uuid", "integer", "uuid", "uuid", "integer", "jsonb"),
        protected_tables=("financial_aid_fictionalschoolplanrevision",)),
    Operation("jireh_restricted_question_publish_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "integer", "jsonb"),
        protected_tables=("financial_aid_syntheticschoolquestionrevision",)),
    Operation("jireh_restricted_policy_publish_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "uuid", "integer", "text", "jsonb"),
        protected_tables=("financial_aid_syntheticaidpolicyrevision",)),
    Operation("jireh_restricted_assessment_append_v1",
        ("uuid", "uuid", "integer", "uuid", "integer", "uuid", "uuid", "integer", TIMESTAMP, TIMESTAMP, "bytea", "jsonb"),
        protected_tables=("financial_aid_syntheticsubmittedassessment",)),
    Operation("jireh_restricted_geographic_assessment_append_v1",
        ("uuid", "uuid", "integer", "uuid", "integer", "uuid", "uuid", "integer", TIMESTAMP, TIMESTAMP, "bytea", "jsonb",
         "uuid", "uuid", "text"), protected_tables=("financial_aid_syntheticsubmittedassessment",)),
    Operation("jireh_restricted_private_contributor_collect_read_v1",
        ("integer", "uuid", "uuid", "uuid", "integer", "text", "text", "integer", "text", TIMESTAMP, "uuid"),
        "jsonb", protected_tables=("financial_aid_syntheticcontributorevidence",)),
    Operation("jireh_restricted_private_contributor_collect_append_v1",
        ("integer", "uuid", "uuid", "uuid", "integer", "text", "text", "integer", "text", TIMESTAMP,
         "uuid", "uuid", "integer", "bytea"), protected_tables=("financial_aid_syntheticcontributorevidence",)),
    Operation("jireh_restricted_private_contributor_reconciliation_read_v1", ("integer", "uuid", "text"), "jsonb",
        protected_tables=("financial_aid_syntheticcontributorreconciliation",)),
    Operation("jireh_restricted_private_contributor_reconciliation_append_v1",
        ("integer", "uuid", "uuid", "uuid", "jsonb", "text", "text", TIMESTAMP, "text"),
        protected_tables=("financial_aid_syntheticcontributorreconciliation",)),
    Operation("jireh_restricted_private_contributor_reconciliation_current_v1", ("integer", "uuid", "text"), "jsonb",
        protected_tables=("financial_aid_syntheticcontributorreconciliation",)),
    Operation("jireh_restricted_private_contributor_review_list_v1", ("integer", "uuid"), "jsonb",
        protected_tables=("financial_aid_syntheticcontributorevidence",)),
    Operation("jireh_restricted_private_contributor_review_read_v1", ("integer", "uuid", "uuid"), "jsonb",
        protected_tables=("financial_aid_syntheticcontributorevidence", "financial_aid_syntheticcontributorevidencereview")),
    Operation("jireh_restricted_private_contributor_review_append_v1",
        ("integer", "uuid", "uuid", "uuid", "uuid", "text", "text"),
        protected_tables=("financial_aid_syntheticcontributorevidence", "financial_aid_syntheticcontributorevidencereview")),
    Operation("jireh_restricted_geographic_student_decide_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "uuid", "text", "integer", "bigint", "bytea",
         "text", "uuid", "text"),
        protected_tables=("financial_aid_syntheticstudentaiddecision", "financial_aid_syntheticstudentaiddecisionaudit")),
    Operation("jireh_restricted_student_decide_v1",
        ("uuid", "uuid", "integer", "uuid", "uuid", "uuid", "text", "integer", "bigint", "bytea"),
        protected_tables=("financial_aid_syntheticstudentaiddecision", "financial_aid_syntheticstudentaiddecisionaudit")),
)

PROTECTED_TABLES = (*tuple("financial_aid_" + name for name in (
    "syntheticfinalsubmission", "syntheticfinalsubmissionaudit",
    "syntheticamendmentreceipt", "syntheticamendmentproposal", "syntheticamendmentdecision",
    "fictionalneeddecision", "fictionalincomeevidencereview", "syntheticpaymentevent", "syntheticintakewindow",
)), "schools_fictionalcontributordecision", "schools_granttransitionevent",
    "schools_syntheticfinancialscopeadmission", "financial_aid_syntheticsupportingdocumentadmission",
    "financial_aid_syntheticcontributorgrant", "financial_aid_synthetictaxpackadmission",
    "financial_aid_syntheticgeographicassessmentadmission", "financial_aid_syntheticschoolquestionrevision")


def _trigger(table, routine, *, name=None, trigger_type=31, deferred=False, update_columns=()):
    return Trigger(table, name or routine, f"{SCHEMA}.{routine}()", trigger_type, deferred, update_columns)


DIRECTOR_SESSION_TRIGGER = _trigger(DIRECTOR_SESSION_TABLE, "jireh_director_session_event_guard")


INFORMATION_REQUEST_TRIGGER = _trigger(INFORMATION_REQUEST_TABLE, "jireh_information_request_event_guard")


# Bind every migration-installed E08 guard, including its deferred history
# completeness and financial-successor interlocks, to the admission manifest.
_AWARD_OFFER, _AWARD_HEAD, _AWARD_EVENT = AWARD_RESPONSE_TABLES
AWARD_RESPONSE_TRIGGERS = (
    _trigger(_AWARD_OFFER, "jireh_award_response_immutable"),
    _trigger(_AWARD_EVENT, "jireh_award_response_immutable"),
    _trigger(_AWARD_EVENT, "jireh_award_response_append", trigger_type=7),
    _trigger(_AWARD_HEAD, "jireh_award_response_advance"),
    *(_trigger(table, "jireh_award_response_complete", trigger_type=21, deferred=True)
      for table in AWARD_RESPONSE_TABLES),
    _trigger(_AWARD_OFFER, "jireh_award_offer_current", trigger_type=7),
    _trigger(_AWARD_EVENT, "jireh_award_event_successor", trigger_type=7),
    _trigger("financial_aid_syntheticstudentaiddecision", "jireh_award_successor_complete",
             trigger_type=5, deferred=True),
)


CORE_TRIGGERS = (
    *AWARD_RESPONSE_TRIGGERS,
    INFORMATION_REQUEST_TRIGGER,
    DIRECTOR_SESSION_TRIGGER,
    _trigger("financial_aid_syntheticfinalsubmission", "jireh_final_snapshot_guard"),
    _trigger("financial_aid_syntheticfinalsubmission", "jireh_final_commit_guard", trigger_type=5, deferred=True),
    _trigger("financial_aid_syntheticfinalsubmissionaudit", "jireh_final_audit_guard"),
    _trigger("financial_aid_syntheticamendmentreceipt", "jireh_amendment_receipt_guard"),
    _trigger("financial_aid_syntheticamendmentproposal", "jireh_amendment_proposal_guard"),
    _trigger("financial_aid_syntheticamendmentdecision", "jireh_amendment_decision_guard"),
    _trigger("financial_aid_fictionalneeddecision", "jireh_need_decision_protect"),
    _trigger("financial_aid_fictionalincomeevidencereview", "jireh_income_evidence_review_guard"),
    _trigger("financial_aid_syntheticpaymentevent", "jireh_fixture_payment_event_guard"),
    _trigger("financial_aid_syntheticintakewindow", "jireh_final_intake_guard"),
    _trigger("financial_aid_aidapplication", "jireh_final_state_guard", trigger_type=23),
    *(_trigger("financial_aid_" + table, "jireh_final_evidence_lock", name="jireh_00_final_evidence_lock")
      for table in ("syntheticquestionnairedraft", "financialdocument", "syntheticconsentreceipt",
                    "syntheticpendingpayment", "aidapplicationstudent")),
    _trigger("financial_aid_syntheticpendingpayment", "jireh_final_attempt_window_guard", trigger_type=23),
    _trigger("financial_aid_syntheticpendingpayment", "jireh_fixture_settlement_retry_guard", trigger_type=7),
    _trigger("schools_householdaccess", "jireh_household_consent_epoch", trigger_type=19),
    _trigger("schools_fictionalcontributordecision", "jireh_contributor_decision_guard"),
    _trigger("schools_householdaccess", "jireh_grant_binding_protect",
        name="jireh_household_access_identity_protect", trigger_type=27),
    _trigger("schools_schoolstaffaccess", "jireh_grant_binding_protect",
        name="jireh_school_staff_access_identity_protect", trigger_type=27),
    _trigger("schools_granttransitionevent", "jireh_protect_grant_transition_event",
        name="jireh_grant_transition_append_only", trigger_type=27),
    _trigger("schools_householdaccess", "jireh_capture_grant_transition",
        name="jireh_household_grant_transition_capture", trigger_type=21, update_columns=("is_active",)),
    _trigger("schools_schoolstaffaccess", "jireh_capture_grant_transition",
        name="jireh_staff_grant_transition_capture", trigger_type=21, update_columns=("is_active",)),
    _trigger("schools_schoolsetupintent", "jireh_setup_intent_immutable",
        name="jireh_setup_intent_protect_trigger", trigger_type=27),
)

# Existing migration-installed guards on the same tables. Their complete
# binding metadata is inventoried, without claiming a new routine-body pin or
# rewriting their implementation as part of the transition installer.
BASELINE_TRIGGER_SOURCES = (
    (_trigger("financial_aid_fictionalschoolplanrevision", "jireh_school_plan_revision_guard"),
        "src/jireh/financial_aid/migrations/0010_fictional_school_plan_revision.py"),
    # Migration 0041 replaces these routine bodies without recreating their
    # triggers. Binding provenance therefore remains with the original DDL.
    (_trigger("financial_aid_syntheticschoolquestionrevision", "jireh_school_question_revision_guard"),
        "src/jireh/financial_aid/migrations/0040_school_question_catalog.py"),
    (_trigger("financial_aid_syntheticapplicationreview", "jireh_syn_review_guard"),
        "src/jireh/financial_aid/migrations/0009_synthetic_application_review.py"),
    (_trigger("financial_aid_syntheticgeographicassessmentadmission", "jireh_geographic_assessment_admission_guard"),
        "src/jireh/financial_aid/migrations/0039_durable_geographic_assessment.py"),
    (_trigger("financial_aid_synthetictaxpackadmission", "jireh_tax_pack_admission_guard"),
        "src/jireh/financial_aid/migrations/0038_durable_tax_pack.py"),
    (_trigger("financial_aid_financialdocument", "jireh_durable_tax_document_guard", trigger_type=23),
        "src/jireh/financial_aid/migrations/0038_durable_tax_pack.py"),
    (_trigger("financial_aid_syntheticcontributorgrant", "jireh_durable_contributor_grant_guard"),
        "src/jireh/financial_aid/migrations/0037_durable_contributor_grant.py"),
    (_trigger("financial_aid_syntheticsupportingdocumentadmission", "jireh_supporting_document_admission_guard"),
        "src/jireh/financial_aid/migrations/0036_supporting_document_admission.py"),
    (_trigger("financial_aid_financialdocument", "jireh_durable_supporting_document_guard", trigger_type=7),
        "src/jireh/financial_aid/migrations/0036_supporting_document_admission.py"),
    (_trigger("schools_syntheticfinancialscopeadmission", "jireh_synthetic_financial_scope_guard"),
        "src/jireh/schools/migrations/0032_synthetic_financial_scope_admission.py"),
    (_trigger("financial_aid_aidapplication", "jireh_tenant_reference_guard",
        name="jireh_tenant_app_guard", trigger_type=23),
        "src/jireh/financial_aid/migrations/0004_pg_tenant_triggers.py"),
    (_trigger("financial_aid_aidapplicationstudent", "jireh_tenant_reference_guard",
        name="jireh_tenant_selection_guard", trigger_type=23),
        "src/jireh/financial_aid/migrations/0004_pg_tenant_triggers.py"),
    (_trigger("financial_aid_aidapplicationstudent", "jireh_selection_history_guard"),
        "src/jireh/financial_aid/migrations/0019_child_selection_history.py"),
    (_trigger("financial_aid_aidapplicationstudent", "jireh_synthetic_selection_integrity",
        name="jireh_synthetic_selection_freeze"),
        "src/jireh/financial_aid/migrations/0005_syntheticaidsubmission.py"),
    (_trigger("financial_aid_financialdocument", "jireh_document_scope_guard",
        name="jireh_document_metadata_guard"),
        "src/jireh/financial_aid/migrations/0007_financialdocument_lifecycle.py"),
    (_trigger("financial_aid_syntheticconsentreceipt", "jireh_syn_consent_guard"),
        "src/jireh/financial_aid/migrations/0017_synthetic_consent_receipts.py"),
    (_trigger("financial_aid_syntheticpendingpayment", "jireh_pending_consent_guard", trigger_type=23),
        "src/jireh/financial_aid/migrations/0018_bind_pending_payment_consent.py"),
    (_trigger("financial_aid_syntheticpendingpayment", "jireh_synthetic_pending_payment_guard"),
        "src/jireh/financial_aid/migrations/0016_synthetic_pending_payment.py"),
    (_trigger("financial_aid_syntheticquestionnairedraft", "jireh_syn_questionnaire_guard", trigger_type=23),
        "src/jireh/financial_aid/migrations/0008_synthetic_questionnaire.py"),
    (_trigger("financial_aid_syntheticcontributorevidence", "jireh_private_contributor_immutable", trigger_type=27),
        "src/jireh/financial_aid/migrations/0027_private_contributor_evidence.py"),
    (_trigger("financial_aid_syntheticcontributorevidencereview", "jireh_private_contributor_review_scope", trigger_type=7),
        "src/jireh/financial_aid/migrations/0028_private_contributor_review.py"),
    (_trigger("financial_aid_syntheticcontributorreconciliation", "jireh_private_contributor_immutable",
        name="jireh_private_reconciliation_immutable", trigger_type=27),
        "src/jireh/financial_aid/migrations/0034_private_contributor_reconciliation.py"),
    (_trigger("financial_aid_syntheticcontributorevidencereview", "jireh_private_contributor_immutable",
        name="jireh_private_contributor_review_immutable", trigger_type=27),
        "src/jireh/financial_aid/migrations/0028_private_contributor_review.py"),
)

APPROVED_BASELINE_TRIGGERS = tuple(trigger for trigger, _ in BASELINE_TRIGGER_SOURCES)

GUARD_ROUTINES = (
    *(GuardRoutine(signature.removeprefix(SCHEMA + ".").removesuffix("()"))
      for signature in dict.fromkeys(trigger.routine_signature for trigger in CORE_TRIGGERS)),
    GuardRoutine("jireh_validate_final_snapshot", ("public.financial_aid_syntheticfinalsubmission",), "void"),
    GuardRoutine("jireh_amendment_scope", ("uuid", "boolean"), "integer"),
    GuardRoutine("jireh_amendment_base_created", ("uuid", "integer"), TIMESTAMP, "sql"),
    GuardRoutine("jireh_amendment_family", ("uuid", "uuid", "integer", TIMESTAMP, TIMESTAMP), "boolean", "sql"),
    GuardRoutine("jireh_amendment_reviewer", ("uuid", "uuid", "integer"), "boolean", "sql"),
)
