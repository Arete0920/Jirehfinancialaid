"""Two fixed offline operations; Python remains the WebAuthn verifier.

The database verifies persisted proof bindings and state, not the authenticator
signature itself. Neither function accepts an arbitrary row or active-school
flag. All identities and times written below derive from locked evidence.
"""
from ..operations import operation


ZERO = "00000000-0000-0000-0000-000000000000"
DENY = "RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Offline provisioning unavailable';"


def proof_digest(action):
    # The existing Python setup digest uses ensure_ascii=True and compact JSON.
    # Every item in this domain is ASCII: action, UUIDs, positive integer ID,
    # hexadecimal digest, and the validated fictional reference.
    fields = (action, "v_setup.id::text", "v_setup.idempotency_key::text",
              "'int:'||v_setup.proposed_by_id::text", "v_setup.candidate_digest", "p_authorization_reference")
    payload = "'['||" + "||','||".join("pg_catalog.to_json(" + value + ")::text" for value in fields) + "||']'"
    return ("pg_catalog.encode(pg_catalog.sha256("
        "pg_catalog.convert_to('jireh-privileged-school-setup-action-v1','UTF8')||pg_catalog.decode('00','hex')||"
        "pg_catalog.convert_to(" + payload + ",'UTF8')),'hex')")


DECLARATIONS = """
    v_setup public.schools_schoolsetupintent;
    v_event public.schools_schoolpreparationevent;
    v_last public.schools_schoolpreparationevent;
    v_sequence integer := 0;
    v_seen uuid[] := ARRAY[]::uuid[];
    v_now timestamptz;
"""

PREPARED = f"""
    SELECT * INTO v_setup FROM public.schools_schoolsetupintent WHERE id=p_setup_id FOR UPDATE;
    IF NOT FOUND THEN {DENY} END IF;
    FOR v_event IN SELECT * FROM public.schools_schoolpreparationevent
        WHERE intent_id=v_setup.id ORDER BY sequence LOOP
        v_sequence := v_sequence+1;
        IF v_event.sequence<>v_sequence OR v_sequence>9 OR v_event.actor_id<>v_setup.proposed_by_id
            OR v_event.request_key='{ZERO}'::uuid OR v_event.attempt NOT BETWEEN 1 AND 3
            OR v_event.action NOT IN ('QUEUED','STARTED','PREPARED','FAILED','REQUEUED')
            OR v_event.reason IS DISTINCT FROM (CASE v_event.action
                WHEN 'FAILED' THEN 'SCHOOL_CODE_CONFLICT' WHEN 'REQUEUED' THEN 'CODE_CONFLICT_RECHECK' ELSE '' END)
        THEN {DENY} END IF;
        IF v_sequence=1 THEN
            IF v_event.action<>'QUEUED' OR v_event.attempt<>1 THEN {DENY} END IF;
        ELSIF v_last.action IN ('QUEUED','REQUEUED') THEN
            IF v_event.action<>'STARTED' OR v_event.attempt<>v_last.attempt
                OR v_event.request_key=ANY(v_seen) THEN {DENY} END IF;
        ELSIF v_last.action='STARTED' THEN
            IF v_event.action NOT IN ('PREPARED','FAILED') OR v_event.attempt<>v_last.attempt
                OR v_event.request_key<>v_last.request_key THEN {DENY} END IF;
        ELSIF v_last.action='FAILED' THEN
            IF v_event.action<>'REQUEUED' OR v_event.attempt<>v_last.attempt+1
                OR v_event.request_key=ANY(v_seen) THEN {DENY} END IF;
        ELSE {DENY}
        END IF;
        v_seen := pg_catalog.array_append(v_seen,v_event.request_key);
        v_last := v_event;
    END LOOP;
    IF v_sequence=0 OR v_last.action<>'PREPARED' OR v_last.id<>p_preparation_id THEN {DENY} END IF;
"""

REFERENCE = f"""
    IF p_setup_id IS NULL OR p_setup_id='{ZERO}'::uuid OR p_preparation_id IS NULL
        OR p_preparation_id='{ZERO}'::uuid OR p_authorization_reference IS NULL
        OR p_authorization_reference !~ '^[A-Z0-9][A-Z0-9-]{{7,119}}$'
        OR pg_catalog.left(p_authorization_reference,10)<>'SYNTHETIC-'
        OR p_rp_id IS NULL OR p_rp_id='' OR p_origin IS DISTINCT FROM 'https://'||p_rp_id
    THEN {DENY} END IF;
"""

