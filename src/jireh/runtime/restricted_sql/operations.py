"""Isolated reviewed transition SQL source. Does not connect to PostgreSQL.

These functions enforce relational transitions on the caller's connection.
Authorized Python services remain responsible for full_clean(), authenticating
AES-GCM payloads and calculating need/assessment results before invocation.
No function accepts an arbitrary row, table name, column map or audit metadata.
"""
from dataclasses import dataclass, replace
from textwrap import dedent

from ..restricted_transition_contract import DURABLE_CUSTOMER_ROLE_PREFIX


@dataclass(frozen=True)
class Routine:
    name: str
    arguments: tuple[tuple[str, str], ...]
    result_type: str
    body: str
    language: str = "plpgsql"
    security_definer: bool = True
    volatility: str = "v"
    set_returning: bool = False
    provenance: str = "operations.py"

    @property
    def signature(self):
        return f"public.{self.name}({','.join(kind for _, kind in self.arguments)})"


def operation(name, arguments, body, result_type="uuid"):
    return Routine("jireh_restricted_" + name + "_v1", tuple(arguments), result_type, dedent(body))


T = "timestamp with time zone"
ZERO = "00000000-0000-0000-0000-000000000000"

# These source fragments become literal, reviewable function bodies in the SQL
# artifact. They are not dynamic SQL and cannot be selected by a caller.
FAMILY_DECLARATIONS = """
    v_final public.financial_aid_syntheticfinalsubmission;
    v_app public.financial_aid_aidapplication;
    v_grant public.schools_householdaccess;
    v_grant_id uuid; v_grant_epoch timestamptz; v_base integer;
    v_now timestamptz;
"""


def family_locks(require_open="true"):
    return """
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted submitted scope unavailable';
    END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted school unavailable';
    END IF;
    SELECT * INTO v_grant FROM public.schools_householdaccess
      WHERE id=v_grant_id AND household_id=v_app.household_id AND user_id=p_actor_id
        AND is_active AND updated_at=v_grant_epoch FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted family authority changed';
    END IF;
    PERFORM 1 FROM public.auth_user u WHERE u.id=p_actor_id AND u.is_active AND NOT u.is_staff AND NOT u.is_superuser
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess x WHERE x.user_id=u.id AND x.is_active)
      FOR UPDATE OF u;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted nonprivileged family account required';
    END IF;
    v_base := public.jireh_amendment_scope(v_final.id,""" + require_open + """);
    v_now := pg_catalog.clock_timestamp();
    IF NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,v_grant.updated_at,v_now) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted family authority changed';
    END IF;
"""


def _durable_tax_pack_inventory(*, frozen_source=False):
    source_filter = "AND v_source_documents ? d.id::text" if frozen_source else ""
    return f"""EXISTS (
        SELECT 1 FROM public.financial_aid_synthetictaxpackadmission t
        JOIN public.schools_syntheticfinancialscopeadmission admission ON admission.id=t.scope_id
        WHERE t.application_id=v_app.id AND t.revoked_at IS NULL AND admission.revoked_at IS NULL
        AND admission.school_id=v_app.school_id AND admission.household_id=v_app.household_id
        AND admission.academic_year_id=v_app.academic_year_id
        AND (SELECT count(*)=count(DISTINCT d.sha256)
              AND bool_and(d.school_id=v_app.school_id AND d.household_id=v_app.household_id
                           AND d.detected_media_type='application/pdf')
              AND pg_catalog.jsonb_object_agg(d.sha256,d.byte_count)=t.inventory
             FROM public.financial_aid_financialdocument d WHERE d.application_id=v_app.id
              AND d.category='FICTIONAL_TAX_WAGE' AND d.state='ACTIVE' {source_filter})
    )"""


OPERATIONS = [
operation("redeem_household", (
    ("p_actor_id", "integer"), ("p_school_id", "uuid"), ("p_household_id", "uuid"),
    ("p_invitation_token", "text"), ("p_mailbox_token", "text")), r"""
DECLARE v_invitation public.schools_householdinvitation;
    v_proof public.schools_mailboxchallenge; v_grant_id uuid; v_now timestamptz;
BEGIN
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed'
       OR p_actor_id IS NULL OR p_actor_id<=0
       OR p_school_id IS NULL OR p_school_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_household_id IS NULL OR p_household_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_invitation_token IS NULL OR pg_catalog.octet_length(p_invitation_token)<>64
       OR p_invitation_token !~ '^[A-Za-z0-9_-]{64}$'
       OR p_mailbox_token IS NULL OR pg_catalog.octet_length(p_mailbox_token)<>64
       OR p_mailbox_token !~ '^[A-Za-z0-9_-]{64}$' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    PERFORM 1 FROM public.schools_school WHERE id=p_school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    PERFORM 1 FROM public.auth_user WHERE id=p_actor_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    -- Use a new READ COMMITTED statement snapshot after the account lock. A
    -- competing first grant at another school may have committed while waiting.
    PERFORM 1 FROM public.auth_user u WHERE u.id=p_actor_id
      AND u.is_active AND NOT u.is_staff AND NOT u.is_superuser
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess x WHERE x.user_id=u.id AND x.is_active)
      AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess x WHERE x.user_id=u.id);
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    PERFORM 1 FROM public.schools_household
      WHERE id=p_household_id AND school_id=p_school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    SELECT * INTO v_invitation FROM public.schools_householdinvitation
      WHERE school_id=p_school_id AND household_id=p_household_id
        AND token_digest=pg_catalog.encode(pg_catalog.sha256(
            pg_catalog.convert_to(p_invitation_token,'UTF8')),'hex') FOR UPDATE;
    IF NOT FOUND OR v_invitation.revoked_at IS NOT NULL OR v_invitation.redeemed_at IS NOT NULL
       OR v_invitation.redeemed_by_id IS NOT NULL THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    SELECT * INTO v_proof FROM public.schools_mailboxchallenge
      WHERE user_id=p_actor_id AND email=v_invitation.email
        AND token_digest=pg_catalog.encode(pg_catalog.sha256(
            pg_catalog.convert_to(p_mailbox_token,'UTF8')),'hex') FOR UPDATE;
    IF NOT FOUND OR v_proof.consumed_at IS NOT NULL THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    IF v_invitation.expires_at<=v_now OR v_proof.expires_at<=v_now THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted invitation unavailable';
    END IF;
    v_grant_id:=pg_catalog.gen_random_uuid();
    INSERT INTO public.schools_householdaccess
      (id,created_at,updated_at,household_id,user_id,is_active)
      VALUES(v_grant_id,v_now,v_now,p_household_id,p_actor_id,true);
    UPDATE public.schools_householdinvitation
      SET redeemed_at=v_now,redeemed_by_id=p_actor_id,updated_at=v_now WHERE id=v_invitation.id;
    UPDATE public.schools_mailboxchallenge
      SET consumed_at=v_now,updated_at=v_now WHERE id=v_proof.id;
    INSERT INTO public.schools_schoolinvitationevent
      (id,created_at,updated_at,school_id,invitation_id,actor_user_id,action)
      VALUES(pg_catalog.gen_random_uuid(),v_now,v_now,p_school_id,v_invitation.id,p_actor_id,'REDEEMED');
    RETURN v_grant_id;
END;
"""),
operation("lock_authority", (("p_actor_id", "integer"), ("p_school_id", "uuid"), ("p_authority", "text")), r"""
DECLARE v_code text; v_model text; v_app_label text:='financial_aid';
    v_permission integer; v_direct_only boolean:=false;
BEGIN
    CASE p_authority
      WHEN 'NEED_DECISION' THEN
        v_code:='add_fictionalneeddecision'; v_model:='fictionalneeddecision'; v_direct_only:=true;
      WHEN 'AMENDMENT_REVIEW' THEN
        v_code:='review_synthetic_submission_amendment'; v_model:='syntheticamendmentdecision';
      WHEN 'CONFIGURE_POLICY' THEN
        v_code:='configure_synthetic_aid_policy'; v_model:='syntheticaidpolicyrevision';
      WHEN 'ASSESS_SUBMITTED' THEN
        v_code:='assess_synthetic_submitted_aid'; v_model:='syntheticsubmittedassessment';
      WHEN 'DECIDE_STUDENT' THEN
        v_code:='decide_synthetic_student_aid'; v_model:='syntheticstudentaiddecision';
      WHEN 'CONTRIBUTOR_REVIEW' THEN
        v_code:='view_fictionalcontributorexception'; v_model:='fictionalcontributorexception';
        v_app_label:='schools'; v_direct_only:=true;
      WHEN 'PRIVATE_CONTRIBUTOR_REVIEW' THEN
        v_code:='review_private_contributor_evidence'; v_model:='syntheticcontributorevidencereview';
        v_direct_only:=true;
      ELSE RETURN false;
    END CASE;
    PERFORM 1 FROM public.schools_school WHERE id=p_school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.schools_schoolstaffaccess
      WHERE school_id=p_school_id AND user_id=p_actor_id AND is_active AND role='AID_DIRECTOR'
      ORDER BY id FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.auth_user WHERE id=p_actor_id AND is_active
      AND (v_direct_only OR NOT is_superuser) FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT p.id INTO v_permission FROM public.auth_permission p
      JOIN public.django_content_type ct ON ct.id=p.content_type_id
      WHERE p.codename=v_code AND ct.app_label=v_app_label AND ct.model=v_model FOR UPDATE OF p;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.auth_user_user_permissions WHERE user_id=p_actor_id ORDER BY id FOR UPDATE;
    PERFORM 1 FROM public.auth_user_groups WHERE user_id=p_actor_id ORDER BY id FOR UPDATE;
    PERFORM 1 FROM public.auth_group_permissions gp WHERE gp.group_id IN (
      SELECT group_id FROM public.auth_user_groups WHERE user_id=p_actor_id) ORDER BY gp.id FOR UPDATE;
    RETURN EXISTS (SELECT 1 FROM public.auth_user_user_permissions
        WHERE user_id=p_actor_id AND permission_id=v_permission)
      OR (NOT v_direct_only AND EXISTS (SELECT 1 FROM public.auth_user_groups ug
        JOIN public.auth_group_permissions gp ON gp.group_id=ug.group_id
        WHERE ug.user_id=p_actor_id AND gp.permission_id=v_permission));
END;
""", "boolean"),
operation("private_contributor_hold", (
    ("p_actor_id", "integer"), ("p_application_id", "uuid")), r"""
BEGIN
    -- Disclose only a reason-free hold, never contributor identity or contents.
    IF NOT EXISTS (
        SELECT 1 FROM public.financial_aid_aidapplication a
        JOIN public.schools_school s ON s.id=a.school_id AND s.is_active
        JOIN public.schools_household h ON h.id=a.household_id AND h.school_id=s.id AND h.is_active
        JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=s.id
        JOIN public.auth_user u ON u.id=p_actor_id AND u.is_active AND NOT u.is_staff AND NOT u.is_superuser
        WHERE a.id=p_application_id AND NOT EXISTS (
            SELECT 1 FROM public.auth_user_groups ug WHERE ug.user_id=u.id)
          AND (
            (EXISTS (SELECT 1 FROM public.schools_householdaccess g
                WHERE g.household_id=h.id AND g.user_id=u.id AND g.is_active)
             AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions up WHERE up.user_id=u.id)
             AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess st WHERE st.user_id=u.id AND st.is_active))
            OR EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess st
                WHERE st.school_id=s.id AND st.user_id=u.id AND st.is_active AND st.role='AID_DIRECTOR')
          )
    ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor hold scope unavailable';
    END IF;
    RETURN EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorevidence
        WHERE application_id=p_application_id)
        OR (pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
            AND EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorgrant
                        WHERE application_id=p_application_id));
END;
""", "boolean"),
operation("submit", (
    ("p_snapshot_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"),
    ("p_application_id", "uuid"), ("p_consent_id", "uuid"), ("p_settlement_id", "uuid"),
    ("p_questionnaire_id", "uuid"), ("p_questionnaire_revision", "integer"), ("p_review_digest", "text"),
    ("p_plan_id", "uuid"), ("p_evidence_ciphertext", "bytea")), r"""
DECLARE v_app public.financial_aid_aidapplication; v_grant public.schools_householdaccess;
    v_consent public.financial_aid_syntheticconsentreceipt;
    v_questionnaire public.financial_aid_syntheticquestionnairedraft;
    v_prior public.financial_aid_syntheticfinalsubmission; v_plan uuid;
    v_selections jsonb; v_documents jsonb; v_now timestamptz;
BEGIN
    IF p_snapshot_id IS NULL OR p_snapshot_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_review_digest IS NULL OR p_review_digest !~ '^[0-9a-f]{64}$'
       OR p_evidence_ciphertext IS NULL OR octet_length(p_evidence_ciphertext) NOT BETWEEN 29 AND 65564 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted submission input invalid';
    END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted application unavailable'; END IF;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted school unavailable'; END IF;
    SELECT * INTO v_consent FROM public.financial_aid_syntheticconsentreceipt
      WHERE id=p_consent_id AND application_id=v_app.id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted consent unavailable'; END IF;
    SELECT * INTO v_grant FROM public.schools_householdaccess
      WHERE id=v_consent.grant_id AND household_id=v_app.household_id AND user_id=p_actor_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted family authority unavailable'; END IF;
    PERFORM 1 FROM public.auth_user u WHERE u.id=p_actor_id AND u.is_active AND NOT u.is_staff AND NOT u.is_superuser
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess x WHERE x.user_id=u.id AND x.is_active)
      FOR UPDATE OF u;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted family account unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id FOR UPDATE;
    IF public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor review pending';
    END IF;
    IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
       AND (EXISTS (SELECT 1 FROM public.financial_aid_synthetictaxpackadmission WHERE application_id=v_app.id)
            OR EXISTS (SELECT 1 FROM public.financial_aid_financialdocument
                        WHERE application_id=v_app.id AND category='FICTIONAL_TAX_WAGE' AND state='ACTIVE'))
       AND NOT """ + _durable_tax_pack_inventory() + r""" THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable tax pack inventory unavailable';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticfinalsubmission WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.application_id,v_prior.actor_user_id,v_prior.consent_id,v_prior.settlement_id,
               v_prior.questionnaire_id,v_prior.questionnaire_revision,v_prior.review_digest,v_prior.plan_id,v_prior.evidence_ciphertext)
           IS DISTINCT FROM ROW(p_snapshot_id,p_application_id,p_actor_id,p_consent_id,p_settlement_id,
               p_questionnaire_id,p_questionnaire_revision,p_review_digest,p_plan_id,p_evidence_ciphertext)
           OR v_app.status<>'SUBMITTED' OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticfinalsubmissionaudit
             WHERE submission_id=v_prior.id AND actor_user_id=p_actor_id) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted submission action conflict';
        END IF;
        -- Revalidate live retry gates while preserving the accepted pinned plan.
        -- The insertion validator intentionally requires the latest plan and
        -- therefore cannot be reused after a later plan has been published.
        PERFORM 1 FROM public.financial_aid_aidapplication a
        JOIN public.schools_household h ON h.id=a.household_id AND h.school_id=a.school_id
        JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
        JOIN public.financial_aid_syntheticquestionnairedraft q ON q.application_id=a.id
        JOIN public.financial_aid_syntheticconsentreceipt c ON c.id=v_prior.consent_id AND c.application_id=a.id
        JOIN public.financial_aid_syntheticconsentreceipt cc ON cc.id=c.collection_id
        JOIN public.financial_aid_syntheticapplicationreview r ON r.id=c.review_id AND r.questionnaire_id=q.id
        JOIN public.financial_aid_syntheticpendingpayment p ON p.application_id=a.id AND p.consent_receipt_id=c.id
        JOIN public.financial_aid_syntheticprepaymenthandoff ph ON ph.id=p.handoff_id AND ph.confirmation_id=r.id
        JOIN public.financial_aid_syntheticintakewindow w ON w.id=p.intake_window_id AND w.academic_year_id=y.id
        JOIN public.financial_aid_syntheticpaymentevent e ON e.attempt_id=p.id AND e.id=v_prior.settlement_id
        WHERE a.id=v_app.id AND a.status='SUBMITTED' AND h.is_active
          AND q.id=v_prior.questionnaire_id AND q.revision=v_prior.questionnaire_revision
          AND q.ciphertext=v_prior.questionnaire_ciphertext
          AND c.grant_id=v_grant.id AND c.grant_epoch=v_grant.updated_at AND c.withdrawn_at IS NULL
          AND cc.application_id=a.id AND cc.grant_id=v_grant.id AND cc.grant_epoch=v_grant.updated_at
          AND cc.review_id IS NULL AND cc.withdrawn_at IS NULL
          AND c.use_version='jireh-financial-aid-consent-v1' AND cc.use_version=c.use_version
          AND c.use_digest='098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff' AND cc.use_digest=c.use_digest
          AND c.accuracy_version='jireh-accuracy-attestation-v1'
          AND c.accuracy_digest='429e0891b0a08dc33d54a8edf2c8aa47fe4fcc954f8d4ea948109d581c20a6e2'
          AND NOT EXISTS (SELECT 1 FROM public.schools_granttransitionevent ge
              WHERE ge.grant_kind='HOUSEHOLD' AND ge.grant_id=v_grant.id AND ge.created_at>cc.created_at)
          AND r.questionnaire_revision=q.revision AND r.state_digest=v_prior.review_digest
          AND r.actor_user_id=p_actor_id AND r.disclosure_version='fictional-review-v1'
          AND p.invalidated_at IS NULL AND p.fee_amount_cents=5500 AND p.fee_currency='USD'
          AND p.fee_obligation_key='jireh:household-application-fee:v1:' || a.id::text
          AND p.created_at>=w.opens_at AND p.created_at<w.closes_at
          AND pg_catalog.clock_timestamp()>=w.opens_at AND pg_catalog.clock_timestamp()<w.closes_at
          AND w.version=(SELECT MAX(version) FROM public.financial_aid_syntheticintakewindow WHERE academic_year_id=y.id)
          AND e.kind='SETTLED' AND e.amount_cents=5500 AND e.currency='USD'
          AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticpaymentevent rev WHERE rev.original_id=e.id)
          AND 1=(SELECT COUNT(*) FROM public.financial_aid_syntheticpaymentevent ev
              JOIN public.financial_aid_syntheticpendingpayment ep ON ep.id=ev.attempt_id
              WHERE ep.application_id=a.id AND ev.kind='SETTLED')
          AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception marker
              WHERE marker.application_id=a.id AND NOT EXISTS (
                  SELECT 1 FROM public.schools_fictionalcontributordecision decision WHERE decision.marker_id=marker.id));
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted submission retry evidence changed';
        END IF;
        RETURN v_prior.id;
    END IF;
    IF v_app.status<>'DRAFT' OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticfinalsubmission WHERE application_id=v_app.id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted submission requires current draft';
    END IF;
    SELECT * INTO v_questionnaire FROM public.financial_aid_syntheticquestionnairedraft
      WHERE application_id=v_app.id AND id=p_questionnaire_id AND revision=p_questionnaire_revision;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted questionnaire changed'; END IF;
    SELECT id INTO v_plan FROM public.financial_aid_fictionalschoolplanrevision
      WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id ORDER BY revision DESC LIMIT 1;
    IF v_plan IS DISTINCT FROM p_plan_id THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted plan changed';
    END IF;
    SELECT jsonb_agg(id::text ORDER BY id::text) INTO v_selections
      FROM public.financial_aid_aidapplicationstudent WHERE application_id=v_app.id AND removed_at IS NULL;
    SELECT jsonb_agg(id::text ORDER BY id::text) INTO v_documents
      FROM public.financial_aid_financialdocument WHERE application_id=v_app.id AND state='ACTIVE';
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticfinalsubmission
      (id,created_at,updated_at,action_id,application_id,actor_user_id,consent_id,settlement_id,questionnaire_id,
       questionnaire_revision,review_digest,questionnaire_ciphertext,evidence_ciphertext,selection_ids,document_ids,plan_id)
      VALUES(p_snapshot_id,v_now,v_now,p_action_id,v_app.id,p_actor_id,v_consent.id,p_settlement_id,v_questionnaire.id,
       v_questionnaire.revision,p_review_digest,v_questionnaire.ciphertext,p_evidence_ciphertext,v_selections,v_documents,v_plan);
    INSERT INTO public.financial_aid_syntheticfinalsubmissionaudit(id,created_at,updated_at,submission_id,actor_user_id)
      VALUES(pg_catalog.gen_random_uuid(),v_now,v_now,p_snapshot_id,p_actor_id);
    UPDATE public.financial_aid_aidapplication SET status='SUBMITTED',updated_at=v_now WHERE id=v_app.id;
    RETURN p_snapshot_id;
END;
"""),
]

