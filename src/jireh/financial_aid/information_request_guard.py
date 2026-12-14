"""Frozen E07 information request trigger definition."""

TABLE = "financial_aid_syntheticinformationrequestevent"
GUARD = "jireh_information_request_event_guard"
SQL = """
CREATE FUNCTION public.jireh_information_request_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
DECLARE prior public.financial_aid_syntheticinformationrequestevent%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request history is immutable';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed'
       OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.request_id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR pg_catalog.octet_length(NEW.payload_ciphertext) NOT BETWEEN 29 AND 65564 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request event invalid';
    END IF;
    IF public.jireh_amendment_scope(NEW.submission_id, true) IS DISTINCT FROM NEW.source_version THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request source changed';
    END IF;
    IF NEW.stage='RESPOND' THEN
        PERFORM 1 FROM public.schools_householdaccess g JOIN public.auth_user u ON u.id=g.user_id
        WHERE g.id=NEW.household_grant_id AND u.id=NEW.actor_user_id
          AND g.updated_at=NEW.grant_epoch FOR UPDATE OF g,u;
        IF NOT FOUND OR NOT public.jireh_amendment_family(NEW.submission_id, NEW.household_grant_id,
            NEW.actor_user_id, NEW.grant_epoch, pg_catalog.clock_timestamp()) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request authority changed';
        END IF;
    ELSE
        PERFORM 1 FROM public.schools_schoolstaffaccess g JOIN public.auth_user u ON u.id=g.user_id
        WHERE g.id=NEW.director_grant_id AND u.id=NEW.actor_user_id
          AND g.updated_at=NEW.grant_epoch FOR UPDATE OF g,u;
        IF NOT FOUND OR NOT public.jireh_amendment_reviewer(NEW.submission_id, NEW.director_grant_id, NEW.actor_user_id) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request authority changed';
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM public.financial_aid_syntheticinformationrequestevent e
        WHERE e.request_id=NEW.request_id AND e.actor_user_id=NEW.actor_user_id
          AND (e.stage='RESPOND') <> (NEW.stage='RESPOND')) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request role conflict';
    END IF;
    SELECT * INTO prior FROM public.financial_aid_syntheticinformationrequestevent
        WHERE request_id=NEW.request_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.revision<>1 OR NEW.stage<>'DRAFT' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request initial stage invalid';
        END IF;
    ELSIF NEW.submission_id<>prior.submission_id OR NEW.source_version<>prior.source_version
        OR NEW.source_digest<>prior.source_digest OR NEW.revision::bigint<>prior.revision::bigint+1
        OR NOT ((prior.stage='DRAFT' AND NEW.stage='PUBLISH')
          OR (prior.stage='PUBLISH' AND NEW.stage='RESPOND')
          OR (prior.stage='RESPOND' AND NEW.stage='RESUME')) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Information request transition invalid';
    END IF;
    RETURN NEW;
END;
$body$;
"""