PROOF_APPEND = operation("provision_proof_append", (
    ("p_intent_id", "uuid"), ("p_actor_id", "integer"), ("p_challenge_id", "uuid"),
    ("p_setup_id", "uuid"), ("p_preparation_id", "uuid"), ("p_action", "text"),
    ("p_authorization_reference", "text"), ("p_credential_digest", "text"),
    ("p_rp_id", "text"), ("p_origin", "text"),
), f"""
DECLARE
{DECLARATIONS}
    v_challenge public.schools_operatorwebauthnchallenge;
    v_credential public.schools_operatorwebauthncredential;
    v_prior public.schools_operatorwebauthnactionintent;
    v_digest text;
BEGIN
{REFERENCE}
    IF p_intent_id IS NULL OR p_intent_id='{ZERO}'::uuid OR p_challenge_id IS NULL
        OR p_challenge_id='{ZERO}'::uuid OR p_actor_id IS NULL OR p_actor_id<=0
        OR p_action IS NULL OR p_action NOT IN ('SCHOOL_SETUP_PROPOSE','SCHOOL_SETUP_APPROVE')
        OR p_credential_digest IS NULL OR p_credential_digest !~ '^[0-9a-f]{{64}}$'
    THEN {DENY} END IF;
    PERFORM 1 FROM public.auth_user WHERE id=p_actor_id AND is_active AND is_staff AND is_superuser FOR UPDATE;
    IF NOT FOUND THEN {DENY} END IF;
{PREPARED}
    IF (v_setup.proposed_by_id=p_actor_id) IS DISTINCT FROM (p_action='SCHOOL_SETUP_PROPOSE')
    THEN {DENY} END IF;
    SELECT * INTO v_challenge FROM public.schools_operatorwebauthnchallenge WHERE id=p_challenge_id FOR UPDATE;
    IF NOT FOUND OR v_challenge.operator_id<>p_actor_id
        OR v_challenge.rp_id<>p_rp_id OR v_challenge.origin<>p_origin
        OR v_challenge.credential_id_digest<>p_credential_digest
        OR v_challenge.closed_at IS NOT NULL OR v_challenge.verified_at IS NOT NULL
    THEN {DENY} END IF;
    SELECT * INTO v_credential FROM public.schools_operatorwebauthncredential
        WHERE operator_id=p_actor_id AND credential_id_digest=p_credential_digest FOR UPDATE;
    IF NOT FOUND OR v_credential.enrollment_verified_at IS NULL OR v_credential.revoked_at IS NOT NULL
        OR v_credential.rp_id<>p_rp_id OR v_credential.origin<>p_origin
    THEN {DENY} END IF;
    v_now := pg_catalog.clock_timestamp();
    IF v_challenge.expires_at<=v_now THEN {DENY} END IF;
    v_digest := {proof_digest('p_action')};
    SELECT * INTO v_prior FROM public.schools_operatorwebauthnactionintent WHERE id=p_intent_id;
    IF FOUND THEN
        IF ROW(v_prior.operator_id,v_prior.challenge_id,v_prior.action,v_prior.payload_digest,v_prior.expires_at)
            IS DISTINCT FROM ROW(p_actor_id,p_challenge_id,p_action,v_digest,v_challenge.expires_at)
            OR v_prior.consumed_at IS NOT NULL THEN {DENY} END IF;
        RETURN v_prior.id;
    END IF;
    INSERT INTO public.schools_operatorwebauthnactionintent
        (id,created_at,updated_at,operator_id,challenge_id,action,payload_digest,expires_at,consumed_at)
    VALUES (p_intent_id,v_now,v_now,p_actor_id,p_challenge_id,p_action,v_digest,v_challenge.expires_at,NULL);
    RETURN p_intent_id;
END;
""")