OPERATIONS.append(operation("amend_collect", (
    ("p_receipt_id", "uuid"), ("p_action_id", "uuid"), ("p_submission_id", "uuid"),
    ("p_actor_id", "integer"), ("p_grant_id", "uuid"), ("p_expected_grant_epoch", T)),
    "DECLARE " + FAMILY_DECLARATIONS + " v_prior public.financial_aid_syntheticamendmentreceipt;\nBEGIN\n"
    "    v_grant_id:=p_grant_id; v_grant_epoch:=p_expected_grant_epoch;\n" + family_locks("false") + r"""
    IF p_receipt_id IS NULL OR p_receipt_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted collection identity invalid';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticamendmentreceipt WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.actor_user_id,v_prior.grant_id,v_prior.grant_epoch,v_prior.purpose)
           IS DISTINCT FROM ROW(p_receipt_id,v_final.id,p_actor_id,v_grant.id,v_grant.updated_at,'COLLECTION'::varchar)
           OR v_prior.withdrawn_at IS NOT NULL
           OR NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,v_grant.updated_at,v_prior.created_at) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted collection action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    PERFORM public.jireh_amendment_scope(v_final.id,true);
    INSERT INTO public.financial_aid_syntheticamendmentreceipt
      (id,created_at,updated_at,action_id,submission_id,purpose,actor_user_id,grant_id,grant_epoch,base_version,
       collection_id,proposal_id,review_digest,use_version,use_digest,accuracy_version,accuracy_digest,reason_ciphertext,withdrawn_at)
      VALUES(p_receipt_id,v_now,v_now,p_action_id,v_final.id,'COLLECTION',p_actor_id,v_grant.id,v_grant.updated_at,NULL,
       NULL,NULL,'','jireh-financial-aid-consent-v1','098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff',
       '','',''::bytea,NULL);
    RETURN p_receipt_id;
END;
"""))

OPERATIONS.append(operation("amend_propose", (
    ("p_proposal_id", "uuid"), ("p_action_id", "uuid"), ("p_submission_id", "uuid"), ("p_actor_id", "integer"),
    ("p_collection_id", "uuid"), ("p_expected_base_version", "integer"), ("p_expected_base_decision_id", "uuid"),
    ("p_review_digest", "text"), ("p_answers_ciphertext", "bytea"), ("p_evidence_ciphertext", "bytea")),
    "DECLARE " + FAMILY_DECLARATIONS + """
    v_collection public.financial_aid_syntheticamendmentreceipt;
    v_prior public.financial_aid_syntheticamendmentproposal; v_base_decision uuid;
BEGIN
    SELECT * INTO v_collection FROM public.financial_aid_syntheticamendmentreceipt
      WHERE id=p_collection_id AND submission_id=p_submission_id AND purpose='COLLECTION' AND actor_user_id=p_actor_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted collection unavailable'; END IF;
    v_grant_id:=v_collection.grant_id; v_grant_epoch:=v_collection.grant_epoch;
""" + family_locks("false") + r"""
    SELECT * INTO v_collection FROM public.financial_aid_syntheticamendmentreceipt WHERE id=p_collection_id;
    IF v_collection.withdrawn_at IS NOT NULL OR NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,
       v_grant.updated_at,v_collection.created_at)
       OR v_collection.use_version<>'jireh-financial-aid-consent-v1'
       OR v_collection.use_digest<>'098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff'
       OR p_expected_base_version IS NULL OR p_expected_base_version<1 OR p_expected_base_version>v_base
       OR public.jireh_amendment_base_created(v_final.id,p_expected_base_version) IS NULL THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted proposal source changed';
    END IF;
    SELECT id INTO v_base_decision FROM public.financial_aid_syntheticamendmentdecision
      WHERE submission_id=v_final.id AND outcome='APPROVED' AND applied_version=p_expected_base_version;
    IF v_base_decision IS DISTINCT FROM p_expected_base_decision_id
       OR p_proposal_id IS NULL OR p_proposal_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted proposal binding changed';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticamendmentproposal WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.collection_id,v_prior.base_version,v_prior.base_decision_id,
               v_prior.review_digest,v_prior.answers_ciphertext,v_prior.evidence_ciphertext)
           IS DISTINCT FROM ROW(p_proposal_id,v_final.id,v_collection.id,p_expected_base_version,v_base_decision,
               p_review_digest,p_answers_ciphertext,p_evidence_ciphertext) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted proposal action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_base:=public.jireh_amendment_scope(v_final.id,true);
    IF v_base IS DISTINCT FROM p_expected_base_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted proposal base changed';
    END IF;
    INSERT INTO public.financial_aid_syntheticamendmentproposal
      (id,created_at,updated_at,action_id,submission_id,collection_id,base_version,base_decision_id,review_digest,
       answers_ciphertext,evidence_ciphertext,selection_ids,document_ids)
      VALUES(p_proposal_id,v_now,v_now,p_action_id,v_final.id,v_collection.id,v_base,v_base_decision,p_review_digest,
       p_answers_ciphertext,p_evidence_ciphertext,v_final.selection_ids,v_final.document_ids);
    RETURN p_proposal_id;
END;
"""))

OPERATIONS.append(operation("amend_correct", (
    ("p_receipt_id", "uuid"), ("p_action_id", "uuid"), ("p_submission_id", "uuid"), ("p_actor_id", "integer"),
    ("p_grant_id", "uuid"), ("p_expected_grant_epoch", T), ("p_proposal_id", "uuid"),
    ("p_expected_review_digest", "text"), ("p_reason_ciphertext", "bytea")),
    "DECLARE " + FAMILY_DECLARATIONS + """
    v_proposal public.financial_aid_syntheticamendmentproposal;
    v_collection public.financial_aid_syntheticamendmentreceipt;
    v_prior public.financial_aid_syntheticamendmentreceipt;
BEGIN
    v_grant_id:=p_grant_id; v_grant_epoch:=p_expected_grant_epoch;
""" + family_locks("false") + r"""
    SELECT * INTO v_proposal FROM public.financial_aid_syntheticamendmentproposal
      WHERE id=p_proposal_id AND submission_id=v_final.id;
    IF NOT FOUND OR v_proposal.review_digest IS DISTINCT FROM p_expected_review_digest
       OR p_receipt_id IS NULL
       OR p_receipt_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted correction proposal changed';
    END IF;
    SELECT * INTO v_collection FROM public.financial_aid_syntheticamendmentreceipt
      WHERE id=v_proposal.collection_id AND submission_id=v_final.id AND purpose='COLLECTION'
        AND actor_user_id=p_actor_id AND grant_id=v_grant.id AND grant_epoch=v_grant.updated_at
        AND withdrawn_at IS NULL AND use_version='jireh-financial-aid-consent-v1'
        AND use_digest='098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff';
    IF NOT FOUND OR NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,
       v_grant.updated_at,v_collection.created_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted correction collection changed';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticamendmentreceipt WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.purpose,v_prior.actor_user_id,v_prior.grant_id,v_prior.grant_epoch,
               v_prior.base_version,v_prior.collection_id,v_prior.proposal_id,v_prior.review_digest,v_prior.reason_ciphertext)
           IS DISTINCT FROM ROW(p_receipt_id,v_final.id,'CORRECTION_REQUEST'::varchar,p_actor_id,v_grant.id,v_grant.updated_at,
               v_proposal.base_version,v_collection.id,v_proposal.id,p_expected_review_digest,p_reason_ciphertext)
           OR v_prior.withdrawn_at IS NOT NULL OR NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,
               v_grant.updated_at,v_prior.created_at) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted correction action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_base:=public.jireh_amendment_scope(v_final.id,true);
    IF v_proposal.base_version IS DISTINCT FROM v_base THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted correction base changed';
    END IF;
    INSERT INTO public.financial_aid_syntheticamendmentreceipt
      (id,created_at,updated_at,action_id,submission_id,purpose,actor_user_id,grant_id,grant_epoch,base_version,
       collection_id,proposal_id,review_digest,use_version,use_digest,accuracy_version,accuracy_digest,reason_ciphertext,withdrawn_at)
      VALUES(p_receipt_id,v_now,v_now,p_action_id,v_final.id,'CORRECTION_REQUEST',p_actor_id,v_grant.id,v_grant.updated_at,v_base,
       v_proposal.collection_id,v_proposal.id,v_proposal.review_digest,'jireh-financial-aid-consent-v1',
       '098edcffb11db892939ff61b48f0c951eca976f35562a815f4b6604b302ddeff','jireh-accuracy-attestation-v1',
       '429e0891b0a08dc33d54a8edf2c8aa47fe4fcc954f8d4ea948109d581c20a6e2',p_reason_ciphertext,NULL);
    RETURN p_receipt_id;
END;
"""))

OPERATIONS.append(operation("amend_request_withdraw", (
    ("p_receipt_id", "uuid"), ("p_action_id", "uuid"), ("p_submission_id", "uuid"), ("p_actor_id", "integer"),
    ("p_grant_id", "uuid"), ("p_expected_grant_epoch", T), ("p_expected_base_version", "integer"), ("p_reason_ciphertext", "bytea")),
    "DECLARE " + FAMILY_DECLARATIONS + " v_prior public.financial_aid_syntheticamendmentreceipt;\nBEGIN\n"
    "    v_grant_id:=p_grant_id; v_grant_epoch:=p_expected_grant_epoch;\n" + family_locks("false") + r"""
    IF p_expected_base_version IS NULL OR p_expected_base_version<1 OR p_receipt_id IS NULL
       OR p_receipt_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted withdrawal source changed';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticamendmentreceipt WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.purpose,v_prior.actor_user_id,v_prior.grant_id,v_prior.grant_epoch,
               v_prior.base_version,v_prior.reason_ciphertext)
           IS DISTINCT FROM ROW(p_receipt_id,v_final.id,'WITHDRAWAL_REQUEST'::varchar,p_actor_id,v_grant.id,v_grant.updated_at,
               p_expected_base_version,p_reason_ciphertext) OR v_prior.withdrawn_at IS NOT NULL
           OR NOT public.jireh_amendment_family(v_final.id,v_grant.id,p_actor_id,v_grant.updated_at,v_prior.created_at) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted withdrawal action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_base:=public.jireh_amendment_scope(v_final.id,true);
    IF v_base IS DISTINCT FROM p_expected_base_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted withdrawal base changed';
    END IF;
    INSERT INTO public.financial_aid_syntheticamendmentreceipt
      (id,created_at,updated_at,action_id,submission_id,purpose,actor_user_id,grant_id,grant_epoch,base_version,
       collection_id,proposal_id,review_digest,use_version,use_digest,accuracy_version,accuracy_digest,reason_ciphertext,withdrawn_at)
      VALUES(p_receipt_id,v_now,v_now,p_action_id,v_final.id,'WITHDRAWAL_REQUEST',p_actor_id,v_grant.id,v_grant.updated_at,v_base,
       NULL,NULL,'','','','','',p_reason_ciphertext,NULL);
    RETURN p_receipt_id;
END;
"""))

OPERATIONS.append(operation("amend_decide", (
    ("p_decision_id", "uuid"), ("p_action_id", "uuid"), ("p_request_id", "uuid"), ("p_reviewer_id", "integer"),
    ("p_reviewer_grant_id", "uuid"), ("p_expected_base_version", "integer"), ("p_outcome", "text"), ("p_reason_ciphertext", "bytea")), r"""
DECLARE v_request public.financial_aid_syntheticamendmentreceipt;
    v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_grant public.schools_schoolstaffaccess; v_prior public.financial_aid_syntheticamendmentdecision;
    v_base integer; v_applied integer; v_now timestamptz;
BEGIN
    SELECT * INTO v_request FROM public.financial_aid_syntheticamendmentreceipt WHERE id=p_request_id;
    IF NOT FOUND OR v_request.purpose NOT IN ('CORRECTION_REQUEST','WITHDRAWAL_REQUEST') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted amendment request unavailable';
    END IF;
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=v_request.submission_id;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_reviewer_id,v_app.school_id,'AMENDMENT_REVIEW') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted amendment authority unavailable';
    END IF;
    SELECT * INTO v_grant FROM public.schools_schoolstaffaccess WHERE id=p_reviewer_grant_id
      AND school_id=v_app.school_id AND user_id=p_reviewer_id AND is_active AND role='AID_DIRECTOR';
    IF NOT FOUND OR v_request.actor_user_id=p_reviewer_id OR v_final.actor_user_id=p_reviewer_id
       OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_reviewer_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted amendment reviewer required';
    END IF;
    PERFORM 1 FROM public.schools_householdaccess WHERE id=v_request.grant_id FOR UPDATE;
    PERFORM 1 FROM public.auth_user WHERE id=v_request.actor_user_id FOR UPDATE;
    IF p_outcome IS NULL OR p_outcome NOT IN ('APPROVED','REJECTED')
       OR p_expected_base_version IS DISTINCT FROM v_request.base_version
       OR p_decision_id IS NULL OR p_decision_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted amendment decision input invalid';
    END IF;
    v_base:=public.jireh_amendment_scope(v_final.id,false);
    SELECT * INTO v_prior FROM public.financial_aid_syntheticamendmentdecision WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.request_id,v_prior.reviewer_user_id,v_prior.reviewer_grant_id,v_prior.outcome,v_prior.reason_ciphertext)
           IS DISTINCT FROM ROW(p_decision_id,v_request.id,p_reviewer_id,v_grant.id,p_outcome::varchar,p_reason_ciphertext) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted amendment decision action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    IF p_outcome='APPROVED' THEN
        v_base:=public.jireh_amendment_scope(v_final.id,true);
        IF v_base IS DISTINCT FROM p_expected_base_version THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted amendment decision base changed';
        END IF;
        v_applied:=v_base+1;
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticamendmentdecision
      (id,created_at,updated_at,action_id,submission_id,request_id,reviewer_user_id,reviewer_grant_id,outcome,applied_version,reason_ciphertext)
      VALUES(p_decision_id,v_now,v_now,p_action_id,v_final.id,v_request.id,p_reviewer_id,v_grant.id,p_outcome,v_applied,p_reason_ciphertext);
    RETURN p_decision_id;
END;
"""))

OPERATIONS.append(operation("amend_revoke", (("p_receipt_id", "uuid"), ("p_actor_id", "integer"),
    ("p_expected_grant_epoch", T)),
    "DECLARE " + FAMILY_DECLARATIONS + """
    p_submission_id uuid; v_receipt public.financial_aid_syntheticamendmentreceipt;
BEGIN
    SELECT * INTO v_receipt FROM public.financial_aid_syntheticamendmentreceipt WHERE id=p_receipt_id AND actor_user_id=p_actor_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted receipt unavailable'; END IF;
    p_submission_id:=v_receipt.submission_id; v_grant_id:=v_receipt.grant_id; v_grant_epoch:=p_expected_grant_epoch;
""" + family_locks("false") + r"""
    SELECT * INTO v_receipt FROM public.financial_aid_syntheticamendmentreceipt WHERE id=p_receipt_id;
    IF v_receipt.grant_epoch IS DISTINCT FROM v_grant.updated_at
       OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticamendmentdecision WHERE request_id=v_receipt.id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted receipt cannot be withdrawn';
    END IF;
    IF v_receipt.withdrawn_at IS NULL THEN
        UPDATE public.financial_aid_syntheticamendmentreceipt SET withdrawn_at=v_now,updated_at=v_now
          WHERE id=v_receipt.id AND withdrawn_at IS NULL;
    END IF;
    RETURN v_receipt.id;
END;
"""))

OPERATIONS.append(operation("need_decide", (
    ("p_decision_id", "uuid"), ("p_actor_id", "integer"), ("p_application_id", "uuid"), ("p_expected_revision", "integer"),
    ("p_questionnaire_id", "uuid"), ("p_expected_questionnaire_revision", "integer"), ("p_plan_id", "uuid"),
    ("p_expected_plan_revision", "integer"), ("p_handoff_id", "uuid"), ("p_amount_cents", "bigint"), ("p_need_cents", "bigint")), r"""
DECLARE v_app public.financial_aid_aidapplication; v_plan public.financial_aid_fictionalschoolplanrevision;
    v_questionnaire public.financial_aid_syntheticquestionnairedraft; v_prior public.financial_aid_fictionalneeddecision;
    v_revision integer; v_other numeric; v_budget numeric; v_now timestamptz;
BEGIN
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND OR NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'NEED_DECISION') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need decision authority unavailable';
    END IF;
    PERFORM 1 FROM public.schools_academicyear WHERE id=v_app.academic_year_id AND school_id=v_app.school_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need year unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id AND status='DRAFT' FOR UPDATE;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM public.schools_householdaccess
       WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted draft decision required';
    END IF;
    IF public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor review pending';
    END IF;
    SELECT * INTO v_questionnaire FROM public.financial_aid_syntheticquestionnairedraft
      WHERE id=p_questionnaire_id AND application_id=v_app.id AND revision=p_expected_questionnaire_revision;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need questionnaire changed'; END IF;
    SELECT * INTO v_plan FROM public.financial_aid_fictionalschoolplanrevision
      WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND OR v_plan.id IS DISTINCT FROM p_plan_id OR v_plan.revision IS DISTINCT FROM p_expected_plan_revision
       OR p_handoff_id IS NULL OR p_expected_revision IS NULL OR p_expected_revision<0
       OR p_amount_cents IS NULL OR p_amount_cents<0 OR p_need_cents IS NULL OR p_need_cents<0
       OR p_amount_cents>p_need_cents OR p_decision_id IS NULL
       OR p_decision_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need decision input changed';
    END IF;
    -- Both fresh writes and retries require the handed-off actor's current
    -- household authority. Python additionally authenticates review contents.
    PERFORM 1 FROM public.financial_aid_syntheticprepaymenthandoff handoff
      JOIN public.financial_aid_syntheticapplicationreview review ON review.id=handoff.confirmation_id
      JOIN public.schools_household household ON household.id=v_app.household_id
        AND household.school_id=v_app.school_id
      JOIN public.schools_householdaccess family_grant ON family_grant.household_id=household.id
        AND family_grant.user_id=review.actor_user_id
      JOIN public.auth_user family_user ON family_user.id=family_grant.user_id
      WHERE handoff.id=p_handoff_id AND review.questionnaire_id=v_questionnaire.id
        AND review.questionnaire_revision=v_questionnaire.revision AND review.disclosure_version='fictional-review-v1'
        AND household.is_active AND family_grant.is_active AND family_user.is_active
        AND NOT family_user.is_staff AND NOT family_user.is_superuser
        AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups ug WHERE ug.user_id=family_user.id)
        AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions up WHERE up.user_id=family_user.id)
        AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess staff WHERE staff.user_id=family_user.id AND staff.is_active)
        AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception marker
            WHERE marker.application_id=v_app.id AND NOT EXISTS (
                SELECT 1 FROM public.schools_fictionalcontributordecision decision WHERE decision.marker_id=marker.id))
      FOR UPDATE OF family_grant,family_user;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need handoff authority changed';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_fictionalneeddecision
      WHERE application_id=v_app.id ORDER BY revision DESC LIMIT 1;
    v_revision:=COALESCE(v_prior.revision,0);
    IF v_revision=p_expected_revision+1 AND v_prior.id=p_decision_id THEN
        IF ROW(v_prior.actor_user_id,v_prior.questionnaire_id,v_prior.questionnaire_revision,v_prior.plan_id,
               v_prior.handoff_id,v_prior.amount_cents,v_prior.need_cents)
           IS DISTINCT FROM ROW(p_actor_id,v_questionnaire.id,v_questionnaire.revision,v_plan.id,p_handoff_id,p_amount_cents,p_need_cents) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need retry conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    IF v_revision<>p_expected_revision THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need revision changed';
    END IF;
    SELECT COALESCE(SUM(x.amount_cents),0) INTO v_other FROM (
      SELECT DISTINCT ON (d.application_id) d.amount_cents FROM public.financial_aid_fictionalneeddecision d
      JOIN public.financial_aid_aidapplication a ON a.id=d.application_id
      WHERE a.school_id=v_app.school_id AND a.academic_year_id=v_app.academic_year_id AND a.id<>v_app.id
      ORDER BY d.application_id,d.revision DESC) x;
    v_budget:=(v_plan.plan_payload->>'annual_aid_budget_cents')::numeric;
    IF v_budget IS NULL OR v_other+p_amount_cents>v_budget THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted need budget exceeded';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_fictionalneeddecision
      (id,created_at,updated_at,application_id,questionnaire_id,questionnaire_revision,plan_id,receipt_id,handoff_id,
       actor_user_id,revision,amount_cents,need_cents,remaining_budget_cents,calculation_version,dataset_sha256)
      VALUES(p_decision_id,v_now,v_now,v_app.id,v_questionnaire.id,v_questionnaire.revision,v_plan.id,NULL,p_handoff_id,
       p_actor_id,v_revision+1,p_amount_cents,p_need_cents,v_budget-v_other-p_amount_cents,'fictional-regional-need-v1',
       '10dc4f12ec5be0757c04de8237e9bb4c96d3a136ade0be55add75f2418d71fae');
    RETURN p_decision_id;
END;
"""))

