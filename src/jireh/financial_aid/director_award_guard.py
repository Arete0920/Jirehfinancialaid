"""Frozen SQL used by director award migrations and restricted admission."""

TABLE = "financial_aid_syntheticdirectorawardsessionevent"
GUARD = "jireh_director_session_event_guard"
SQL = """
CREATE FUNCTION public.jireh_director_session_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
DECLARE prior public.financial_aid_syntheticdirectorawardsessionevent%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session history is immutable';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session requires current transaction snapshot';
    END IF;
    PERFORM 1 FROM public.schools_school s WHERE s.id=NEW.school_id AND s.is_active FOR UPDATE OF s;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    PERFORM 1 FROM public.schools_schoolstaffaccess g
      JOIN public.auth_user u ON u.id=g.user_id
      WHERE g.id=NEW.actor_grant_id AND g.school_id=NEW.school_id AND u.id=NEW.actor_user_id
        AND g.is_active AND g.role='AID_DIRECTOR' AND u.is_active AND NOT u.is_superuser
      FOR UPDATE OF g,u;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    PERFORM 1 FROM public.schools_academicyear y
      WHERE y.id=NEW.academic_year_id AND y.school_id=NEW.school_id FOR UPDATE OF y;
    IF NOT FOUND OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.session_id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR pg_catalog.octet_length(NEW.payload_ciphertext) NOT BETWEEN 29 AND 262172 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    SELECT * INTO prior FROM public.financial_aid_syntheticdirectorawardsessionevent
      WHERE session_id=NEW.session_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.revision<>1 OR NEW.stage<>'CONFIGURED' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session initial stage invalid';
        END IF;
    ELSIF NEW.school_id<>prior.school_id OR NEW.academic_year_id<>prior.academic_year_id
       OR NEW.actor_user_id<>prior.actor_user_id OR NEW.actor_grant_id<>prior.actor_grant_id
       OR NEW.revision::bigint<>prior.revision::bigint+1
       OR NOT ((prior.stage='CONFIGURED' AND NEW.stage='BUCKETS_SAVED')
          OR (prior.stage='BUCKETS_SAVED' AND NEW.stage IN ('BUCKETS_SAVED','AWARDS_STAGED'))
          OR (prior.stage IN ('AWARDS_STAGED','PREVIEWED')
              AND NEW.stage IN ('BUCKETS_SAVED','AWARDS_STAGED','PREVIEWED'))) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session transition invalid';
    END IF;
    RETURN NEW;
END;
$body$;
"""

OLD_BRANCH = "prior.stage IN ('AWARDS_STAGED','PREVIEWED')\n              AND NEW.stage IN ('BUCKETS_SAVED','AWARDS_STAGED','PREVIEWED'))"
TERMINAL_BRANCHES = """
          OR (prior.stage='PREVIEWED' AND NEW.stage='COMMITTED')
          OR (prior.stage='COMMITTED' AND NEW.stage='VERIFIED')"""


def guard_definition(*, complete):
    sql = SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    if complete:
        if sql.count(OLD_BRANCH) != 1:
            raise RuntimeError("Unexpected director session trigger source.")
        sql = sql.replace(OLD_BRANCH, OLD_BRANCH + TERMINAL_BRANCHES)
    return sql
