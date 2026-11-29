"""Separate completion authority for setup proofs sharing the login table."""
from textwrap import dedent

from ...fixture_worker_config import role_identifier
from ..operations import Routine


SIGNATURE = "public.jireh_provisioner_challenge_guard_v1()"
TRIGGER = dict(table="schools_operatorwebauthnchallenge", name="jireh_provisioner_challenge_guard_v1",
    routine_signature=SIGNATURE, trigger_type=19, deferred=False, update_columns=[])


def routine(*, provisioner_role):
    """Bind the reviewed body to the explicit role; never discover it from DB."""
    role_identifier(provisioner_role)
    return Routine("jireh_provisioner_challenge_guard_v1", (), "trigger", dedent(f"""
BEGIN
    IF SESSION_USER::text<>'{provisioner_role}' THEN
        -- READ COMMITTED plus VOLATILE makes the binding lookup below use a
        -- fresh snapshot after UPDATE locks this challenge row. An HTTP
        -- transaction with an older REPEATABLE READ snapshot must not bypass
        -- the binding, and is denied even for an ordinary login challenge.
        IF pg_catalog.current_setting('transaction_isolation')<>'read committed'
            OR EXISTS (SELECT 1 FROM public.schools_operatorwebauthnactionintent
                WHERE challenge_id=OLD.id AND action IN ('SCHOOL_SETUP_PROPOSE','SCHOOL_SETUP_APPROVE'))
        THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Offline action challenge completion unavailable';
        END IF;
    END IF;
    RETURN NEW;
END;
"""), provenance="provisioning/challenge_guard.py")