OPERATIONS.append(operation("income_review", (
    ("p_review_id", "uuid"), ("p_actor_id", "integer"), ("p_application_id", "uuid"),
    ("p_expected_questionnaire_revision", "integer"), ("p_expected_plan_revision", "integer"), ("p_evidence_id", "uuid")), r"""
DECLARE v_app public.financial_aid_aidapplication; v_plan public.financial_aid_fictionalschoolplanrevision;
    v_questionnaire public.financial_aid_syntheticquestionnairedraft;
    v_prior public.financial_aid_fictionalincomeevidencereview; v_now timestamptz;
BEGIN
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND OR NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'NEED_DECISION') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted income review authority unavailable';
    END IF;
    PERFORM 1 FROM public.schools_academicyear WHERE id=v_app.academic_year_id AND school_id=v_app.school_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted income year unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id AND status='DRAFT' FOR UPDATE;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM public.schools_householdaccess
        WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted income review required';
    END IF;
    SELECT * INTO v_questionnaire FROM public.financial_aid_syntheticquestionnairedraft
      WHERE application_id=v_app.id AND revision=p_expected_questionnaire_revision;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted income questionnaire changed'; END IF;
    SELECT * INTO v_plan FROM public.financial_aid_fictionalschoolplanrevision
      WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND OR v_plan.revision IS DISTINCT FROM p_expected_plan_revision
       OR p_evidence_id IS DISTINCT FROM '6255463a-c364-4c88-a32f-7f4d4eb38fa1'::uuid
       OR p_review_id IS NULL OR p_review_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted income scenario changed';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_fictionalincomeevidencereview
      WHERE questionnaire_id=v_questionnaire.id AND questionnaire_revision=v_questionnaire.revision
        AND plan_id=v_plan.id AND evidence_id=p_evidence_id;
    IF FOUND THEN
        IF v_prior.actor_user_id<>p_actor_id OR v_prior.accepted_on<>'2026-11-25'::date
           OR v_prior.reassess_on<>'2026-12-01'::date THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted income review conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_fictionalincomeevidencereview
      (id,created_at,updated_at,questionnaire_id,questionnaire_revision,plan_id,actor_user_id,evidence_id,accepted_on,reassess_on)
      VALUES(p_review_id,v_now,v_now,v_questionnaire.id,v_questionnaire.revision,v_plan.id,p_actor_id,p_evidence_id,
       '2026-11-25'::date,'2026-12-01'::date);
    RETURN p_review_id;
END;
"""))

OPERATIONS.append(operation("contributor_decide", (
    ("p_decision_id", "uuid"), ("p_actor_id", "integer"), ("p_application_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_outcome", "text")), r"""
DECLARE v_app public.financial_aid_aidapplication; v_school uuid; v_marker uuid;
    v_prior public.schools_fictionalcontributordecision; v_now timestamptz;
BEGIN
    IF p_decision_id IS NULL OR p_decision_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_outcome IS NULL OR p_outcome NOT IN ('alternate_evidence_accepted','contributor_exception_approved') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor decision input invalid';
    END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor application unavailable';
    END IF;
    v_school:=v_app.school_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_school,'CONTRIBUTOR_REVIEW') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor authority unavailable';
    END IF;
    SELECT a.* INTO v_app FROM public.financial_aid_aidapplication a
      JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
      JOIN public.schools_household h ON h.id=a.household_id AND h.school_id=a.school_id
      WHERE a.id=p_application_id AND a.school_id=v_school AND a.academic_year_id=p_academic_year_id
        AND a.status='DRAFT' AND h.is_active FOR UPDATE OF a;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor draft scope changed';
    END IF;
    SELECT id INTO v_marker FROM public.schools_fictionalcontributorexception WHERE application_id=v_app.id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor marker unavailable';
    END IF;
    SELECT * INTO v_prior FROM public.schools_fictionalcontributordecision WHERE marker_id=v_marker;
    IF FOUND THEN
        IF v_prior.decided_by_id IS DISTINCT FROM p_actor_id OR v_prior.outcome IS DISTINCT FROM p_outcome THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor decision already recorded';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.schools_fictionalcontributordecision
      (id,created_at,updated_at,marker_id,decided_by_id,outcome)
      VALUES(p_decision_id,v_now,v_now,v_marker,p_actor_id,p_outcome);
    RETURN p_decision_id;
END;
"""))

OPERATIONS.append(operation("plan_publish", (
    ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_expected_revision", "integer"), ("p_payload", "jsonb")), r"""
DECLARE v_prior public.financial_aid_fictionalschoolplanrevision; v_revision integer;
    v_band jsonb; v_codes text[] := ARRAY[]::text[]; v_committed numeric; v_now timestamptz;
BEGIN
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,p_school_id,'CONFIGURE_POLICY') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan authority unavailable';
    END IF;
    PERFORM 1 FROM public.schools_academicyear WHERE id=p_academic_year_id AND school_id=p_school_id FOR UPDATE;
    IF NOT FOUND OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_expected_revision IS NULL OR NOT (p_expected_revision BETWEEN 0 AND 2147483646)
       OR pg_catalog.jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR pg_catalog.octet_length(p_payload::text)>65536 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan scope or input unavailable';
    END IF;
    IF p_payload - ARRAY['postal_code','grade_bands','required_fee_cents','sibling_discount_bps',
                         'annual_aid_budget_cents'] <> '{}'::jsonb
       OR (pg_catalog.jsonb_typeof(p_payload->'postal_code')='string'
           AND p_payload->>'postal_code' ~ '^[0-9]{5}$') IS NOT TRUE
       OR pg_catalog.jsonb_typeof(p_payload->'grade_bands') IS DISTINCT FROM 'array'
       OR (p_payload->'required_fee_cents')::text !~ '^[0-9]{1,19}$'
       OR (p_payload->'annual_aid_budget_cents')::text !~ '^[0-9]{1,19}$'
       OR (p_payload->'sibling_discount_bps')::text !~ '^[0-9]{1,5}$' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan payload invalid';
    END IF;
    IF NOT (p_payload ?& ARRAY['postal_code','grade_bands','required_fee_cents','sibling_discount_bps',
                              'annual_aid_budget_cents'])
       OR NOT (pg_catalog.jsonb_array_length(p_payload->'grade_bands') BETWEEN 1 AND 32)
       OR (p_payload->>'required_fee_cents')::numeric>9223372036854775807
       OR (p_payload->>'annual_aid_budget_cents')::numeric>9223372036854775807
       OR (p_payload->>'sibling_discount_bps')::integer>10000 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan amounts invalid';
    END IF;
    FOR v_band IN SELECT value FROM pg_catalog.jsonb_array_elements(p_payload->'grade_bands') LOOP
        IF pg_catalog.jsonb_typeof(v_band) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan grade band invalid';
        END IF;
        IF v_band - ARRAY['code','label','capacity','enrolled','tuition_cents'] <> '{}'::jsonb
           OR NOT (v_band ?& ARRAY['code','label','capacity','enrolled','tuition_cents'])
           OR pg_catalog.jsonb_typeof(v_band->'code') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(v_band->'label') IS DISTINCT FROM 'string'
           OR v_band->>'code' ~ '^[[:space:]]*$' OR pg_catalog.char_length(v_band->>'code')>64
           OR v_band->>'label' ~ '^[[:space:]]*$' OR pg_catalog.char_length(v_band->>'label')>120
           OR (v_band->'capacity')::text !~ '^[0-9]{1,10}$'
           OR (v_band->'enrolled')::text !~ '^[0-9]{1,10}$'
           OR (v_band->'tuition_cents')::text !~ '^[0-9]{1,19}$' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan grade band invalid';
        END IF;
        IF (v_band->>'capacity')::numeric NOT BETWEEN 1 AND 2147483647
           OR (v_band->>'enrolled')::numeric>(v_band->>'capacity')::numeric
           OR (v_band->>'tuition_cents')::numeric NOT BETWEEN 1 AND 9223372036854775807
           OR v_band->>'code'=ANY(v_codes) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan grade band amounts invalid';
        END IF;
        v_codes:=pg_catalog.array_append(v_codes,v_band->>'code');
    END LOOP;
    SELECT * INTO v_prior FROM public.financial_aid_fictionalschoolplanrevision WHERE id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.school_id,v_prior.academic_year_id,v_prior.created_by_id,v_prior.revision,v_prior.plan_payload)
           IS DISTINCT FROM ROW(p_school_id,p_academic_year_id,p_actor_id,p_expected_revision+1,p_payload) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    SELECT COALESCE(MAX(revision),0) INTO v_revision FROM public.financial_aid_fictionalschoolplanrevision
      WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id;
    IF v_revision<>p_expected_revision OR EXISTS (
        SELECT 1 FROM public.financial_aid_syntheticaidpolicyrevision
        WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id
    ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan revision or policy changed';
    END IF;
    SELECT COALESCE(SUM(x.amount_cents),0) INTO v_committed FROM (
      SELECT DISTINCT ON (d.application_id) d.amount_cents FROM public.financial_aid_fictionalneeddecision d
      JOIN public.financial_aid_aidapplication a ON a.id=d.application_id
      WHERE a.school_id=p_school_id AND a.academic_year_id=p_academic_year_id
      ORDER BY d.application_id,d.revision DESC) x;
    IF (p_payload->>'annual_aid_budget_cents')::numeric<v_committed THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted annual plan budget below commitments';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_fictionalschoolplanrevision
      (id,created_at,updated_at,school_id,academic_year_id,created_by_id,revision,plan_payload)
      VALUES(p_action_id,v_now,v_now,p_school_id,p_academic_year_id,p_actor_id,v_revision+1,p_payload);
    RETURN p_action_id;
END;
"""))

OPERATIONS.append(operation("question_publish", (
    ("p_catalog_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_expected_revision", "integer"), ("p_catalog_payload", "jsonb")), r"""
DECLARE v_grant uuid; v_revision integer; v_sha text; v_prior public.financial_aid_syntheticschoolquestionrevision;
    v_now timestamptz;
BEGIN
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,p_school_id,'CONFIGURE_POLICY') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted question authority unavailable';
    END IF;
    SELECT id INTO v_grant FROM public.schools_schoolstaffaccess WHERE school_id=p_school_id AND user_id=p_actor_id
      AND is_active AND role='AID_DIRECTOR';
    PERFORM 1 FROM public.schools_academicyear WHERE id=p_academic_year_id AND school_id=p_school_id FOR UPDATE;
    IF NOT FOUND OR p_catalog_id IS NULL OR p_catalog_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_expected_revision IS NULL OR p_expected_revision NOT BETWEEN 0 AND 2147483646
       OR pg_catalog.jsonb_typeof(p_catalog_payload) IS DISTINCT FROM 'object'
       OR pg_catalog.octet_length(p_catalog_payload::text)>65536 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted question catalog scope or input unavailable';
    END IF;
    v_sha:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.jireh_sub_aid_canonical(p_catalog_payload),'UTF8')),'hex');
    SELECT * INTO v_prior FROM public.financial_aid_syntheticschoolquestionrevision WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.created_by_id,v_prior.actor_grant_id,v_prior.school_id,v_prior.academic_year_id,
               v_prior.revision,v_prior.catalog_payload,v_prior.catalog_sha256)
           IS DISTINCT FROM ROW(p_catalog_id,p_actor_id,v_grant,p_school_id,p_academic_year_id,
               p_expected_revision+1,p_catalog_payload,v_sha) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted question action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    SELECT COALESCE(MAX(revision),0) INTO v_revision FROM public.financial_aid_syntheticschoolquestionrevision
      WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id;
    IF v_revision<>p_expected_revision THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted question revision changed';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticschoolquestionrevision
      (id,created_at,updated_at,action_id,school_id,academic_year_id,revision,created_by_id,actor_grant_id,
       catalog_payload,catalog_sha256)
      VALUES(p_catalog_id,v_now,v_now,p_action_id,p_school_id,p_academic_year_id,v_revision+1,p_actor_id,
       v_grant,p_catalog_payload,v_sha);
    RETURN p_catalog_id;
END;
"""))

OPERATIONS.append(operation("policy_publish", (
    ("p_policy_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_plan_id", "uuid"), ("p_expected_revision", "integer"),
    ("p_version", "text"), ("p_policy_payload", "jsonb")), r"""
DECLARE v_grant uuid; v_revision integer; v_sha text; v_prior public.financial_aid_syntheticaidpolicyrevision; v_now timestamptz;
BEGIN
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,p_school_id,'CONFIGURE_POLICY') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted policy authority unavailable';
    END IF;
    SELECT id INTO v_grant FROM public.schools_schoolstaffaccess WHERE school_id=p_school_id AND user_id=p_actor_id
      AND is_active AND role='AID_DIRECTOR';
    PERFORM 1 FROM public.schools_academicyear WHERE id=p_academic_year_id AND school_id=p_school_id FOR UPDATE;
    IF NOT FOUND OR p_policy_id IS NULL OR p_policy_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_expected_revision IS NULL OR p_expected_revision<0
       OR NOT public.jireh_sub_aid_audited(p_school_id,p_academic_year_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted policy scope unavailable';
    END IF;
    PERFORM 1 FROM public.financial_aid_fictionalschoolplanrevision
      WHERE id=p_plan_id AND school_id=p_school_id AND academic_year_id=p_academic_year_id;
    IF NOT FOUND OR p_policy_payload->>'schema' NOT IN ('synthetic-submitted-aid-policy-v1','synthetic-submitted-aid-policy-v2',
                                       'synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4')
       OR NOT public.jireh_sub_aid_policy_valid(p_policy_payload) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted policy or plan invalid';
    END IF;
    v_sha:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.jireh_sub_aid_canonical(p_policy_payload),'UTF8')),'hex');
    SELECT * INTO v_prior FROM public.financial_aid_syntheticaidpolicyrevision WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.created_by_id,v_prior.actor_grant_id,v_prior.school_id,v_prior.academic_year_id,
               v_prior.plan_id,v_prior.revision,v_prior.version,v_prior.policy_payload,v_prior.policy_sha256)
           IS DISTINCT FROM ROW(p_policy_id,p_actor_id,v_grant,p_school_id,p_academic_year_id,p_plan_id,
               p_expected_revision+1,p_version::varchar,p_policy_payload,v_sha) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted policy action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    SELECT COALESCE(MAX(revision),0) INTO v_revision FROM public.financial_aid_syntheticaidpolicyrevision
      WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id;
    IF v_revision<>p_expected_revision THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted policy revision changed';
    END IF;
    IF v_revision=0 AND p_plan_id IS DISTINCT FROM (
        SELECT id FROM public.financial_aid_fictionalschoolplanrevision
        WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id
        ORDER BY revision DESC LIMIT 1
    ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted initial policy plan changed';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticaidpolicyrevision
      (id,created_at,updated_at,action_id,school_id,academic_year_id,plan_id,revision,version,created_by_id,actor_grant_id,
       policy_payload,policy_sha256)
      VALUES(p_policy_id,v_now,v_now,p_action_id,p_school_id,p_academic_year_id,p_plan_id,v_revision+1,p_version,p_actor_id,
       v_grant,p_policy_payload,v_sha);
    RETURN p_policy_id;
END;
"""))

_REQUEST_TABLE = "public.financial_aid_syntheticinformationrequestevent"


def _open_correspondence(submission, version):
    return f"""EXISTS (
        SELECT 1 FROM {_REQUEST_TABLE} published
        WHERE published.submission_id={submission} AND published.source_version={version}
          AND published.stage='PUBLISH' AND NOT EXISTS (
            SELECT 1 FROM {_REQUEST_TABLE} reviewed
            WHERE reviewed.submission_id=published.submission_id
              AND reviewed.request_id=published.request_id AND reviewed.stage='RESUME')
    )"""


_CORRESPONDENCE_ASSESSMENT_GATE = f"""
    IF {_open_correspondence("v_final.id", "v_source_version")} THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence response review is pending';
    END IF;
"""


_ASSESSMENT_ARGUMENTS = (
    ("p_assessment_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_submission_id", "uuid"),
    ("p_expected_source_version", "integer"), ("p_policy_id", "uuid"), ("p_fixture_id", "uuid"),
    ("p_fixture_revision", "integer"), ("p_assessed_at", T), ("p_valid_until", T),
    ("p_evidence_ciphertext", "bytea"), ("p_result_payload", "jsonb"))
_ASSESSMENT_LEGACY_POLICY = (
    "v_policy.policy_payload->>'schema' IN ('synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4')"
)
_ASSESSMENT_EVIDENCE_SHA = "    v_sha:=pg_catalog.encode(pg_catalog.sha256(p_evidence_ciphertext),'hex');"
_ASSESSMENT_BODY = r"""
DECLARE v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_policy public.financial_aid_syntheticaidpolicyrevision; v_prior public.financial_aid_syntheticsubmittedassessment;
    v_grant uuid; v_source_version integer; v_source_decision uuid; v_now timestamptz; v_sha text;
BEGIN
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted assessment submission unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'ASSESS_SUBMITTED')
       OR v_final.actor_user_id=p_actor_id OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted assessment authority required';
    END IF;
    SELECT id INTO v_grant FROM public.schools_schoolstaffaccess WHERE school_id=v_app.school_id AND user_id=p_actor_id
      AND is_active AND role='AID_DIRECTOR';
    PERFORM 1 FROM public.schools_academicyear WHERE id=v_app.academic_year_id AND school_id=v_app.school_id FOR UPDATE;
    IF NOT FOUND OR NOT public.jireh_sub_aid_audited(v_app.school_id,v_app.academic_year_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted assessment year or audit unavailable';
    END IF;
    v_source_version:=public.jireh_amendment_scope(v_final.id,true);
    SELECT * INTO v_policy FROM public.financial_aid_syntheticaidpolicyrevision
      WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND OR v_policy.id IS DISTINCT FROM p_policy_id OR v_policy.plan_id IS DISTINCT FROM v_final.plan_id
       OR v_policy.policy_payload->>'schema' IN ('synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4')
       OR v_source_version IS DISTINCT FROM p_expected_source_version OR p_assessment_id IS NULL
       OR p_assessment_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted assessment source or policy changed';
    END IF;
    SELECT d.id INTO v_source_decision FROM public.financial_aid_syntheticamendmentdecision d
      JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
      WHERE d.submission_id=v_final.id AND d.applied_version=v_source_version AND d.outcome='APPROVED'
        AND r.purpose='CORRECTION_REQUEST';
    v_sha:=pg_catalog.encode(pg_catalog.sha256(p_evidence_ciphertext),'hex');
    SELECT * INTO v_prior FROM public.financial_aid_syntheticsubmittedassessment WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.actor_user_id,v_prior.actor_grant_id,v_prior.source_version,
               v_prior.source_decision_id,v_prior.policy_id,v_prior.plan_id,v_prior.fixture_id,v_prior.fixture_revision,
               v_prior.assessed_at,v_prior.valid_until,v_prior.evidence_ciphertext,v_prior.evidence_sha256,v_prior.result_payload)
           IS DISTINCT FROM ROW(p_assessment_id,v_final.id,p_actor_id,v_grant,v_source_version,v_source_decision,v_policy.id,
               v_policy.plan_id,p_fixture_id,p_fixture_revision,p_assessed_at,p_valid_until,p_evidence_ciphertext,v_sha,p_result_payload) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted assessment action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