PROVISION = operation("provision_inactive", (
    ("p_setup_id", "uuid"), ("p_preparation_id", "uuid"), ("p_proposer_id", "integer"),
    ("p_approver_id", "integer"), ("p_proposal_proof_id", "uuid"), ("p_approval_proof_id", "uuid"),
    ("p_candidate_json", "text"), ("p_authorization_reference", "text"),
    ("p_rp_id", "text"), ("p_origin", "text"),
    ("p_proposer_credential_digest", "text"), ("p_approver_credential_digest", "text"),
), f"""
DECLARE
{DECLARATIONS}
    v_actor integer; v_actor_count integer := 0;
    v_candidate jsonb; v_code text; v_name text; v_timezone text;
    v_proposal public.schools_operatorwebauthnactionintent;
    v_approval public.schools_operatorwebauthnactionintent;
    v_proof public.schools_operatorwebauthnactionintent;
    v_challenge public.schools_operatorwebauthnchallenge;
    v_credential public.schools_operatorwebauthncredential;
    v_prior public.schools_syntheticschoolprovisioningreceipt;
    v_school public.schools_school;
    v_reference_digest text; v_expected_credential text;
    v_school_id uuid; v_receipt_id uuid; v_changed integer;
BEGIN
{REFERENCE}
    IF p_proposer_id IS NULL OR p_approver_id IS NULL OR p_proposer_id<=0 OR p_approver_id<=0
        OR p_proposer_id=p_approver_id OR p_proposal_proof_id IS NULL OR p_approval_proof_id IS NULL
        OR p_proposal_proof_id='{ZERO}'::uuid OR p_approval_proof_id='{ZERO}'::uuid
        OR p_proposal_proof_id=p_approval_proof_id OR p_candidate_json IS NULL
        OR pg_catalog.octet_length(p_candidate_json) NOT BETWEEN 1 AND 4096
        OR p_proposer_credential_digest IS NULL OR p_approver_credential_digest IS NULL
        OR p_proposer_credential_digest !~ '^[0-9a-f]{{64}}$' OR p_approver_credential_digest !~ '^[0-9a-f]{{64}}$'
        OR p_proposer_credential_digest=p_approver_credential_digest
    THEN {DENY} END IF;
    FOR v_actor IN SELECT id FROM public.auth_user WHERE id IN (p_proposer_id,p_approver_id)
        AND is_active AND is_staff AND is_superuser ORDER BY id FOR UPDATE LOOP
        v_actor_count := v_actor_count+1;
    END LOOP;
    IF v_actor_count<>2 THEN {DENY} END IF;
{PREPARED}
    IF v_setup.proposed_by_id<>p_proposer_id THEN {DENY} END IF;
    v_candidate := p_candidate_json::jsonb;
    IF pg_catalog.jsonb_typeof(v_candidate)<>'array' OR pg_catalog.jsonb_array_length(v_candidate)<>5
        OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(v_candidate) item
                   WHERE pg_catalog.jsonb_typeof(item)<>'string')
        OR v_candidate->>0<>'jireh.school-setup-intent.v1'
        OR v_candidate->>4<>v_setup.idempotency_key::text
        OR pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_candidate_json,'UTF8')),'hex')<>v_setup.candidate_digest
    THEN {DENY} END IF;
    v_code := v_candidate->>1; v_name := v_candidate->>2; v_timezone := v_candidate->>3;
    IF v_code !~ '^synthetic-[a-z0-9]+(-[a-z0-9]+)*$' OR pg_catalog.length(v_code)>64
        OR pg_catalog.length(v_name) NOT BETWEEN 1 AND 255 OR v_name<>pg_catalog.btrim(v_name)
        OR pg_catalog.length(v_timezone) NOT BETWEEN 1 AND 64
        OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_timezone_names WHERE name=v_timezone)
    THEN {DENY} END IF;
    SELECT * INTO v_proposal FROM public.schools_operatorwebauthnactionintent WHERE id=p_proposal_proof_id FOR UPDATE;
    IF NOT FOUND THEN {DENY} END IF;
    SELECT * INTO v_approval FROM public.schools_operatorwebauthnactionintent WHERE id=p_approval_proof_id FOR UPDATE;
    IF NOT FOUND THEN {DENY} END IF;
    IF ROW(v_proposal.operator_id,v_proposal.action,v_proposal.payload_digest)
        IS DISTINCT FROM ROW(p_proposer_id,'SCHOOL_SETUP_PROPOSE'::text,{proof_digest("'SCHOOL_SETUP_PROPOSE'::text")})
        OR ROW(v_approval.operator_id,v_approval.action,v_approval.payload_digest)
        IS DISTINCT FROM ROW(p_approver_id,'SCHOOL_SETUP_APPROVE'::text,{proof_digest("'SCHOOL_SETUP_APPROVE'::text")})
        OR v_proposal.challenge_id=v_approval.challenge_id
    THEN {DENY} END IF;
    v_reference_digest := pg_catalog.encode(pg_catalog.sha256(
        pg_catalog.convert_to('jireh-synthetic-provisioning-reference-v1','UTF8')||pg_catalog.decode('00','hex')
        ||pg_catalog.convert_to(p_authorization_reference,'UTF8')),'hex');
    SELECT * INTO v_prior FROM public.schools_syntheticschoolprovisioningreceipt WHERE setup_id=v_setup.id;
    IF FOUND THEN
        SELECT * INTO v_school FROM public.schools_school WHERE id=v_prior.school_id FOR UPDATE;
        IF NOT FOUND OR v_school.is_active
            OR ROW(v_school.code,v_school.name,v_school.timezone) IS DISTINCT FROM ROW(v_code,v_name,v_timezone)
            OR ROW(v_prior.preparation_id,v_prior.proposal_proof_id,v_prior.approval_proof_id,v_prior.reference_digest)
               IS DISTINCT FROM ROW(p_preparation_id,p_proposal_proof_id,p_approval_proof_id,v_reference_digest)
            OR v_proposal.consumed_at IS NULL OR v_approval.consumed_at IS NULL
        THEN {DENY} END IF;
        RETURN v_prior.id;
    END IF;
    IF v_proposal.consumed_at IS NOT NULL OR v_approval.consumed_at IS NOT NULL
        OR EXISTS (SELECT 1 FROM public.schools_school WHERE code=v_code) THEN {DENY} END IF;
    FOR v_proof IN SELECT * FROM public.schools_operatorwebauthnactionintent
        WHERE id IN (p_proposal_proof_id,p_approval_proof_id) ORDER BY operator_id LOOP
        v_expected_credential := CASE WHEN v_proof.operator_id=p_proposer_id
            THEN p_proposer_credential_digest ELSE p_approver_credential_digest END;
        SELECT * INTO v_challenge FROM public.schools_operatorwebauthnchallenge WHERE id=v_proof.challenge_id FOR UPDATE;
        IF NOT FOUND OR v_challenge.operator_id<>v_proof.operator_id
            OR v_challenge.expires_at<>v_proof.expires_at OR v_challenge.rp_id<>p_rp_id OR v_challenge.origin<>p_origin
            OR v_challenge.credential_id_digest<>v_expected_credential
            OR v_challenge.closed_at IS NULL OR v_challenge.verified_at IS NULL
        THEN {DENY} END IF;
        SELECT * INTO v_credential FROM public.schools_operatorwebauthncredential
            WHERE operator_id=v_proof.operator_id AND credential_id_digest=v_expected_credential FOR UPDATE;
        IF NOT FOUND OR v_credential.enrollment_verified_at IS NULL OR v_credential.revoked_at IS NOT NULL
            OR v_credential.rp_id<>p_rp_id OR v_credential.origin<>p_origin THEN {DENY} END IF;
        v_now := pg_catalog.clock_timestamp();
        IF v_challenge.verified_at>v_now OR v_challenge.verified_at>v_proof.expires_at
            OR v_proof.expires_at<=v_now THEN {DENY} END IF;
    END LOOP;
    v_now := pg_catalog.clock_timestamp();
    IF v_proposal.expires_at<=v_now OR v_approval.expires_at<=v_now THEN {DENY} END IF;
    UPDATE public.schools_operatorwebauthnactionintent SET consumed_at=v_now,updated_at=v_now
        WHERE id IN (p_proposal_proof_id,p_approval_proof_id) AND consumed_at IS NULL;
    GET DIAGNOSTICS v_changed=ROW_COUNT;
    IF v_changed<>2 THEN {DENY} END IF;
    v_school_id := pg_catalog.gen_random_uuid(); v_receipt_id := pg_catalog.gen_random_uuid();
    INSERT INTO public.schools_school(id,created_at,updated_at,code,name,timezone,is_active)
        VALUES (v_school_id,v_now,v_now,v_code,v_name,v_timezone,false);
    INSERT INTO public.schools_syntheticschoolprovisioningreceipt
        (id,created_at,updated_at,setup_id,preparation_id,school_id,proposal_proof_id,approval_proof_id,reference_digest)
        VALUES (v_receipt_id,v_now,v_now,p_setup_id,p_preparation_id,v_school_id,
                p_proposal_proof_id,p_approval_proof_id,v_reference_digest);
    RETURN v_receipt_id;
END;
""")

OPERATIONS = (PROOF_APPEND, PROVISION)