""" + _CORRESPONDENCE_ASSESSMENT_GATE + r"""
    -- Assessed/expiry instants are authenticated AAD inputs produced by the
    -- locked Python evaluator. Changing them after encryption would corrupt it.
    v_now:=pg_catalog.clock_timestamp();
    IF p_assessed_at IS NULL OR p_valid_until IS NULL OR p_assessed_at>v_now OR p_valid_until<=p_assessed_at
       OR p_assessed_at<public.jireh_amendment_base_created(v_final.id,v_source_version)
       OR p_assessed_at<v_policy.created_at
       OR p_valid_until>p_assessed_at+(v_policy.policy_payload->>'assessment_max_age_seconds')::double precision*interval '1 second' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted authenticated assessment time invalid';
    END IF;
    INSERT INTO public.financial_aid_syntheticsubmittedassessment
      (id,created_at,updated_at,action_id,submission_id,source_version,source_decision_id,policy_id,plan_id,
       actor_user_id,actor_grant_id,fixture_id,fixture_revision,assessed_at,valid_until,evidence_ciphertext,evidence_sha256,result_payload)
      VALUES(p_assessment_id,v_now,v_now,p_action_id,v_final.id,v_source_version,v_source_decision,v_policy.id,v_policy.plan_id,
       p_actor_id,v_grant,p_fixture_id,p_fixture_revision,p_assessed_at,p_valid_until,p_evidence_ciphertext,v_sha,p_result_payload);
    RETURN p_assessment_id;
END;
"""
OPERATIONS.append(operation("assessment_append", _ASSESSMENT_ARGUMENTS, _ASSESSMENT_BODY))

def _geographic_admission_exists(*, source, decision, fixture, revision, assessed, result, digest=None):
    fixture_digest_check = f"AND g.fixture_sha256={digest}" if digest is not None else ""
    return f"""EXISTS (
        SELECT 1 FROM public.financial_aid_syntheticgeographicassessmentadmission g
        JOIN public.schools_syntheticfinancialscopeadmission scope ON scope.id=g.scope_id
        WHERE g.submission_id=v_final.id AND g.source_version={source}
          AND g.source_decision_id IS NOT DISTINCT FROM {decision}
          AND g.policy_id=v_policy.id AND g.policy_revision=v_policy.revision AND g.plan_id=v_final.plan_id
          AND scope.school_id=v_app.school_id AND scope.household_id=v_app.household_id
          AND scope.academic_year_id=v_app.academic_year_id AND scope.revoked_at IS NULL
          AND g.fixture_id={fixture} AND g.fixture_revision={revision} AND g.revoked_at IS NULL
          AND g.created_at<={assessed} AND g.expires_at>pg_catalog.clock_timestamp() {fixture_digest_check}
          AND g.result_sha256=pg_catalog.encode(pg_catalog.sha256(
              pg_catalog.convert_to(({result})::text,'UTF8')),'hex')
          AND NOT EXISTS (
              SELECT 1 FROM public.financial_aid_syntheticgeographicassessmentadmission newer
              WHERE newer.scope_id=g.scope_id AND newer.submission_id=g.submission_id
                AND newer.source_version=g.source_version AND newer.policy_id=g.policy_id AND newer.plan_id=g.plan_id
                AND newer.fixture_id=g.fixture_id AND newer.fixture_revision>g.fixture_revision
          )
    )"""


_DURABLE_GEOGRAPHIC_ASSESSMENT = f"""
    IF pg_catalog.left(SESSION_USER::text,23)='{DURABLE_CUSTOMER_ROLE_PREFIX}' THEN
        IF pg_catalog.jsonb_typeof(p_result_payload) IS DISTINCT FROM 'object'
           OR (p_result_payload-'fixture_sha256'-'result') IS DISTINCT FROM '{{}}'::jsonb
           OR pg_catalog.jsonb_typeof(p_result_payload->'result') IS DISTINCT FROM 'object'
           OR NOT {_geographic_admission_exists(source="v_source_version", decision="v_source_decision",
               fixture="p_fixture_id", revision="p_fixture_revision", assessed="p_assessed_at",
               result="p_result_payload->'result'", digest="p_result_payload->>'fixture_sha256'")} THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable geographic assessment input unavailable';
        END IF;
        p_result_payload:=p_result_payload->'result';
    END IF;
"""


_GEOGRAPHIC_ASSESSMENT_SCOPE = r"""
    IF p_residence_receipt_id IS NULL OR p_tax_receipt_id IS NULL OR p_tax_confirmation_digest IS NULL
       OR p_assessed_at IS NULL OR p_valid_until IS NULL
       OR (p_assessed_at AT TIME ZONE 'UTC')::date < (v_policy.policy_payload->'geographic'->'terms'->>'effective_from')::date
       OR p_valid_until > ((v_policy.policy_payload->'geographic'->'terms'->>'effective_until')::date::timestamp
                            AT TIME ZONE 'UTC')
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticresidencereview r
           WHERE r.id=p_residence_receipt_id AND r.submission_id=v_final.id
             AND r.source_version=v_source_version AND r.amendment_id IS NOT DISTINCT FROM v_source_decision
             AND r.created_at<=p_assessed_at AND r.effective_on<=(p_assessed_at AT TIME ZONE 'UTC')::date)
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_synthetictaxwagereview r
           WHERE r.id=p_tax_receipt_id AND r.submission_id=v_final.id AND r.policy_id=v_policy.id
             AND r.source_version=v_source_version AND r.reviewer_id=p_actor_id
             AND r.reviewer_grant_id=v_grant AND r.reviewed_at<=p_assessed_at)
       OR public.jireh_restricted_residence_review_read_v1(p_actor_id,v_final.id,v_source_version)
          ->'receipt'->>'id' IS DISTINCT FROM p_residence_receipt_id::text
       OR public.jireh_restricted_tax_review_read_v1(p_actor_id,v_final.id,v_policy.id,p_tax_confirmation_digest)
          ->'receipt'->>'id' IS DISTINCT FROM p_tax_receipt_id::text THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted geographic assessment evidence unavailable';
    END IF;
"""
if _ASSESSMENT_BODY.count(_ASSESSMENT_LEGACY_POLICY) != 1 or _ASSESSMENT_BODY.count(_ASSESSMENT_EVIDENCE_SHA) != 1:
    raise ValueError("Restricted assessment source anchors unavailable")
OPERATIONS.append(operation("geographic_assessment_append", (*_ASSESSMENT_ARGUMENTS,
    ("p_residence_receipt_id", "uuid"), ("p_tax_receipt_id", "uuid"), ("p_tax_confirmation_digest", "text")),
    _ASSESSMENT_BODY.replace(_ASSESSMENT_LEGACY_POLICY,
        "v_policy.policy_payload->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v4'\n"
        "       OR v_policy.policy_payload->'geographic'->'terms'->>'version' "
        "IS DISTINCT FROM 'fictional-geographic-reference-tax-2025-line22-v1'\n"
        "       OR v_source_version IS NULL OR v_source_version<1").replace(_ASSESSMENT_EVIDENCE_SHA,
        _DURABLE_GEOGRAPHIC_ASSESSMENT + _GEOGRAPHIC_ASSESSMENT_SCOPE + _ASSESSMENT_EVIDENCE_SHA)))

OPERATIONS.append(operation("student_decide", (
    ("p_decision_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_submission_id", "uuid"),
    ("p_assessment_id", "uuid"), ("p_selection_id", "uuid"), ("p_bucket", "text"),
    ("p_expected_revision", "integer"), ("p_amount_cents", "bigint"), ("p_reason_ciphertext", "bytea")), r"""
DECLARE v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_assessment public.financial_aid_syntheticsubmittedassessment; v_policy public.financial_aid_syntheticaidpolicyrevision;
    v_head public.financial_aid_syntheticaidpolicyrevision; v_prior public.financial_aid_syntheticstudentaiddecision;
    v_retry public.financial_aid_syntheticstudentaiddecision; v_grant uuid; v_revision integer; v_base integer;
    v_allocated numeric; v_household numeric; v_student numeric; v_budget numeric; v_release boolean;
    v_now timestamptz; v_metadata jsonb;
BEGIN
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student decision submission unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'DECIDE_STUDENT')
       OR v_final.actor_user_id=p_actor_id OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted student decision authority required';
    END IF;
    SELECT id INTO v_grant FROM public.schools_schoolstaffaccess WHERE school_id=v_app.school_id AND user_id=p_actor_id
      AND is_active AND role='AID_DIRECTOR';
    PERFORM 1 FROM public.schools_academicyear WHERE id=v_app.academic_year_id AND school_id=v_app.school_id FOR UPDATE;
    IF NOT FOUND OR NOT public.jireh_sub_aid_audited(v_app.school_id,v_app.academic_year_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student decision year or audit unavailable';
    END IF;
    v_base:=public.jireh_amendment_scope(v_final.id,false);
    SELECT * INTO v_assessment FROM public.financial_aid_syntheticsubmittedassessment
      WHERE id=p_assessment_id AND submission_id=v_final.id;
    IF NOT FOUND OR p_expected_revision IS NULL OR p_expected_revision<0 OR p_amount_cents IS NULL OR p_amount_cents<0
       OR p_bucket IS NULL OR p_bucket NOT IN ('need','mission','marketing','merit','hardship')
       OR p_decision_id IS NULL OR p_decision_id='00000000-0000-0000-0000-000000000000'::uuid THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student decision input invalid';
    END IF;
    SELECT * INTO v_policy FROM public.financial_aid_syntheticaidpolicyrevision WHERE id=v_assessment.policy_id;
    IF NOT FOUND OR v_policy.policy_payload->>'schema' IN ('synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted detailed decision unavailable';
    END IF;
    SELECT * INTO v_head FROM public.financial_aid_syntheticaidpolicyrevision
      WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id ORDER BY revision DESC LIMIT 1;
    SELECT * INTO v_retry FROM public.financial_aid_syntheticstudentaiddecision WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_retry.id,v_retry.submission_id,v_retry.assessment_id,v_retry.selection_id,v_retry.bucket,v_retry.revision,
               v_retry.amount_cents,v_retry.actor_user_id,v_retry.actor_grant_id,v_retry.reason_ciphertext)
           IS DISTINCT FROM ROW(p_decision_id,v_final.id,v_assessment.id,p_selection_id,p_bucket::varchar,p_expected_revision+1,
               p_amount_cents,p_actor_id,v_grant,p_reason_ciphertext) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student decision action conflict';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticstudentaiddecisionaudit audit
             WHERE audit.decision_id=v_retry.id AND audit.actor_user_id=p_actor_id AND audit.action_id=p_action_id
             AND (audit.metadata->'release'='true'::jsonb OR
               (v_assessment.source_version=v_base AND v_assessment.policy_id=v_head.id
                AND v_assessment.valid_until>pg_catalog.clock_timestamp() AND v_assessment.result_payload->'ready'='true'::jsonb
                AND v_assessment.id=(SELECT id FROM public.financial_aid_syntheticsubmittedassessment
                   WHERE submission_id=v_final.id ORDER BY created_at DESC,id DESC LIMIT 1)
                AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticamendmentdecision d
                   JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
                   WHERE d.submission_id=v_final.id AND d.outcome='APPROVED' AND r.purpose='WITHDRAWAL_REQUEST')))) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student decision retry unavailable';
        END IF;
        RETURN v_retry.id;
    END IF;
    SELECT * INTO v_prior FROM public.jireh_sub_aid_latest(v_app.school_id,v_app.academic_year_id)
      WHERE submission_id=v_final.id AND selection_id=p_selection_id AND bucket=p_bucket;
    v_revision:=COALESCE(v_prior.revision,0);
    IF v_revision<>p_expected_revision THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted student slot revision changed';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    -- The BEFORE guard rechecks normalized assessment, positive predecessor for
    -- historical release, all student/household caps and the same-year budget.
    INSERT INTO public.financial_aid_syntheticstudentaiddecision
      (id,created_at,updated_at,action_id,submission_id,assessment_id,selection_id,bucket,revision,supersedes_id,
       amount_cents,actor_user_id,actor_grant_id,reason_ciphertext)
      VALUES(p_decision_id,v_now,v_now,p_action_id,v_final.id,v_assessment.id,p_selection_id,p_bucket,v_revision+1,v_prior.id,
       p_amount_cents,p_actor_id,v_grant,p_reason_ciphertext);
    SELECT COALESCE(SUM(amount_cents),0),
      COALESCE(SUM(amount_cents) FILTER(WHERE submission_id=v_final.id),0),
      COALESCE(SUM(amount_cents) FILTER(WHERE submission_id=v_final.id AND selection_id=p_selection_id),0)
      INTO v_allocated,v_household,v_student FROM public.jireh_sub_aid_latest(v_app.school_id,v_app.academic_year_id);
    SELECT public.jireh_sub_aid_cents(plan_payload->'annual_aid_budget_cents') INTO v_budget
      FROM public.financial_aid_fictionalschoolplanrevision WHERE id=v_head.plan_id;
    v_release:=p_amount_cents=0 AND v_prior.id IS NOT NULL AND v_prior.amount_cents>0 AND v_prior.assessment_id=v_assessment.id
      AND v_policy.policy_payload->'adjustments'->'allow_zero_release_from_historical_assessment'='true'::jsonb;
    v_metadata:=pg_catalog.jsonb_build_object('schema','synthetic-student-aid-decision-audit-v1',
      'submission_id',v_final.id::text,'assessment_id',v_assessment.id::text,'policy_id',v_policy.id::text,
      'selection_id',p_selection_id::text,'bucket',p_bucket,'revision',v_revision+1,'supersedes_id',v_prior.id::text,
      'source_version',v_assessment.source_version,'previous_amount_cents',COALESCE(v_prior.amount_cents,0),
      'amount_cents',p_amount_cents,'student_total_cents',v_student,'household_total_cents',v_household,
      'school_allocated_cents',v_allocated,'school_budget_cents',v_budget,'release',v_release);
    INSERT INTO public.financial_aid_syntheticstudentaiddecisionaudit
      (id,created_at,updated_at,action_id,decision_id,actor_user_id,metadata)
      VALUES(pg_catalog.gen_random_uuid(),v_now,v_now,p_action_id,p_decision_id,p_actor_id,v_metadata);
    RETURN p_decision_id;
END;
"""))

# Keep the established student_decide contract legacy-only. Geographic decisions
# reuse its exact slot, retry, amount and audit machinery with an independently
# checked current-source, reference-tax evidence boundary.
_STUDENT_DECISION = OPERATIONS[-1]
if _STUDENT_DECISION.name != "jireh_restricted_student_decide_v1":
    raise ValueError("Restricted student decision source unavailable")

_GEOGRAPHIC_DECISION_POLICY = """v_policy.policy_payload->>'schema' IN ('synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4')"""
_DURABLE_GEOGRAPHIC_DECISION = f"""
        IF pg_catalog.left(SESSION_USER::text,23)='{DURABLE_CUSTOMER_ROLE_PREFIX}'
           AND NOT {_geographic_admission_exists(source="v_assessment.source_version",
               decision="v_assessment.source_decision_id", fixture="v_assessment.fixture_id",
               revision="v_assessment.fixture_revision", assessed="v_assessment.assessed_at",
               result="v_assessment.result_payload")} THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable geographic award input unavailable';
        END IF;
"""
_GEOGRAPHIC_DECISION_SCOPE = r"""
    IF v_release IS DISTINCT FROM true THEN
""" + _DURABLE_GEOGRAPHIC_DECISION + r"""
        IF v_base IS DISTINCT FROM v_assessment.source_version
           OR p_residence_authenticator IS NULL OR p_residence_authenticator !~ '^[0-9a-f]{64}$'
           OR p_tax_receipt_id IS NULL OR p_tax_confirmation_digest IS NULL
           OR NOT public.jireh_sub_aid_authority(v_assessment.actor_user_id,v_assessment.actor_grant_id,
                                                v_app.school_id,'assess_synthetic_submitted_aid')
           OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticresidencereview r
                WHERE r.submission_id=v_final.id AND r.source_version=v_assessment.source_version
                  AND r.amendment_id IS NOT DISTINCT FROM v_assessment.source_decision_id
                  AND r.evidence_authenticator=p_residence_authenticator
                  AND r.created_at<=v_assessment.assessed_at
                  AND r.effective_on<=(v_assessment.assessed_at AT TIME ZONE 'UTC')::date
                  AND r.reviewer_id<>v_final.actor_user_id
                  AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess h
                      WHERE h.household_id=v_app.household_id AND h.user_id=r.reviewer_id AND h.is_active)
                  AND public.jireh_sub_aid_authority(r.reviewer_id,r.reviewer_grant_id,v_app.school_id,
                                                     'assess_synthetic_submitted_aid'))
           OR NOT EXISTS (SELECT 1 FROM public.financial_aid_synthetictaxwagereview r
                WHERE r.id=p_tax_receipt_id AND r.submission_id=v_final.id AND r.policy_id=v_policy.id
                  AND r.source_version=v_assessment.source_version AND r.reviewer_id=v_assessment.actor_user_id
                  AND r.reviewer_grant_id=v_assessment.actor_grant_id AND r.reviewed_at<=v_assessment.assessed_at)
           OR public.jireh_restricted_residence_review_read_v1(v_assessment.actor_user_id,v_final.id,v_assessment.source_version)
                ->'receipt'->>'evidence_authenticator' IS DISTINCT FROM p_residence_authenticator
           OR public.jireh_restricted_tax_review_read_v1(v_assessment.actor_user_id,v_final.id,v_policy.id,
                p_tax_confirmation_digest)->'receipt'->>'id' IS DISTINCT FROM p_tax_receipt_id::text THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted geographic award evidence unavailable';
        END IF;
    END IF;
"""


def _geographic_decision_body():
    body = _STUDENT_DECISION.body
    replacements = (
        (_GEOGRAPHIC_DECISION_POLICY,
         "v_policy.policy_payload->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v4'\n"
         "       OR v_policy.policy_payload->'geographic'->'terms'->>'version' "
         "IS DISTINCT FROM 'fictional-geographic-reference-tax-2025-line22-v1'\n"
         "       OR v_assessment.source_version IS NULL OR v_assessment.source_version<1\n"
         "       OR v_assessment.result_payload->>'schema' IS DISTINCT FROM 'synthetic-submitted-assessment-v4'"),
        ("        RETURN v_retry.id;", "        SELECT audit.metadata->'release'='true'::jsonb INTO v_release\n"
         "          FROM public.financial_aid_syntheticstudentaiddecisionaudit audit WHERE audit.decision_id=v_retry.id;\n"
         + _GEOGRAPHIC_DECISION_SCOPE + "        RETURN v_retry.id;"),
        ("    -- The BEFORE guard rechecks normalized assessment, positive predecessor for",
         "    v_release:=p_amount_cents=0 AND v_prior.id IS NOT NULL AND v_prior.amount_cents>0 "
         "AND v_prior.assessment_id=v_assessment.id\n"
         "      AND v_policy.policy_payload->'adjustments'->'allow_zero_release_from_historical_assessment'='true'::jsonb;\n"
         + _GEOGRAPHIC_DECISION_SCOPE + "    -- The BEFORE guard rechecks normalized assessment, positive predecessor for"),
    )
    for before, after in replacements:
        if body.count(before) != 1:
            raise ValueError("Restricted geographic decision source anchor unavailable")
        body = body.replace(before, after)
    return body


OPERATIONS.append(operation("geographic_student_decide", (*_STUDENT_DECISION.arguments,
    ("p_residence_authenticator", "text"), ("p_tax_receipt_id", "uuid"), ("p_tax_confirmation_digest", "text")),
    _geographic_decision_body()))

OPERATIONS.append(operation("residence_review_append", (
    ("p_review_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"), ("p_submission_id", "uuid"),
    ("p_source_version", "integer"), ("p_document_id", "uuid"), ("p_source_digest", "text"),
    ("p_evidence_authenticator", "text")), r"""
DECLARE v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_prior public.financial_aid_syntheticresidencereview; v_grant uuid; v_now timestamptz;
    v_amendment uuid; v_source_digest text; v_source_documents jsonb;
BEGIN
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence scope unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'ASSESS_SUBMITTED')
       OR v_final.actor_user_id=p_actor_id OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted residence review authority required';
    END IF;
    SELECT id INTO v_grant FROM public.schools_schoolstaffaccess WHERE school_id=v_app.school_id
      AND user_id=p_actor_id AND is_active AND role='AID_DIRECTOR';
    IF p_source_version IS NULL OR p_source_version<1
       OR public.jireh_amendment_scope(v_final.id,true) IS DISTINCT FROM p_source_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
    END IF;
    v_amendment := NULL;
    v_source_digest := v_final.review_digest;
    v_source_documents := v_final.document_ids;
    IF p_source_version>1 THEN
        SELECT a.id,p.review_digest,p.document_ids INTO v_amendment,v_source_digest,v_source_documents
        FROM public.financial_aid_syntheticamendmentdecision a
        JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=a.request_id
        JOIN public.financial_aid_syntheticamendmentproposal p ON p.id=r.proposal_id
        JOIN public.financial_aid_syntheticamendmentreceipt c ON c.id=p.collection_id
        WHERE a.submission_id=v_final.id AND a.outcome='APPROVED'
            AND a.applied_version=p_source_version AND r.submission_id=v_final.id
            AND r.purpose='CORRECTION_REQUEST' AND r.withdrawn_at IS NULL
            AND r.actor_user_id<>p_actor_id AND c.actor_user_id<>p_actor_id
            AND p.submission_id=v_final.id AND p.base_version=p_source_version-1
            AND r.base_version=p.base_version AND r.collection_id=p.collection_id
            AND c.submission_id=v_final.id AND r.review_digest=p.review_digest
            AND p.document_ids=v_final.document_ids AND p.selection_ids=v_final.selection_ids;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
        END IF;
    END IF;
    IF v_grant IS NULL OR p_source_digest IS DISTINCT FROM v_source_digest
       OR p_review_id IS NULL OR p_review_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_evidence_authenticator IS NULL OR p_evidence_authenticator !~ '^[0-9a-f]{64}$'
       OR public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id)
       OR EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception m WHERE m.application_id=v_app.id
          AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributordecision d WHERE d.marker_id=m.id))
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_financialdocument d WHERE d.id=p_document_id
          AND v_source_documents ? d.id::text AND d.application_id=v_app.id
          AND d.school_id=v_app.school_id AND d.household_id=v_app.household_id AND d.state='ACTIVE'
          AND d.category='FICTIONAL_RESIDENCE'
          AND d.sha256='42329524a2d4f7eb609957ff14ab3f6d6417f879061899a7c38c4ff270f1afe3') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
    END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticresidencereview WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.submission_id,v_prior.source_version,v_prior.amendment_id,v_prior.document_id,v_prior.reviewer_id,
               v_prior.reviewer_grant_id,v_prior.source_digest,v_prior.evidence_authenticator)
           IS DISTINCT FROM ROW(p_review_id,v_final.id,p_source_version,v_amendment,p_document_id,p_actor_id,v_grant,
               p_source_digest::varchar,p_evidence_authenticator::varchar) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence review action conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticresidencereview
      (id,created_at,updated_at,action_id,submission_id,amendment_id,document_id,reviewer_id,reviewer_grant_id,
       source_version,source_digest,document_sha256,evidence_authenticator,evidence_method,effective_on)
      VALUES(p_review_id,v_now,v_now,p_action_id,v_final.id,v_amendment,p_document_id,p_actor_id,v_grant,p_source_version,p_source_digest,
       '42329524a2d4f7eb609957ff14ab3f6d6417f879061899a7c38c4ff270f1afe3',p_evidence_authenticator,
       'fictional-residence-document-v1',DATE '2026-12-02');
    RETURN p_review_id;
END;
"""))

OPERATIONS.append(operation("residence_review_read", (
    ("p_actor_id", "integer"), ("p_submission_id", "uuid"), ("p_source_version", "integer")), r"""
DECLARE v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_review public.financial_aid_syntheticresidencereview;
    v_amendment uuid; v_source_digest text; v_source_documents jsonb;
BEGIN
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence scope unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'ASSESS_SUBMITTED')
       OR v_final.actor_user_id=p_actor_id OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Independent restricted residence review authority required';
    END IF;
    IF p_source_version IS NULL OR p_source_version<1
       OR public.jireh_amendment_scope(v_final.id,true) IS DISTINCT FROM p_source_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
    END IF;
    v_amendment := NULL;
    v_source_digest := v_final.review_digest;
    v_source_documents := v_final.document_ids;
    IF p_source_version>1 THEN
        SELECT a.id,p.review_digest,p.document_ids INTO v_amendment,v_source_digest,v_source_documents
        FROM public.financial_aid_syntheticamendmentdecision a
        JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=a.request_id
        JOIN public.financial_aid_syntheticamendmentproposal p ON p.id=r.proposal_id
        JOIN public.financial_aid_syntheticamendmentreceipt c ON c.id=p.collection_id
        WHERE a.submission_id=v_final.id AND a.outcome='APPROVED'
            AND a.applied_version=p_source_version AND r.submission_id=v_final.id
            AND r.purpose='CORRECTION_REQUEST' AND r.withdrawn_at IS NULL
            AND r.actor_user_id<>p_actor_id AND c.actor_user_id<>p_actor_id
            AND p.submission_id=v_final.id AND p.base_version=p_source_version-1
            AND r.base_version=p.base_version AND r.collection_id=p.collection_id
            AND c.submission_id=v_final.id AND r.review_digest=p.review_digest
            AND p.document_ids=v_final.document_ids AND p.selection_ids=v_final.selection_ids;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
        END IF;
    END IF;
    IF public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id)
       OR EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception m WHERE m.application_id=v_app.id
          AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributordecision d WHERE d.marker_id=m.id)) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
    END IF;
    SELECT * INTO v_review FROM public.financial_aid_syntheticresidencereview
      WHERE submission_id=v_final.id AND source_version=p_source_version;
    IF NOT FOUND THEN RETURN pg_catalog.jsonb_build_object('receipt',NULL); END IF;
    IF v_review.amendment_id IS DISTINCT FROM v_amendment OR v_review.source_digest IS DISTINCT FROM v_source_digest
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_financialdocument d WHERE d.id=v_review.document_id
          AND v_source_documents ? d.id::text AND d.application_id=v_app.id
          AND d.school_id=v_app.school_id AND d.household_id=v_app.household_id AND d.state='ACTIVE'
          AND d.category='FICTIONAL_RESIDENCE'
          AND d.sha256='42329524a2d4f7eb609957ff14ab3f6d6417f879061899a7c38c4ff270f1afe3'
          AND d.sha256=v_review.document_sha256) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted residence evidence unavailable';
    END IF;
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object(
        'id',v_review.id,'action_id',v_review.action_id,'submission_id',v_review.submission_id,
        'amendment_id',v_review.amendment_id,'document_id',v_review.document_id,'reviewer_id',v_review.reviewer_id,
        'reviewer_grant_id',v_review.reviewer_grant_id,'source_version',v_review.source_version,
        'source_digest',v_review.source_digest,'document_sha256',v_review.document_sha256,
        'evidence_authenticator',v_review.evidence_authenticator,'evidence_method',v_review.evidence_method,
        'effective_on',v_review.effective_on,'created_at',v_review.created_at,'updated_at',v_review.updated_at));
END;
""", "jsonb"))

# Tax receipts are encrypted by the trusted comparison service. The journal
# enforces relational scope independently, including retries and readback.
_TAX_REVIEW_SCOPE = r"""
    SELECT * INTO v_final FROM public.financial_aid_syntheticfinalsubmission WHERE id=p_submission_id;
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable'; END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=v_final.application_id;
    IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'ASSESS_SUBMITTED')
       OR v_final.actor_user_id=p_actor_id OR EXISTS (SELECT 1 FROM public.schools_householdaccess
          WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable';
    END IF;
    SELECT id,updated_at INTO v_grant,v_grant_epoch FROM public.schools_schoolstaffaccess WHERE school_id=v_app.school_id
      AND user_id=p_actor_id AND is_active AND role='AID_DIRECTOR';
    SELECT GREATEST(v_grant_epoch, max(created_at)) INTO v_grant_epoch
      FROM public.schools_granttransitionevent WHERE grant_kind='STAFF' AND grant_id=v_grant
        AND school_id=v_app.school_id;
    PERFORM 1 FROM public.schools_academicyear WHERE id=v_app.academic_year_id
      AND school_id=v_app.school_id FOR UPDATE;
    IF NOT FOUND OR v_grant IS NULL
       OR p_confirmation_digest IS NULL OR p_confirmation_digest !~ '^[0-9a-f]{64}$'
       OR public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id)
       OR EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception m WHERE m.application_id=v_app.id
          AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributordecision d WHERE d.marker_id=m.id))
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticaidpolicyrevision p WHERE p.id=p_policy_id
          AND p.school_id=v_app.school_id AND p.academic_year_id=v_app.academic_year_id
          AND p.plan_id=v_final.plan_id AND p.id=(SELECT id FROM public.financial_aid_syntheticaidpolicyrevision
            WHERE school_id=v_app.school_id AND academic_year_id=v_app.academic_year_id
            ORDER BY revision DESC LIMIT 1)) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable';
    END IF;
    v_source_version := public.jireh_amendment_scope(v_final.id,true);
    v_source_documents := v_final.document_ids;
    v_source_created := v_final.created_at;
    IF v_source_version>1 THEN
        SELECT p.document_ids,d.created_at INTO v_source_documents,v_source_created
        FROM public.financial_aid_syntheticamendmentdecision d
        JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
        JOIN public.financial_aid_syntheticamendmentproposal p ON p.id=r.proposal_id
        WHERE d.submission_id=v_final.id AND d.outcome='APPROVED'
            AND d.applied_version=v_source_version AND r.submission_id=v_final.id
            AND r.purpose='CORRECTION_REQUEST' AND r.withdrawn_at IS NULL
            AND r.actor_user_id<>p_actor_id AND p.submission_id=v_final.id
            AND p.base_version=v_source_version-1 AND r.base_version=p.base_version
            AND r.collection_id=p.collection_id AND r.review_digest=p.review_digest
            AND p.document_ids=v_final.document_ids AND p.selection_ids=v_final.selection_ids;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable';
        END IF;
    END IF;
    SELECT count(*),count(DISTINCT sha256) INTO v_document_count,v_digest_count
      FROM public.financial_aid_financialdocument WHERE application_id=v_app.id
        AND school_id=v_app.school_id AND household_id=v_app.household_id
        AND category='FICTIONAL_TAX_WAGE' AND state='ACTIVE' AND detected_media_type='application/pdf'
        AND v_source_documents ? id::text;
    IF v_document_count NOT BETWEEN
        (CASE WHEN pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_' THEN 1 ELSE 2 END)
        AND 16 OR v_document_count<>v_digest_count THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable';
    END IF;
    IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
       AND NOT """ + _durable_tax_pack_inventory(frozen_source=True) + r""" THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable tax pack inventory unavailable';
    END IF;
"""
_TAX_REVIEW_DECLARATIONS = """
DECLARE v_final public.financial_aid_syntheticfinalsubmission; v_app public.financial_aid_aidapplication;
    v_review public.financial_aid_synthetictaxwagereview; v_grant uuid; v_grant_epoch timestamptz;
    v_document_count integer; v_digest_count integer; v_now timestamptz;
    v_source_version integer; v_source_documents jsonb; v_source_created timestamptz;
BEGIN
"""

OPERATIONS.append(operation("tax_review_read", (
    ("p_actor_id", "integer"), ("p_submission_id", "uuid"), ("p_policy_id", "uuid"),
    ("p_confirmation_digest", "text")), _TAX_REVIEW_DECLARATIONS + _TAX_REVIEW_SCOPE + r"""
    SELECT * INTO v_review FROM public.financial_aid_synthetictaxwagereview
      WHERE submission_id=v_final.id AND reviewer_id=p_actor_id AND reviewer_grant_id=v_grant
        AND policy_id=p_policy_id AND source_version=v_source_version AND tax_year=2025
        AND confirmation_digest=p_confirmation_digest AND reviewed_at>=v_grant_epoch
        AND reviewed_at>=v_source_created;
    IF NOT FOUND THEN RETURN pg_catalog.jsonb_build_object('receipt',NULL); END IF;
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object(
        'id',v_review.id,'action_id',v_review.action_id,'submission_id',v_review.submission_id,
        'policy_id',v_review.policy_id,'reviewer_id',v_review.reviewer_id,'reviewer_grant_id',v_review.reviewer_grant_id,
        'source_version',v_review.source_version,'tax_year',v_review.tax_year,
        'confirmation_digest',v_review.confirmation_digest,'reviewed_at',v_review.reviewed_at,
        'review_ciphertext_hex',pg_catalog.encode(v_review.review_ciphertext,'hex'),
        'created_at',v_review.created_at,'updated_at',v_review.updated_at));
END;
""", "jsonb"))

OPERATIONS.append(operation("tax_review_append", (
    ("p_review_id", "uuid"), ("p_action_id", "uuid"), ("p_actor_id", "integer"),
    ("p_submission_id", "uuid"), ("p_policy_id", "uuid"), ("p_confirmation_digest", "text"),
    ("p_reviewed_at", T), ("p_review_ciphertext", "bytea")), _TAX_REVIEW_DECLARATIONS + _TAX_REVIEW_SCOPE + r"""
    v_now:=pg_catalog.clock_timestamp();
    IF p_review_id IS NULL OR p_review_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_reviewed_at IS NULL OR NOT pg_catalog.isfinite(p_reviewed_at)
       OR p_reviewed_at<v_source_created OR p_reviewed_at<v_grant_epoch OR p_reviewed_at>v_now
       OR p_review_ciphertext IS NULL OR octet_length(p_review_ciphertext) NOT BETWEEN 29 AND 32796 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review unavailable';
    END IF;
    SELECT * INTO v_review FROM public.financial_aid_synthetictaxwagereview WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_review.id,v_review.submission_id,v_review.policy_id,v_review.reviewer_id,v_review.reviewer_grant_id,
               v_review.source_version,v_review.tax_year,v_review.confirmation_digest,v_review.reviewed_at,v_review.review_ciphertext)
           IS DISTINCT FROM ROW(p_review_id,v_final.id,p_policy_id,p_actor_id,v_grant,
               v_source_version,2025::smallint,p_confirmation_digest::varchar,p_reviewed_at,p_review_ciphertext) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review action conflict';
        END IF;
        RETURN v_review.id;
    END IF;
    IF EXISTS (SELECT 1 FROM public.financial_aid_synthetictaxwagereview
        WHERE confirmation_digest=p_confirmation_digest OR id=p_review_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted tax review action conflict';
    END IF;
    INSERT INTO public.financial_aid_synthetictaxwagereview
      (id,created_at,updated_at,action_id,submission_id,policy_id,reviewer_id,reviewer_grant_id,
       source_version,tax_year,confirmation_digest,reviewed_at,review_ciphertext)
      VALUES(p_review_id,v_now,v_now,p_action_id,v_final.id,p_policy_id,p_actor_id,v_grant,
       v_source_version,2025,p_confirmation_digest,p_reviewed_at,p_review_ciphertext);
    RETURN p_review_id;
END;
"""))

_DURABLE_CURRENT_CONTRIBUTOR_SCOPE = r"""EXISTS (SELECT 1 FROM public.schools_syntheticfinancialscopeadmission admission
        WHERE admission.school_id=v_app.school_id AND admission.household_id=v_app.household_id
          AND admission.academic_year_id=v_app.academic_year_id AND admission.revoked_at IS NULL)"""
_DURABLE_CONTRIBUTOR_EVIDENCE_MATCH = r"""g.application_id=e.application_id AND g.id=e.grant_id
              AND g.user_id=e.actor_user_id AND g.member_id=e.member_id
              AND g.questionnaire_revision=e.questionnaire_revision AND g.binding_sha256=e.grant_sha256"""

_PRIVATE_REVIEW_ARGUMENTS = (("p_actor_id", "integer"), ("p_application_id", "uuid"))
_PRIVATE_REVIEW_SCOPE = r"""
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND OR NOT public.jireh_restricted_lock_authority_v1(
        p_actor_id,v_app.school_id,'PRIVATE_CONTRIBUTOR_REVIEW')
       OR NOT EXISTS (SELECT 1 FROM public.auth_user u WHERE u.id=p_actor_id AND u.is_active AND NOT u.is_superuser)
       OR EXISTS (SELECT 1 FROM public.schools_householdaccess h
          WHERE h.household_id=v_app.household_id AND h.user_id=p_actor_id AND h.is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private contributor review unavailable';
    END IF;
    PERFORM 1 FROM public.financial_aid_aidapplication a
      JOIN public.schools_household h ON h.id=a.household_id AND h.school_id=a.school_id AND h.is_active
      JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
      WHERE a.id=v_app.id AND a.status='DRAFT' FOR UPDATE OF a;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private contributor review unavailable';
    END IF;
    SELECT revision INTO v_revision FROM public.financial_aid_syntheticquestionnairedraft WHERE application_id=v_app.id;
"""
_PRIVATE_EVIDENCE_CURRENT = r"""
    e.application_id=v_app.id AND e.questionnaire_revision=v_revision AND e.actor_user_id<>p_actor_id
    AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorevidence n
        WHERE n.grant_id=e.grant_id AND n.revision>e.revision)
"""
_PRIVATE_EVIDENCE_CURRENT += r"""
    AND (NOT (pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_') OR (
        """ + _DURABLE_CURRENT_CONTRIBUTOR_SCOPE + r"""
        AND EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorgrant g
            WHERE """ + _DURABLE_CONTRIBUTOR_EVIDENCE_MATCH + r"""
              AND g.revoked_at IS NULL AND g.expires_at>pg_catalog.clock_timestamp())))
"""
_PRIVATE_REVIEW_MATCH = r"""
    SELECT e.id,e.application_id,e.actor_user_id,e.grant_id,e.member_id,e.questionnaire_revision,e.revision,
        e.grant_sha256,e.policy_sha256,e.reporting_year,e.balance_date,e.ciphertext
      INTO v_evidence FROM public.financial_aid_syntheticcontributorevidence e
      WHERE e.id=p_evidence_id AND """ + _PRIVATE_EVIDENCE_CURRENT + r""";
"""
_PRIVATE_REVIEW_DECLARATIONS = "DECLARE v_app public.financial_aid_aidapplication; v_revision integer;"

OPERATIONS.append(operation("private_contributor_review_list", _PRIVATE_REVIEW_ARGUMENTS,
    _PRIVATE_REVIEW_DECLARATIONS + "\nBEGIN\n" + _PRIVATE_REVIEW_SCOPE + r"""
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object(
        'ids',coalesce(pg_catalog.jsonb_agg(ids.id ORDER BY ids.id),'[]'::jsonb)))
      FROM (SELECT e.id FROM public.financial_aid_syntheticcontributorevidence e WHERE """ + _PRIVATE_EVIDENCE_CURRENT + r"""
          ORDER BY e.id LIMIT 101) AS ids;
END;
""", "jsonb"))

OPERATIONS.append(operation("private_contributor_review_read", (*_PRIVATE_REVIEW_ARGUMENTS, ("p_evidence_id", "uuid")),
    _PRIVATE_REVIEW_DECLARATIONS + r"""
    v_evidence record; v_receipt jsonb;
BEGIN
""" + _PRIVATE_REVIEW_SCOPE + _PRIVATE_REVIEW_MATCH + r"""
    IF NOT FOUND THEN RETURN pg_catalog.jsonb_build_object('receipt',NULL); END IF;
    SELECT pg_catalog.jsonb_build_object('id',r.id,'action_id',r.action_id,'reviewer_id',r.reviewer_id,
        'reviewer_grant_id',r.reviewer_grant_id,'evidence_sha256',r.evidence_sha256,'outcome',r.outcome)
      INTO v_receipt
      FROM public.financial_aid_syntheticcontributorevidencereview r
      JOIN public.schools_schoolstaffaccess g ON g.id=r.reviewer_grant_id AND g.user_id=r.reviewer_id
        AND g.is_active AND g.role='AID_DIRECTOR' AND g.school_id=v_app.school_id
      JOIN public.auth_user u ON u.id=g.user_id AND u.is_active AND NOT u.is_superuser
      WHERE r.evidence_id=v_evidence.id AND r.created_at>=g.updated_at
        AND EXISTS (SELECT 1 FROM public.auth_user_user_permissions up
          JOIN public.auth_permission p ON p.id=up.permission_id
          JOIN public.django_content_type ct ON ct.id=p.content_type_id
          WHERE up.user_id=u.id AND ct.app_label='financial_aid' AND ct.model='syntheticcontributorevidencereview'
            AND p.codename='review_private_contributor_evidence')
        AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess h
          WHERE h.household_id=v_app.household_id AND h.user_id=u.id AND h.is_active)
        AND NOT EXISTS (SELECT 1 FROM public.schools_granttransitionevent event
          WHERE event.grant_kind='STAFF' AND event.grant_id=g.id AND event.created_at>r.created_at);
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object(
        'review',v_receipt,'evidence',pg_catalog.jsonb_build_object(
        'id',v_evidence.id,'application_id',v_evidence.application_id,'actor_user_id',v_evidence.actor_user_id,
        'grant_id',v_evidence.grant_id,'member_id',v_evidence.member_id,
        'questionnaire_revision',v_evidence.questionnaire_revision,'revision',v_evidence.revision,
        'grant_sha256',v_evidence.grant_sha256,'policy_sha256',v_evidence.policy_sha256,
        'reporting_year',v_evidence.reporting_year,'balance_date',v_evidence.balance_date,
        'ciphertext_hex',pg_catalog.encode(v_evidence.ciphertext,'hex'))));
END;
""", "jsonb"))

OPERATIONS.append(operation("private_contributor_review_append", (*_PRIVATE_REVIEW_ARGUMENTS,
    ("p_evidence_id", "uuid"), ("p_review_id", "uuid"), ("p_action_id", "uuid"),
    ("p_evidence_digest", "text"), ("p_outcome", "text")),
    _PRIVATE_REVIEW_DECLARATIONS + r"""
    v_evidence record; v_prior record;
    v_grant uuid; v_epoch timestamptz; v_now timestamptz;
BEGIN
""" + _PRIVATE_REVIEW_SCOPE + _PRIVATE_REVIEW_MATCH + r"""
    IF NOT FOUND OR p_evidence_digest IS DISTINCT FROM pg_catalog.encode(pg_catalog.sha256(v_evidence.ciphertext),'hex')
       OR p_review_id IS NULL OR p_review_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_outcome IS NULL OR p_outcome NOT IN ('VERIFIED','NEEDS_CORRECTION') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private contributor review unavailable';
    END IF;
    SELECT id,updated_at INTO v_grant,v_epoch FROM public.schools_schoolstaffaccess
      WHERE school_id=v_app.school_id AND user_id=p_actor_id AND is_active AND role='AID_DIRECTOR';
    SELECT GREATEST(v_epoch,max(created_at)) INTO v_epoch FROM public.schools_granttransitionevent
      WHERE grant_kind='STAFF' AND grant_id=v_grant AND school_id=v_app.school_id;
    SELECT id,action_id,reviewer_id,reviewer_grant_id,evidence_sha256,outcome,created_at INTO v_prior
      FROM public.financial_aid_syntheticcontributorevidencereview WHERE evidence_id=p_evidence_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.action_id,v_prior.reviewer_id,v_prior.reviewer_grant_id,v_prior.evidence_sha256,v_prior.outcome)
           IS DISTINCT FROM ROW(p_review_id,p_action_id,p_actor_id,v_grant,p_evidence_digest::varchar,p_outcome::varchar)
           OR v_prior.created_at<v_epoch THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private contributor review conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    IF EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorevidencereview WHERE action_id=p_action_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private contributor review conflict';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticcontributorevidencereview
      (id,created_at,updated_at,evidence_id,reviewer_id,reviewer_grant_id,action_id,evidence_sha256,outcome)
      VALUES(p_review_id,v_now,v_now,p_evidence_id,p_actor_id,v_grant,p_action_id,p_evidence_digest,p_outcome);
    RETURN p_review_id;
END;
"""))


# The trusted application authenticates the protected manifest and encrypted draft.
# These routines independently serialize and validate the relational binding.
_COLLECTION_ARGUMENTS = (
    ("p_actor_id", "integer"), ("p_application_id", "uuid"), ("p_grant_id", "uuid"),
    ("p_member_id", "uuid"), ("p_questionnaire_revision", "integer"), ("p_grant_sha256", "text"),
    ("p_policy_sha256", "text"), ("p_reporting_year", "integer"), ("p_balance_date", "text"),
    ("p_expires_at", T),
)
_COLLECTION_SCOPE = r"""
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
    PERFORM 1 FROM public.auth_user u WHERE u.id=p_actor_id AND u.is_active AND NOT u.is_staff AND NOT u.is_superuser
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions x WHERE x.user_id=u.id)
      AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess x WHERE x.user_id=u.id AND x.is_active)
      AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess x
        WHERE x.user_id=u.id AND x.household_id=v_app.household_id AND x.is_active)
      FOR UPDATE OF u;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
    PERFORM 1 FROM public.financial_aid_aidapplication a
      JOIN public.schools_household h ON h.id=a.household_id AND h.school_id=a.school_id AND h.is_active
      JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
      WHERE a.id=v_app.id AND a.school_id=v_app.school_id AND a.household_id=v_app.household_id
        AND a.academic_year_id=v_app.academic_year_id AND a.status='DRAFT' FOR UPDATE OF a;
    IF NOT FOUND OR p_expires_at IS NULL OR p_expires_at<=pg_catalog.clock_timestamp()
       OR p_grant_id IS NULL OR p_grant_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_member_id IS NULL OR p_member_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_questionnaire_revision IS NULL OR p_questionnaire_revision<1
       OR p_grant_sha256 IS NULL OR p_grant_sha256 !~ '^[0-9a-f]{64}$'
       OR p_policy_sha256 IS NULL OR p_policy_sha256 !~ '^[0-9a-f]{64}$'
       OR p_reporting_year IS NULL OR p_reporting_year NOT BETWEEN 1900 AND 9998
       OR p_balance_date IS NULL OR p_balance_date !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticquestionnairedraft q
          WHERE q.application_id=v_app.id AND q.revision=p_questionnaire_revision)
       OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticaidpolicyrevision p
          WHERE p.school_id=v_app.school_id AND p.academic_year_id=v_app.academic_year_id
            AND p.policy_sha256=p_policy_sha256)
       OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorevidence e
          WHERE e.grant_id=p_grant_id AND ROW(e.application_id,e.actor_user_id,e.member_id,e.questionnaire_revision,
              e.grant_sha256,e.policy_sha256,e.reporting_year,e.balance_date)
            IS DISTINCT FROM ROW(v_app.id,p_actor_id,p_member_id,p_questionnaire_revision,
              p_grant_sha256::varchar,p_policy_sha256::varchar,p_reporting_year,p_balance_date::varchar)) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
"""
# Validate the migration-owned grant after the existing school-first lock.
_COLLECTION_SCOPE += r"""
    IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
       AND (NOT """ + _DURABLE_CURRENT_CONTRIBUTOR_SCOPE + r"""
            OR NOT EXISTS (
                SELECT 1 FROM public.financial_aid_syntheticcontributorgrant g
                WHERE g.application_id=v_app.id AND g.id=p_grant_id
                  AND g.user_id=p_actor_id AND g.member_id=p_member_id
                  AND g.questionnaire_revision=p_questionnaire_revision
                  AND g.binding_sha256=p_grant_sha256 AND g.expires_at=p_expires_at
                  AND g.revoked_at IS NULL AND g.expires_at>pg_catalog.clock_timestamp()
            )) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable contributor authorization unavailable';
    END IF;
"""
_COLLECTION_WIRE = r"""
    pg_catalog.jsonb_build_object('id',e.id,'application_id',e.application_id,'actor_user_id',e.actor_user_id,
        'grant_id',e.grant_id,'member_id',e.member_id,'action_id',e.action_id,
        'questionnaire_revision',e.questionnaire_revision,'revision',e.revision,'grant_sha256',e.grant_sha256,
        'policy_sha256',e.policy_sha256,'reporting_year',e.reporting_year,'balance_date',e.balance_date,
        'ciphertext_hex',pg_catalog.encode(e.ciphertext,'hex'))
"""

OPERATIONS.append(operation("private_contributor_collect_read", (*_COLLECTION_ARGUMENTS, ("p_action_id", "uuid")),
    "DECLARE v_app public.financial_aid_aidapplication; v_latest jsonb; v_prior jsonb;\nBEGIN\n"
    + _COLLECTION_SCOPE + "SELECT " + _COLLECTION_WIRE + r"""
      INTO v_latest FROM public.financial_aid_syntheticcontributorevidence e
      WHERE e.grant_id=p_grant_id ORDER BY e.revision DESC LIMIT 1;
    SELECT """ + _COLLECTION_WIRE + r"""
      INTO v_prior FROM public.financial_aid_syntheticcontributorevidence e
      WHERE e.grant_id=p_grant_id AND e.action_id=p_action_id;
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object('latest',v_latest,'prior',v_prior));
END;
""", "jsonb"))

OPERATIONS.append(operation("private_contributor_collect_append", (*_COLLECTION_ARGUMENTS, ("p_action_id", "uuid"),
    ("p_evidence_id", "uuid"), ("p_expected_revision", "integer"), ("p_ciphertext", "bytea")),
    r"""
DECLARE v_app public.financial_aid_aidapplication; v_prior record; v_revision integer; v_now timestamptz;
BEGIN
""" + _COLLECTION_SCOPE + r"""
    IF p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_evidence_id IS NULL OR p_evidence_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_expected_revision IS NULL OR p_expected_revision<0 OR p_expected_revision>=2147483647
       OR p_ciphertext IS NULL OR pg_catalog.octet_length(p_ciphertext) NOT BETWEEN 29 AND 32796 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
    SELECT id,grant_id,revision,ciphertext INTO v_prior
      FROM public.financial_aid_syntheticcontributorevidence WHERE action_id=p_action_id;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.grant_id,v_prior.revision,v_prior.ciphertext)
           IS DISTINCT FROM ROW(p_evidence_id,p_grant_id,p_expected_revision+1,p_ciphertext) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    SELECT coalesce(max(revision),0) INTO v_revision
      FROM public.financial_aid_syntheticcontributorevidence WHERE grant_id=p_grant_id;
    IF v_revision IS DISTINCT FROM p_expected_revision THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection conflict';
    END IF;
    v_now:=pg_catalog.clock_timestamp();
    IF p_expires_at<=v_now THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted contributor collection unavailable';
    END IF;
    INSERT INTO public.financial_aid_syntheticcontributorevidence
      (id,created_at,updated_at,application_id,actor_user_id,grant_id,member_id,action_id,
       questionnaire_revision,revision,grant_sha256,policy_sha256,reporting_year,balance_date,ciphertext)
      VALUES(p_evidence_id,v_now,v_now,v_app.id,p_actor_id,p_grant_id,p_member_id,p_action_id,
       p_questionnaire_revision,p_expected_revision+1,p_grant_sha256,p_policy_sha256,p_reporting_year,p_balance_date,p_ciphertext);
    RETURN p_evidence_id;
END;
"""))

# The application authenticates the encrypted household profile and registry.
# The journal independently binds the decision to every current evidence row,
# its immutable verification receipt, the encrypted questionnaire and policy.
_RECONCILIATION_DECLARATIONS = r"""
    v_q public.financial_aid_syntheticquestionnairedraft;
    v_count integer; v_valid integer; v_policies integer; v_policy text;
    v_evidence jsonb; v_basis jsonb; v_registry text; v_basis_digest text; v_evidence_key text;
    v_grant_expiry timestamptz;
"""
_RECONCILIATION_BASIS = r"""
    SELECT * INTO v_q FROM public.financial_aid_syntheticquestionnairedraft WHERE application_id=v_app.id;
    IF FOUND THEN
        WITH latest AS (
            SELECT e.id,e.grant_id,e.actor_user_id,e.questionnaire_revision,e.revision,e.policy_sha256,
                   e.grant_sha256,e.ciphertext FROM public.financial_aid_syntheticcontributorevidence e
            WHERE e.application_id=v_app.id AND NOT EXISTS (
                SELECT 1 FROM public.financial_aid_syntheticcontributorevidence n
                WHERE n.grant_id=e.grant_id AND n.revision>e.revision)
              AND (NOT (pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_') OR (
                  e.questionnaire_revision=v_q.revision
                  AND EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorgrant g
                      WHERE """ + _DURABLE_CONTRIBUTOR_EVIDENCE_MATCH + r"""
              AND g.revoked_at IS NULL AND g.expires_at>pg_catalog.clock_timestamp())))
        ), verified AS (
            SELECT e.id,r.id AS review_id,r.evidence_sha256
            FROM latest e
            JOIN public.financial_aid_syntheticcontributorevidencereview r ON r.evidence_id=e.id
                AND r.outcome='VERIFIED' AND r.reviewer_id<>e.actor_user_id
                AND r.evidence_sha256=pg_catalog.encode(pg_catalog.sha256(e.ciphertext),'hex')
            JOIN public.schools_schoolstaffaccess g ON g.id=r.reviewer_grant_id AND g.user_id=r.reviewer_id
                AND g.school_id=v_app.school_id AND g.is_active AND g.role='AID_DIRECTOR' AND r.created_at>=g.updated_at
            JOIN public.auth_user u ON u.id=r.reviewer_id AND u.is_active AND NOT u.is_superuser
            JOIN public.auth_user contributor ON contributor.id=e.actor_user_id AND contributor.is_active
                AND NOT contributor.is_staff AND NOT contributor.is_superuser
            WHERE e.questionnaire_revision=v_q.revision
              AND public.jireh_restricted_lock_authority_v1(r.reviewer_id,v_app.school_id,'PRIVATE_CONTRIBUTOR_REVIEW')
              AND EXISTS (SELECT 1 FROM public.financial_aid_syntheticaidpolicyrevision p
                  WHERE p.school_id=v_app.school_id AND p.academic_year_id=v_app.academic_year_id
                    AND p.policy_sha256=e.policy_sha256)
              AND EXISTS (SELECT 1 FROM public.auth_user_user_permissions up JOIN public.auth_permission p ON p.id=up.permission_id
                  JOIN public.django_content_type ct ON ct.id=p.content_type_id WHERE up.user_id=u.id
                    AND ct.app_label='financial_aid' AND ct.model='syntheticcontributorevidencereview'
                    AND p.codename='review_private_contributor_evidence')
              AND NOT EXISTS (SELECT 1 FROM public.schools_granttransitionevent event
                  WHERE event.grant_kind='STAFF' AND event.grant_id=g.id AND event.created_at>r.created_at)
              AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess h WHERE h.household_id=v_app.household_id
                    AND h.is_active AND h.user_id IN (u.id,contributor.id))
              AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups x WHERE x.user_id=contributor.id)
              AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions x WHERE x.user_id=contributor.id)
              AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess x WHERE x.user_id=contributor.id AND x.is_active)
        )
        SELECT count(*),count(r.review_id),count(DISTINCT e.policy_sha256),min(e.policy_sha256),
            pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.id,r.review_id,e.grant_sha256,r.evidence_sha256) ORDER BY e.id),
            pg_catalog.string_agg(e.id::text||'|'||r.review_id::text||'|'||e.grant_sha256||'|'||r.evidence_sha256,'|' ORDER BY e.id),
            pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                pg_catalog.string_agg(e.grant_sha256,'|' ORDER BY e.grant_sha256),'UTF8')),'hex')
        INTO v_count,v_valid,v_policies,v_policy,v_evidence,v_evidence_key,v_registry
        FROM latest e LEFT JOIN verified r ON r.id=e.id;
        IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_' THEN
            SELECT min(g.expires_at) INTO v_grant_expiry
              FROM public.financial_aid_syntheticcontributorgrant g
              WHERE g.application_id=v_app.id AND g.questionnaire_revision=v_q.revision
                AND g.revoked_at IS NULL AND g.expires_at>pg_catalog.clock_timestamp();
        END IF;
        IF v_count BETWEEN 1 AND 100 AND v_count=v_valid AND v_policies=1
           AND (NOT (pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_') OR (
                """ + _DURABLE_CURRENT_CONTRIBUTOR_SCOPE + r"""
                AND v_grant_expiry IS NOT NULL
                AND v_count=(SELECT count(DISTINCT g.member_id)
                    FROM public.financial_aid_syntheticcontributorgrant g WHERE g.application_id=v_app.id)
                AND v_count=(SELECT count(*) FROM public.financial_aid_syntheticcontributorgrant g
                    WHERE g.application_id=v_app.id AND g.questionnaire_revision=v_q.revision)
                AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticcontributorevidence e
                    WHERE e.application_id=v_app.id AND NOT EXISTS (
                        SELECT 1 FROM public.financial_aid_syntheticcontributorgrant g
                        WHERE """ + _DURABLE_CONTRIBUTOR_EVIDENCE_MATCH + r"""))
           ))
           AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticfinalsubmission f
                WHERE f.application_id=v_app.id AND (f.questionnaire_id IS DISTINCT FROM v_q.id
                    OR f.questionnaire_revision IS DISTINCT FROM v_q.revision
                    OR f.questionnaire_ciphertext IS DISTINCT FROM v_q.ciphertext
                    OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticamendmentdecision d
                        WHERE d.submission_id=f.id AND d.outcome='APPROVED'))) THEN
            v_basis:=pg_catalog.jsonb_build_object('questionnaire_id',v_q.id,'questionnaire_revision',v_q.revision,
                'questionnaire_sha256',pg_catalog.encode(pg_catalog.sha256(v_q.ciphertext),'hex'),
                'policy_sha256',v_policy,'evidence',v_evidence);
            v_basis_digest:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                'private-contributor-reconciliation-v1|'||v_registry||'|'||v_q.id::text||'|'||v_q.revision::text||'|'
                ||(v_basis->>'questionnaire_sha256')||'|'||v_policy||'|'||v_evidence_key,'UTF8')),'hex');
        END IF;
    END IF;
"""

_RECONCILIATION_WIRE = """pg_catalog.jsonb_build_object('id',r.id,'action_id',r.action_id,'reviewer_id',r.reviewer_id,
        'reviewer_grant_id',r.reviewer_grant_id,'basis_sha256',r.basis_sha256,'outcome',r.outcome)"""

OPERATIONS.append(operation("private_contributor_reconciliation_read", (*_PRIVATE_REVIEW_ARGUMENTS,
    ("p_basis_sha256", "text")), _PRIVATE_REVIEW_DECLARATIONS + "\nBEGIN\n" + _PRIVATE_REVIEW_SCOPE + r"""
    RETURN pg_catalog.jsonb_build_object('receipt', (SELECT """ + _RECONCILIATION_WIRE + r"""
      FROM public.financial_aid_syntheticcontributorreconciliation r
      WHERE r.application_id=v_app.id AND r.basis_sha256=p_basis_sha256));
END;
""", "jsonb"))

OPERATIONS.append(operation("private_contributor_reconciliation_append", (*_PRIVATE_REVIEW_ARGUMENTS,
    ("p_decision_id", "uuid"), ("p_action_id", "uuid"), ("p_basis", "jsonb"), ("p_basis_sha256", "text"),
    ("p_registry_sha256", "text"), ("p_expires_at", T), ("p_outcome", "text")),
    _PRIVATE_REVIEW_DECLARATIONS + _RECONCILIATION_DECLARATIONS + r"""
    v_prior public.financial_aid_syntheticcontributorreconciliation; v_grant uuid; v_now timestamptz;
BEGIN
""" + _PRIVATE_REVIEW_SCOPE + _RECONCILIATION_BASIS + r"""
    v_now:=pg_catalog.clock_timestamp();
    IF v_basis IS NULL OR p_basis IS DISTINCT FROM v_basis OR p_registry_sha256 IS DISTINCT FROM v_registry
       OR p_basis_sha256 IS DISTINCT FROM v_basis_digest
       OR p_expires_at IS NULL OR NOT pg_catalog.isfinite(p_expires_at) OR p_expires_at<=v_now
       OR ((pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_') AND p_expires_at IS DISTINCT FROM v_grant_expiry)
       OR p_decision_id IS NULL OR p_decision_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR p_outcome IS NULL OR p_outcome NOT IN ('INCLUDED','NEEDS_CORRECTION') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private reconciliation basis unavailable';
    END IF;
    SELECT g.id INTO v_grant FROM public.schools_schoolstaffaccess g WHERE g.school_id=v_app.school_id
        AND g.user_id=p_actor_id AND g.is_active AND g.role='AID_DIRECTOR';
    IF NOT FOUND THEN RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private reconciliation authority unavailable'; END IF;
    SELECT * INTO v_prior FROM public.financial_aid_syntheticcontributorreconciliation
        WHERE application_id=v_app.id AND basis_sha256=p_basis_sha256;
    IF FOUND THEN
        IF ROW(v_prior.id,v_prior.action_id,v_prior.reviewer_id,v_prior.reviewer_grant_id,v_prior.basis,
               v_prior.registry_sha256,v_prior.expires_at,v_prior.outcome)
           IS DISTINCT FROM ROW(p_decision_id,p_action_id,p_actor_id,v_grant,v_basis,
               p_registry_sha256::varchar,p_expires_at,p_outcome::varchar) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private reconciliation conflict';
        END IF;
        RETURN v_prior.id;
    END IF;
    INSERT INTO public.financial_aid_syntheticcontributorreconciliation
      (id,created_at,updated_at,application_id,reviewer_id,reviewer_grant_id,action_id,
       basis,basis_sha256,registry_sha256,expires_at,outcome)
      VALUES(p_decision_id,v_now,v_now,v_app.id,p_actor_id,v_grant,p_action_id,
        v_basis,p_basis_sha256,v_registry,p_expires_at,p_outcome);
    RETURN p_decision_id;
END;
"""))

# The existing reason-free hold lookup remains a raw evidence-existence check.
# A family or director receives only the opaque proof digest, never the receipt
# contents. The application must separately compare the live manifest digest.
OPERATIONS.append(operation("private_contributor_reconciliation_current", (*_PRIVATE_REVIEW_ARGUMENTS,
    ("p_registry_sha256", "text")), r"""
DECLARE v_app public.financial_aid_aidapplication; v_digest text;
""" + _RECONCILIATION_DECLARATIONS + r"""
BEGIN
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private reconciliation scope unavailable';
    END IF;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted private reconciliation scope unavailable';
    END IF;
    SELECT * INTO v_app FROM public.financial_aid_aidapplication WHERE id=p_application_id FOR UPDATE;
    IF NOT public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id) THEN
        RETURN pg_catalog.jsonb_build_object('receipt',NULL);
    END IF;
""" + _RECONCILIATION_BASIS + r"""
    IF v_basis IS NOT NULL AND (p_registry_sha256 IS NULL OR p_registry_sha256=v_registry) THEN
        SELECT r.basis_sha256 INTO v_digest FROM public.financial_aid_syntheticcontributorreconciliation r
        JOIN public.schools_schoolstaffaccess g ON g.id=r.reviewer_grant_id AND g.user_id=r.reviewer_id
            AND g.school_id=v_app.school_id AND g.is_active AND g.role='AID_DIRECTOR' AND r.created_at>=g.updated_at
        JOIN public.auth_user u ON u.id=r.reviewer_id AND u.is_active AND NOT u.is_superuser
        WHERE r.application_id=v_app.id AND r.outcome='INCLUDED' AND r.basis=v_basis
            AND r.basis_sha256=v_basis_digest
            AND public.jireh_restricted_lock_authority_v1(r.reviewer_id,v_app.school_id,'PRIVATE_CONTRIBUTOR_REVIEW')
            AND r.registry_sha256=v_registry AND r.expires_at>pg_catalog.clock_timestamp()
            AND (NOT (pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_') OR r.expires_at=v_grant_expiry)
            AND EXISTS (SELECT 1 FROM public.auth_user_user_permissions up JOIN public.auth_permission p ON p.id=up.permission_id
                JOIN public.django_content_type ct ON ct.id=p.content_type_id WHERE up.user_id=u.id
                  AND ct.app_label='financial_aid' AND ct.model='syntheticcontributorevidencereview'
                  AND p.codename='review_private_contributor_evidence')
            AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess h WHERE h.household_id=v_app.household_id
                  AND h.user_id=u.id AND h.is_active)
            AND NOT EXISTS (SELECT 1 FROM public.schools_granttransitionevent event WHERE event.grant_kind='STAFF'
                  AND event.grant_id=g.id AND event.created_at>r.created_at)
        ORDER BY r.created_at DESC,r.id LIMIT 1;
    END IF;
    RETURN pg_catalog.jsonb_build_object('receipt',CASE WHEN v_digest IS NULL THEN NULL
        ELSE pg_catalog.jsonb_build_object('basis_sha256',v_digest) END);
END;
""", "jsonb"))


def contributor_unresolved(actor, application):
    return (f"(public.jireh_restricted_private_contributor_hold_v1({actor},{application}) AND "
            f"(public.jireh_restricted_private_contributor_reconciliation_current_v1({actor},{application},NULL)"
            "->'receipt'->>'basis_sha256') IS NULL)")


# Existing submission and assessment paths keep their other controls. Only
# replace the unconditional evidence hold with the exact current-proof check.
for index, routine in enumerate(OPERATIONS):
    if routine.name in {"jireh_restricted_private_contributor_hold_v1",
                        "jireh_restricted_private_contributor_reconciliation_current_v1"}:
        continue
    anchor = "public.jireh_restricted_private_contributor_hold_v1(p_actor_id,v_app.id)"
    if anchor in routine.body:
        OPERATIONS[index] = replace(routine, body=routine.body.replace(anchor, contributor_unresolved("p_actor_id", "v_app.id")))

_DIRECTOR_SESSION_SCOPE = (
    ("p_actor_id", "integer"), ("p_school_id", "uuid"), ("p_academic_year_id", "uuid"),
    ("p_grant_id", "uuid"),
)
_DIRECTOR_SESSION_AUTHORITY = """
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed'
       OR public.jireh_restricted_lock_authority_v1(p_actor_id,p_school_id,'DECIDE_STUDENT') IS DISTINCT FROM true
       OR public.jireh_sub_aid_authority(p_actor_id,p_grant_id,p_school_id,
                                          'decide_synthetic_student_aid') IS DISTINCT FROM true THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted director session unavailable';
    END IF;
    PERFORM 1 FROM public.schools_academicyear
      WHERE id=p_academic_year_id AND school_id=p_school_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted director session unavailable';
    END IF;
"""
_DIRECTOR_SESSION_ROWS = """
      WHERE school_id=p_school_id AND academic_year_id=p_academic_year_id
        AND actor_user_id=p_actor_id AND actor_grant_id=p_grant_id
"""

OPERATIONS.extend((
    operation("director_session_read", (*_DIRECTOR_SESSION_SCOPE, ("p_session_id", "uuid"),
        ("p_lookup", "text"), ("p_identity", "uuid"), ("p_before", "integer")), """
DECLARE v_event public.financial_aid_syntheticdirectorawardsessionevent;
    v_sessions jsonb;
BEGIN
""" + _DIRECTOR_SESSION_AUTHORITY + """
    IF p_lookup='sessions' THEN
        SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
            'session_id',session_id,'stage',stage,'revision',revision) ORDER BY created_at DESC,session_id)
        INTO v_sessions FROM (
            SELECT * FROM (
                SELECT DISTINCT ON (session_id) session_id, stage, revision, created_at
                FROM public.financial_aid_syntheticdirectorawardsessionevent
""" + _DIRECTOR_SESSION_ROWS + """
                ORDER BY session_id, revision DESC
            ) recent ORDER BY created_at DESC,session_id LIMIT 25
        ) limited;
        RETURN pg_catalog.jsonb_build_object('receipt',
            pg_catalog.jsonb_build_object('sessions',COALESCE(v_sessions,'[]'::jsonb)));
    END IF;
    IF p_lookup IS NULL OR p_lookup NOT IN ('head','action','event','staged') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted director session unavailable';
    END IF;
    SELECT * INTO v_event FROM public.financial_aid_syntheticdirectorawardsessionevent
""" + _DIRECTOR_SESSION_ROWS + """
      AND session_id=p_session_id AND (
          p_lookup='head' OR (p_lookup='action' AND action_id=p_identity)
          OR (p_lookup='event' AND id=p_identity)
          OR (p_lookup='staged' AND stage='AWARDS_STAGED' AND revision<p_before))
      ORDER BY revision DESC LIMIT 1;
    RETURN pg_catalog.jsonb_build_object('receipt',CASE WHEN FOUND THEN pg_catalog.jsonb_build_object(
        'id',v_event.id,'action_id',v_event.action_id,'revision',v_event.revision,'stage',v_event.stage,
        'ciphertext',pg_catalog.encode(v_event.payload_ciphertext,'hex')) ELSE NULL END);
END;
""", result_type="jsonb"),
    operation("director_session_append", (*_DIRECTOR_SESSION_SCOPE, ("p_session_id", "uuid"),
        ("p_event_id", "uuid"), ("p_action_id", "uuid"), ("p_revision", "integer"),
        ("p_stage", "text"), ("p_payload", "bytea")), """
DECLARE v_now timestamptz;
BEGIN
""" + _DIRECTOR_SESSION_AUTHORITY + """
    v_now := pg_catalog.clock_timestamp();
    INSERT INTO public.financial_aid_syntheticdirectorawardsessionevent
        (id,created_at,updated_at,school_id,academic_year_id,actor_user_id,actor_grant_id,
         session_id,action_id,revision,stage,payload_ciphertext)
    VALUES (p_event_id,v_now,v_now,p_school_id,p_academic_year_id,p_actor_id,p_grant_id,
            p_session_id,p_action_id,p_revision,p_stage,p_payload);
    RETURN p_event_id;
END;
"""),
))

_REQUEST_SCOPE = (("p_actor_id", "integer"), ("p_submission_id", "uuid"),
    ("p_grant_id", "uuid"), ("p_epoch", T), ("p_request_id", "uuid"), ("p_role", "text"))
_REQUEST_APPEND_FIELDS = (("p_event_id", "uuid"), ("p_action_id", "uuid"), ("p_revision", "integer"),
    ("p_stage", "text"), ("p_source_version", "integer"), ("p_source_digest", "text"), ("p_payload", "bytea"))

_REQUEST_ADMISSION_LOCK = f"""
    IF pg_catalog.left(SESSION_USER::text,23)='{DURABLE_CUSTOMER_ROLE_PREFIX}' THEN
        PERFORM 1 FROM public.schools_syntheticfinancialscopeadmission admission
          WHERE admission.school_id=v_app.school_id AND admission.household_id=v_app.household_id
            AND admission.academic_year_id=v_app.academic_year_id AND admission.revoked_at IS NULL
          FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable financial scope unavailable';
        END IF;
    END IF;
"""

_REQUEST_AUTHORITY = """
    SELECT a.* INTO v_app FROM public.financial_aid_aidapplication a
      JOIN public.financial_aid_syntheticfinalsubmission f ON f.application_id=a.id
      WHERE f.id=p_submission_id;
    IF NOT FOUND OR pg_catalog.current_setting('transaction_isolation') <> 'read committed'
       OR p_role IS NULL OR p_role NOT IN ('FAMILY','DIRECTOR') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence scope unavailable';
    END IF;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence school unavailable';
    END IF;
""" + _REQUEST_ADMISSION_LOCK + """
    IF p_role='FAMILY' THEN
        PERFORM 1 FROM public.schools_householdaccess g JOIN public.auth_user u ON u.id=g.user_id
          WHERE g.id=p_grant_id AND u.id=p_actor_id FOR UPDATE OF g,u;
        IF NOT FOUND OR NOT public.jireh_amendment_family(
            p_submission_id,p_grant_id,p_actor_id,p_epoch,pg_catalog.clock_timestamp()) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence family unavailable';
        END IF;
    ELSE
        IF NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'AMENDMENT_REVIEW')
           OR NOT public.jireh_amendment_reviewer(p_submission_id,p_grant_id,p_actor_id)
           OR NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess
                WHERE id=p_grant_id AND updated_at=p_epoch)
           OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticfinalsubmission
                WHERE id=p_submission_id AND actor_user_id=p_actor_id)
           OR EXISTS (SELECT 1 FROM public.schools_householdaccess
                WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence director unavailable';
        END IF;
    END IF;
"""

OPERATIONS.extend((
    operation("information_request_hold", (("p_submission_id", "uuid"), ("p_actor_id", "integer")), f"""
DECLARE v_app public.financial_aid_aidapplication; v_version integer;
BEGIN
    SELECT a.* INTO v_app FROM public.financial_aid_aidapplication a
      JOIN public.financial_aid_syntheticfinalsubmission f ON f.application_id=a.id
      WHERE f.id=p_submission_id;
    IF NOT FOUND OR NOT public.jireh_restricted_lock_authority_v1(p_actor_id,v_app.school_id,'ASSESS_SUBMITTED')
       OR EXISTS (SELECT 1 FROM public.schools_householdaccess
            WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence assessment scope unavailable';
    END IF;
    {_REQUEST_ADMISSION_LOCK}
    v_version := public.jireh_amendment_scope(p_submission_id,false);
    RETURN {_open_correspondence("p_submission_id", "v_version")};
END;
""", "boolean"),
    operation("information_request_read", (*_REQUEST_SCOPE, ("p_mode", "text")), f"""
DECLARE v_app public.financial_aid_aidapplication; v_events jsonb;
BEGIN
{_REQUEST_AUTHORITY}
    PERFORM public.jireh_amendment_scope(p_submission_id,false);
    IF p_mode='list' THEN
        SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('request_id',q.request_id,'stage',q.stage)
                                    ORDER BY q.created_at DESC,q.request_id) INTO v_events
        FROM (SELECT * FROM (
                SELECT DISTINCT ON (request_id) request_id,stage,created_at FROM {_REQUEST_TABLE}
                WHERE submission_id=p_submission_id AND stage IN ('DRAFT','PUBLISH','RESPOND','RESUME')
                  AND (p_role='DIRECTOR' OR stage<>'DRAFT')
                ORDER BY request_id,revision DESC
              ) latest ORDER BY created_at DESC,request_id LIMIT 50) q;
        RETURN pg_catalog.jsonb_build_object('receipt',
            pg_catalog.jsonb_build_object('requests',COALESCE(v_events,'[]'::jsonb)));
    ELSIF p_mode IS DISTINCT FROM 'history' OR p_request_id IS NULL THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence lookup unavailable';
    END IF;
    SELECT pg_catalog.jsonb_agg((pg_catalog.to_jsonb(e) - 'payload_ciphertext')
        || pg_catalog.jsonb_build_object('ciphertext',pg_catalog.encode(e.payload_ciphertext,'hex'))
        ORDER BY e.revision) INTO v_events
    FROM (SELECT * FROM {_REQUEST_TABLE} WHERE submission_id=p_submission_id AND request_id=p_request_id
          ORDER BY revision LIMIT 14) e
    WHERE (p_role='DIRECTOR' OR EXISTS (SELECT 1 FROM {_REQUEST_TABLE} published
        WHERE published.submission_id=p_submission_id AND published.request_id=p_request_id
          AND published.stage='PUBLISH'));
    RETURN pg_catalog.jsonb_build_object('receipt',
        pg_catalog.jsonb_build_object('events',COALESCE(v_events,'[]'::jsonb)));
END;
""", "jsonb"),
    operation("information_request_recipient", _REQUEST_SCOPE, f"""
DECLARE v_app public.financial_aid_aidapplication; v_contact jsonb;
BEGIN
{_REQUEST_AUTHORITY}
    PERFORM public.jireh_amendment_scope(p_submission_id,false);
    IF p_role<>'DIRECTOR' OR NOT EXISTS (SELECT 1 FROM {_REQUEST_TABLE}
        WHERE submission_id=p_submission_id AND request_id=p_request_id AND stage='PUBLISH') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence recipient unavailable';
    END IF;
    SELECT pg_catalog.jsonb_build_object('contact_id',c.id,'proof_id',p.id,'email',c.email,
        'grant_id',g.id,'grant_epoch',g.updated_at) INTO v_contact
      FROM public.financial_aid_syntheticfinalsubmission f
      JOIN public.schools_householdaccess g ON g.household_id=v_app.household_id AND g.user_id=f.actor_user_id
      JOIN public.schools_verifiedrecoverycontact c ON c.user_id=g.user_id AND c.superseded_at IS NULL
      JOIN public.schools_mailboxchallenge p ON p.id=c.proof_id AND p.user_id=c.user_id AND p.email=c.email
      WHERE f.id=p_submission_id AND g.is_active AND p.consumed_at IS NOT NULL
        AND c.email ~ '^[^@[:space:]]+@[^@[:space:]]+[.]invalid$'
        AND public.jireh_amendment_family(f.id,g.id,g.user_id,g.updated_at,pg_catalog.clock_timestamp());
    RETURN pg_catalog.jsonb_build_object('receipt',v_contact);
END;
""", "jsonb"),
    operation("information_request_append", (*_REQUEST_SCOPE, *_REQUEST_APPEND_FIELDS), """
BEGIN
    IF p_stage IS NULL OR p_stage NOT IN ('DRAFT','PUBLISH','RESPOND','RESUME') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence stage unavailable';
    END IF;
    RETURN public.jireh_restricted_information_request_append_evidence_v1(
        p_actor_id,p_submission_id,p_grant_id,p_epoch,p_request_id,p_role,p_event_id,p_action_id,
        p_revision,p_stage,p_source_version,p_source_digest,p_payload,NULL,NULL,NULL);
END;
"""),
    operation("information_request_append_evidence", (*_REQUEST_SCOPE, *_REQUEST_APPEND_FIELDS,
        ("p_attempt_id", "uuid"), ("p_recipient_digest", "text"), ("p_outcome", "text")), f"""
DECLARE v_app public.financial_aid_aidapplication; v_now timestamptz;
    v_source_digest text; v_decision uuid; v_proposal uuid; v_review_digest text;
BEGIN
{_REQUEST_AUTHORITY}
    IF p_request_id IS NULL OR p_stage IS NULL OR (p_role='FAMILY') <> (p_stage='RESPOND')
       OR public.jireh_amendment_scope(p_submission_id,true) IS DISTINCT FROM p_source_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence source or stage unavailable';
    END IF;
    IF p_source_version>1 THEN
        SELECT d.id,p.id,p.review_digest INTO STRICT v_decision,v_proposal,v_review_digest
           FROM public.financial_aid_syntheticamendmentdecision d
           JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
           JOIN public.financial_aid_syntheticamendmentproposal p ON p.id=r.proposal_id
           WHERE d.submission_id=p_submission_id AND d.applied_version=p_source_version
             AND d.outcome='APPROVED' AND r.purpose='CORRECTION_REQUEST';
    END IF;
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        public.jireh_sub_aid_canonical(pg_catalog.jsonb_build_array(
            'jireh:information-request:source:v1'::text,f.id,f.review_digest,
            pg_catalog.encode(pg_catalog.sha256(f.questionnaire_ciphertext),'hex'),
            pg_catalog.encode(pg_catalog.sha256(f.evidence_ciphertext),'hex'),p_source_version,
            v_proposal,v_review_digest,v_decision,false)), 'UTF8')), 'hex')
        INTO STRICT v_source_digest FROM public.financial_aid_syntheticfinalsubmission f
        WHERE f.id=p_submission_id;
    IF v_source_digest IS DISTINCT FROM p_source_digest THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence source digest changed';
    END IF;
    IF p_stage='DELIVERY_ATTEMPT' AND public.jireh_restricted_information_request_recipient_v1(
        p_actor_id,p_submission_id,p_grant_id,p_epoch,p_request_id,p_role)->'receipt'='null'::jsonb THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence recipient unavailable';
    END IF;
    IF p_stage='DRAFT' AND (SELECT count(*) FROM {_REQUEST_TABLE}
        WHERE submission_id=p_submission_id AND stage='DRAFT')>=50 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Correspondence request limit reached';
    END IF;
    v_now := pg_catalog.clock_timestamp();
    INSERT INTO {_REQUEST_TABLE}
        (id,created_at,updated_at,submission_id,request_id,action_id,revision,stage,
         source_version,source_digest,actor_user_id,grant_epoch,director_grant_id,household_grant_id,
         payload_ciphertext,delivery_attempt_id,recipient_binding_digest,delivery_outcome)
    VALUES (p_event_id,v_now,v_now,p_submission_id,p_request_id,p_action_id,p_revision,p_stage,
            p_source_version,p_source_digest,p_actor_id,p_epoch,
            CASE WHEN p_role='DIRECTOR' THEN p_grant_id END,
            CASE WHEN p_role='FAMILY' THEN p_grant_id END,p_payload,p_attempt_id,p_recipient_digest,p_outcome);
    RETURN p_event_id;
END;
"""),
))

# The dedicated runtime login is identifiable by PostgreSQL SESSION_USER.
# Configuration, SET ROLE and application-provided flags cannot opt it out.
# Existing fixture logins retain the reviewed legacy transition semantics.
# Every operation must have an explicit scope classification; additions fail
# source construction until the new operation has a durable scope boundary.
# No award-response table is directly accessible to either HTTP role.
# This read pins the exact case, actor, grant epoch and independent admission.
OPERATIONS.append(operation("award_response_read", (
    ("p_actor_id", "integer"), ("p_submission_id", "uuid"), ("p_grant_id", "uuid"),
    ("p_epoch", T), ("p_role", "text"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_household_id", "uuid"), ("p_application_id", "uuid"),
    ("p_offer_id", "uuid"), ("p_decision_id", "uuid")), """
DECLARE v_app public.financial_aid_aidapplication;
    v_offer public.financial_aid_syntheticawardresponseoffer;
    v_head public.financial_aid_syntheticawardresponsehead;
    v_amount bigint; v_events jsonb;
BEGIN
    SELECT a.* INTO v_app FROM public.financial_aid_aidapplication a
      JOIN public.financial_aid_syntheticfinalsubmission f ON f.application_id=a.id
      WHERE f.id=p_submission_id AND a.id=p_application_id AND a.school_id=p_school_id
        AND a.academic_year_id=p_academic_year_id AND a.household_id=p_household_id;
    IF NOT FOUND OR p_role IS NULL OR p_role NOT IN ('FAMILY','DIRECTOR')
       OR p_epoch IS NULL OR pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response scope unavailable';
    END IF;
    PERFORM 1 FROM public.schools_school WHERE id=v_app.school_id AND is_active FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response school unavailable';
    END IF;
""" + _REQUEST_ADMISSION_LOCK + """
    IF p_role='FAMILY' THEN
        PERFORM 1 FROM public.schools_householdaccess g JOIN public.auth_user u ON u.id=g.user_id
          WHERE g.id=p_grant_id AND u.id=p_actor_id FOR UPDATE OF g,u;
        IF NOT FOUND OR NOT public.jireh_amendment_family(
            p_submission_id,p_grant_id,p_actor_id,p_epoch,pg_catalog.clock_timestamp()) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response family unavailable';
        END IF;
    ELSE
        IF NOT public.jireh_sub_aid_authority(p_actor_id,p_grant_id,v_app.school_id,
                                              'decide_synthetic_student_aid')
           OR NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess
                WHERE id=p_grant_id AND updated_at=p_epoch)
           OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticfinalsubmission
                WHERE id=p_submission_id AND actor_user_id=p_actor_id)
           OR EXISTS (SELECT 1 FROM public.schools_householdaccess
                WHERE household_id=v_app.household_id AND user_id=p_actor_id AND is_active) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response director unavailable';
        END IF;
    END IF;
    -- Historical readback survives a superseded decision or approved correction.
    PERFORM public.jireh_amendment_scope(p_submission_id,false);
    SELECT d.amount_cents INTO v_amount FROM public.financial_aid_syntheticstudentaiddecision d
      JOIN public.financial_aid_syntheticstudentaiddecisionaudit audit ON audit.decision_id=d.id
      WHERE d.id=p_decision_id AND d.submission_id=p_submission_id AND d.amount_cents>0;
    IF NOT FOUND THEN
        RETURN pg_catalog.jsonb_build_object('receipt',NULL);
    END IF;
    SELECT * INTO v_offer FROM public.financial_aid_syntheticawardresponseoffer
      WHERE id=p_offer_id AND decision_id=p_decision_id;
    IF NOT FOUND THEN
        RETURN pg_catalog.jsonb_build_object('receipt',NULL);
    END IF;
    SELECT * INTO v_head FROM public.financial_aid_syntheticawardresponsehead WHERE offer_id=v_offer.id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response head unavailable';
    END IF;
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('revision',e.revision,
        'action_id',e.action_id,'previous_sha256',e.previous_sha256,
        'ciphertext',pg_catalog.encode(e.ciphertext,'hex'),'successor_id',e.successor_id)
        ORDER BY e.revision) INTO v_events
    FROM (SELECT * FROM public.financial_aid_syntheticawardresponseevent
          WHERE offer_id=v_offer.id ORDER BY revision LIMIT 4) e;
    RETURN pg_catalog.jsonb_build_object('receipt',pg_catalog.jsonb_build_object(
        'amount_cents',v_amount,'offer_sha256',v_offer.offer_sha256,
        'ciphertext',pg_catalog.encode(v_offer.ciphertext,'hex'),
        'count',v_head.count,'tail_sha256',v_head.tail_sha256,'authenticator',v_head.authenticator,
        'events',COALESCE(v_events,'[]'::jsonb)));
END;
""", "jsonb"))


# The application authenticates the encrypted journal and prepares one append.
# PostgreSQL independently rechecks scope, actor, current award and CAS.
# This function cannot insert an aid decision, fee, or economic successor.
OPERATIONS.append(operation("award_response_append", (
    ("p_actor_id", "integer"), ("p_submission_id", "uuid"), ("p_grant_id", "uuid"),
    ("p_epoch", T), ("p_role", "text"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_household_id", "uuid"), ("p_application_id", "uuid"),
    ("p_offer_id", "uuid"), ("p_decision_id", "uuid"), ("p_source_version", "integer"),
    ("p_action_id", "uuid"), ("p_action", "text"), ("p_revision", "integer"),
    ("p_amount_cents", "bigint"), ("p_offer_sha256", "text"), ("p_offer_ciphertext", "bytea"),
    ("p_previous_sha256", "text"), ("p_event_ciphertext", "bytea"), ("p_previous_authenticator", "text"),
    ("p_tail_sha256", "text"), ("p_authenticator", "text")), """
DECLARE v_decision public.financial_aid_syntheticstudentaiddecision;
    v_head public.financial_aid_syntheticawardresponsehead;
BEGIN
    IF NOT COALESCE((p_role='DIRECTOR' AND p_action='PUBLISH' AND p_revision=1
        AND p_offer_ciphertext IS NOT NULL AND p_previous_authenticator IS NULL
        AND pg_catalog.octet_length(p_offer_ciphertext) BETWEEN 29 AND 16412)
        OR (p_role='FAMILY' AND p_action IN ('ACCEPT','DECLINE') AND p_revision=2
        AND p_offer_ciphertext IS NULL AND p_previous_authenticator ~ '^[0-9a-f]{64}$'), false)
        OR p_action_id IS NULL OR p_action_id='00000000-0000-0000-0000-000000000000'::uuid
        OR p_offer_id IS NULL OR p_offer_id='00000000-0000-0000-0000-000000000000'::uuid
        OR NOT COALESCE(p_source_version>0 AND p_amount_cents>0
          AND p_offer_sha256 ~ '^[0-9a-f]{64}$' AND p_previous_sha256 ~ '^[0-9a-f]{64}$'
          AND p_tail_sha256 ~ '^[0-9a-f]{64}$' AND p_authenticator ~ '^[0-9a-f]{64}$'
          AND pg_catalog.octet_length(p_event_ciphertext) BETWEEN 29 AND 16412, false) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response append unavailable';
    END IF;
    PERFORM public.jireh_restricted_award_response_read_v1(p_actor_id,p_submission_id,p_grant_id,
        p_epoch,p_role,p_school_id,p_academic_year_id,p_household_id,p_application_id,p_offer_id,p_decision_id);
    IF public.jireh_amendment_scope(p_submission_id,true) IS DISTINCT FROM p_source_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response version changed';
    END IF;
    SELECT d.* INTO v_decision FROM public.financial_aid_syntheticstudentaiddecision d
      JOIN public.financial_aid_syntheticstudentaiddecisionaudit audit ON audit.decision_id=d.id
      JOIN public.financial_aid_syntheticsubmittedassessment assessment ON assessment.id=d.assessment_id
      WHERE d.id=p_decision_id AND d.submission_id=p_submission_id AND d.amount_cents=p_amount_cents
        AND assessment.submission_id=d.submission_id AND assessment.source_version=p_source_version
        AND audit.action_id=d.action_id AND audit.actor_user_id=d.actor_user_id
        AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticstudentaiddecision n WHERE n.supersedes_id=d.id)
      FOR UPDATE OF d;
    IF NOT FOUND OR (p_role='FAMILY' AND v_decision.actor_user_id=p_actor_id)
       OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticawardresponseevent WHERE action_id=p_action_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response decision or action changed';
    END IF;
    IF p_action='PUBLISH' THEN
        IF EXISTS (SELECT 1 FROM public.financial_aid_syntheticawardresponseoffer
                   WHERE id=p_offer_id OR decision_id=p_decision_id) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response publication conflict';
        END IF;
        INSERT INTO public.financial_aid_syntheticawardresponseoffer(id,decision_id,offer_sha256,ciphertext)
            VALUES(p_offer_id,p_decision_id,p_offer_sha256,p_offer_ciphertext);
    ELSE
        IF NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticawardresponseoffer
                   WHERE id=p_offer_id AND decision_id=p_decision_id AND offer_sha256=p_offer_sha256) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response offer changed';
        END IF;
        SELECT * INTO v_head FROM public.financial_aid_syntheticawardresponsehead WHERE offer_id=p_offer_id FOR UPDATE;
        IF NOT FOUND OR v_head.count<>1 OR v_head.tail_sha256 IS DISTINCT FROM p_previous_sha256
            OR v_head.authenticator IS DISTINCT FROM p_previous_authenticator THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response predecessor changed';
        END IF;
    END IF;
    INSERT INTO public.financial_aid_syntheticawardresponseevent
        (action_id,offer_id,revision,previous_sha256,ciphertext,successor_id)
        VALUES(p_action_id,p_offer_id,p_revision,p_previous_sha256,p_event_ciphertext,NULL);
    IF p_action='PUBLISH' THEN
        INSERT INTO public.financial_aid_syntheticawardresponsehead(offer_id,count,tail_sha256,authenticator)
            VALUES(p_offer_id,p_revision,p_tail_sha256,p_authenticator);
    ELSE
        UPDATE public.financial_aid_syntheticawardresponsehead
            SET count=p_revision,tail_sha256=p_tail_sha256,authenticator=p_authenticator
            WHERE offer_id=p_offer_id AND count=1 AND tail_sha256=p_previous_sha256
                AND authenticator=p_previous_authenticator;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award response head changed';
        END IF;
    END IF;
    RETURN p_action_id;
END;
"""))


# Economic history append consumes only a zero successor already written by
# the existing authorized student-decision operation in this transaction.
OPERATIONS.append(operation("award_response_economic_append", (
    ("p_actor_id", "integer"), ("p_submission_id", "uuid"), ("p_grant_id", "uuid"),
    ("p_epoch", T), ("p_role", "text"), ("p_school_id", "uuid"),
    ("p_academic_year_id", "uuid"), ("p_household_id", "uuid"), ("p_application_id", "uuid"),
    ("p_offer_id", "uuid"), ("p_decision_id", "uuid"), ("p_action_id", "uuid"),
    ("p_successor_id", "uuid"), ("p_action", "text"), ("p_revision", "integer"),
    ("p_offer_sha256", "text"), ("p_previous_sha256", "text"), ("p_event_ciphertext", "bytea"),
    ("p_previous_authenticator", "text"), ("p_tail_sha256", "text"), ("p_authenticator", "text")), """
DECLARE v_head public.financial_aid_syntheticawardresponsehead;
BEGIN
    IF NOT COALESCE(p_role='DIRECTOR' AND
          ((p_action='RELEASE' AND p_revision=3) OR (p_action='REVERSE' AND p_revision IN (2,3)))
          AND p_action_id IS NOT NULL AND p_successor_id IS NOT NULL
          AND p_offer_sha256 ~ '^[0-9a-f]{64}$' AND p_previous_sha256 ~ '^[0-9a-f]{64}$'
          AND p_previous_authenticator ~ '^[0-9a-f]{64}$'
          AND p_tail_sha256 ~ '^[0-9a-f]{64}$' AND p_authenticator ~ '^[0-9a-f]{64}$'
          AND pg_catalog.octet_length(p_event_ciphertext) BETWEEN 29 AND 16412, false) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award economic append unavailable';
    END IF;
    PERFORM public.jireh_restricted_award_response_read_v1(p_actor_id,p_submission_id,p_grant_id,
        p_epoch,p_role,p_school_id,p_academic_year_id,p_household_id,p_application_id,p_offer_id,p_decision_id);
    IF NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticawardresponseoffer
            WHERE id=p_offer_id AND decision_id=p_decision_id AND offer_sha256=p_offer_sha256) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award economic offer changed';
    END IF;
    PERFORM 1 FROM public.financial_aid_syntheticstudentaiddecision p
        JOIN public.financial_aid_syntheticstudentaiddecision z ON z.supersedes_id=p.id
        JOIN public.financial_aid_syntheticstudentaiddecisionaudit a ON a.decision_id=z.id
        WHERE p.id=p_decision_id AND p.submission_id=p_submission_id AND p.amount_cents>0
          AND z.id=p_successor_id AND z.action_id=p_action_id AND z.amount_cents=0
          AND z.actor_user_id=p_actor_id AND z.actor_grant_id=p_grant_id
          AND z.submission_id=p.submission_id AND z.assessment_id=p.assessment_id
          AND z.selection_id=p.selection_id AND z.bucket=p.bucket AND z.revision=p.revision+1
          AND a.action_id=z.action_id AND a.actor_user_id=z.actor_user_id
          AND a.metadata->'release'='true'::jsonb
          AND NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticstudentaiddecision n WHERE n.supersedes_id=z.id)
          FOR UPDATE OF p,z;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM public.financial_aid_syntheticawardresponseevent
                            WHERE action_id=p_action_id OR successor_id=p_successor_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award economic successor unavailable';
    END IF;
    SELECT * INTO v_head FROM public.financial_aid_syntheticawardresponsehead WHERE offer_id=p_offer_id FOR UPDATE;
    IF NOT FOUND OR v_head.count<>p_revision-1 OR v_head.tail_sha256 IS DISTINCT FROM p_previous_sha256
        OR v_head.authenticator IS DISTINCT FROM p_previous_authenticator THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award economic predecessor changed';
    END IF;
    INSERT INTO public.financial_aid_syntheticawardresponseevent
        (action_id,offer_id,revision,previous_sha256,ciphertext,successor_id)
        VALUES(p_action_id,p_offer_id,p_revision,p_previous_sha256,p_event_ciphertext,p_successor_id);
    UPDATE public.financial_aid_syntheticawardresponsehead
        SET count=p_revision,tail_sha256=p_tail_sha256,authenticator=p_authenticator
        WHERE offer_id=p_offer_id AND count=p_revision-1 AND tail_sha256=p_previous_sha256
          AND authenticator=p_previous_authenticator;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Award economic head changed';
    END IF;
    RETURN p_action_id;
END;
"""))


_DURABLE_APPLICATION_OPERATIONS = frozenset((
    "private_contributor_hold",
    "submit",
    "need_decide",
    "income_review",
    "contributor_decide",
    "private_contributor_review_list",
    "private_contributor_review_read",
    "private_contributor_review_append",
    "private_contributor_collect_read",
    "private_contributor_collect_append",
    "private_contributor_reconciliation_read",
    "private_contributor_reconciliation_append",
    "private_contributor_reconciliation_current",
))
_DURABLE_SUBMISSION_OPERATIONS = frozenset((
    "award_response_read",
    "award_response_append",
    "award_response_economic_append",
    "information_request_read",
    "information_request_hold",
    "information_request_recipient",
    "information_request_append",
    "information_request_append_evidence",
    "amend_collect",
    "amend_propose",
    "amend_correct",
    "amend_request_withdraw",
    "assessment_append",
    "geographic_assessment_append",
    "student_decide",
    "geographic_student_decide",
    "residence_review_append",
    "residence_review_read",
    "tax_review_read",
    "tax_review_append",
))
_DURABLE_RECEIPT_OPERATIONS = {"amend_decide": "p_request_id", "amend_revoke": "p_receipt_id"}
_DURABLE_APPLICATION_JOIN = """
        JOIN public.financial_aid_aidapplication a ON a.school_id=admission.school_id
          AND a.household_id=admission.household_id AND a.academic_year_id=admission.academic_year_id"""
_DURABLE_SUBMISSION_JOIN = _DURABLE_APPLICATION_JOIN + """
        JOIN public.financial_aid_syntheticfinalsubmission f ON f.application_id=a.id"""
_DURABLE_RECEIPT_JOIN = _DURABLE_SUBMISSION_JOIN + """
        JOIN public.financial_aid_syntheticamendmentreceipt r ON r.submission_id=f.id"""


def _durable_scope_boundary(routine):
    name = routine.name.removeprefix("jireh_restricted_").removesuffix("_v1")
    arguments = dict(routine.arguments)
    joins = ""
    if name in _DURABLE_APPLICATION_OPERATIONS:
        joins, predicate, required = _DURABLE_APPLICATION_JOIN, "a.id=p_application_id", ("p_application_id",)
    elif name in _DURABLE_SUBMISSION_OPERATIONS:
        joins, predicate, required = _DURABLE_SUBMISSION_JOIN, "f.id=p_submission_id", ("p_submission_id",)
    elif name in _DURABLE_RECEIPT_OPERATIONS:
        parameter = _DURABLE_RECEIPT_OPERATIONS[name]
        joins, predicate, required = _DURABLE_RECEIPT_JOIN, f"r.id={parameter}", (parameter,)
    elif name in ("plan_publish", "policy_publish", "question_publish", "director_session_read", "director_session_append"):
        predicate, required = ("admission.school_id=p_school_id AND admission.academic_year_id=p_academic_year_id",
                               ("p_school_id", "p_academic_year_id"))
    elif name == "redeem_household":
        predicate, required = ("admission.school_id=p_school_id AND admission.household_id=p_household_id",
                               ("p_school_id", "p_household_id"))
    elif name == "lock_authority":
        predicate, required = "admission.school_id=p_school_id", ("p_school_id",)
    else:
        raise ValueError("Unclassified durable restricted operation: " + name)
    if any(arguments.get(parameter) != "uuid" for parameter in required):
        raise ValueError("Invalid durable restricted scope arguments: " + name)

    boundary = f"""
    IF pg_catalog.left(SESSION_USER::text,{len(DURABLE_CUSTOMER_ROLE_PREFIX)})='{DURABLE_CUSTOMER_ROLE_PREFIX}'
       AND NOT EXISTS (
        SELECT 1 FROM public.schools_syntheticfinancialscopeadmission admission
        JOIN public.schools_school s ON s.id=admission.school_id AND s.is_active
        JOIN public.schools_household h ON h.id=admission.household_id
          AND h.school_id=s.id AND h.is_active
        JOIN public.schools_academicyear y ON y.id=admission.academic_year_id AND y.school_id=s.id{joins}
        WHERE admission.revoked_at IS NULL AND {predicate}
       ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Durable financial scope unavailable';
    END IF;
"""
    before, marker, after = routine.body.partition("\nBEGIN\n")
    if not marker:
        raise ValueError("Missing durable restricted operation entry: " + name)
    return replace(routine, body=before + marker + boundary + after)


OPERATIONS = tuple(_durable_scope_boundary(routine) for routine in OPERATIONS)
