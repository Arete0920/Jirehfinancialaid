"""Build SQL and expected fingerprints from this reviewed source bundle only.

No database driver is imported and no SQL is executed. Root supplies the actual
NOLOGIN function-owner identifier and executes the returned statements inside
one migration transaction, after financial_aid 0024 and schools 0028 and before
admitting either HTTP profile.
The captured source head identifies the original baseline; each routine's
source file and hash identify subsequent reviewed migration replacements.
Role creation, temporary ownership-transfer prerequisites and exact EXECUTE/
table grants belong to the root-owned installation, not this source generator.
"""
from dataclasses import asdict, replace
from hashlib import sha256
import json
from importlib import import_module
from importlib.resources import files
import re

from .operations import OPERATIONS, Routine, contributor_unresolved


CONTRACT_VERSION = "jireh-restricted-transitions-v1"
_ROLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SNAPSHOT_PATH = files(__package__).joinpath("guard_sources.json")


_V4_GUARD_CHANGES = {
    "jireh_sub_assessment_result_valid": (
        ("    IF policy->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN RETURN false; END IF;\n", ""),
        ("'synthetic-submitted-aid-policy-v2','synthetic-submitted-aid-policy-v3');",
         "'synthetic-submitted-aid-policy-v2','synthetic-submitted-aid-policy-v3','synthetic-submitted-aid-policy-v4');"),
        ("           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v3' THEN 'synthetic-submitted-assessment-v3'",
         "           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v4' THEN 'synthetic-submitted-assessment-v4'\n"
         "           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v3' THEN 'synthetic-submitted-assessment-v3'"),
    ),
    "jireh_sub_decision_guard": (
        ("    SELECT * INTO head FROM public.financial_aid_syntheticaidpolicyrevision",
         "    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' AND (\n"
         "        assessment.source_version IS NULL OR assessment.source_version<1\n"
         "        OR assessment.result_payload->>'schema' IS DISTINCT FROM 'synthetic-submitted-assessment-v4'\n"
         "        OR policy.policy_payload->'geographic'->'terms'->>'version' "
         "IS DISTINCT FROM 'fictional-geographic-reference-tax-2025-line22-v1'\n"
         "    ) THEN\n"
         "        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Restricted geographic award policy unavailable';\n"
         "    END IF;\n    SELECT * INTO head FROM public.financial_aid_syntheticaidpolicyrevision"),
        ("    IF NOT release AND (\n        assessment.source_version<>current_version",
         """    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' AND NOT release THEN
        IF NOT public.jireh_sub_aid_authority(assessment.actor_user_id,assessment.actor_grant_id,a.school_id,
                                              'assess_synthetic_submitted_aid')
           OR public.jireh_restricted_private_contributor_hold_v1(NEW.actor_user_id,a.id)
           OR EXISTS (SELECT 1 FROM public.schools_fictionalcontributorexception m WHERE m.application_id=a.id
              AND NOT EXISTS (SELECT 1 FROM public.schools_fictionalcontributordecision d WHERE d.marker_id=m.id))
           OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticresidencereview r
              WHERE r.submission_id=f.id AND r.source_version=assessment.source_version
                AND r.amendment_id IS NOT DISTINCT FROM assessment.source_decision_id
                AND r.created_at<=assessment.assessed_at
                AND r.effective_on<=(assessment.assessed_at AT TIME ZONE 'UTC')::date
                AND r.reviewer_id<>f.actor_user_id
                AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess h
                  WHERE h.household_id=a.household_id AND h.user_id=r.reviewer_id AND h.is_active)
                AND public.jireh_sub_aid_authority(r.reviewer_id,r.reviewer_grant_id,a.school_id,
                                                   'assess_synthetic_submitted_aid'))
           OR NOT EXISTS (SELECT 1 FROM public.financial_aid_synthetictaxwagereview r
              WHERE r.submission_id=f.id AND r.policy_id=policy.id AND r.source_version=assessment.source_version
                AND r.reviewer_id=assessment.actor_user_id AND r.reviewer_grant_id=assessment.actor_grant_id
                AND r.reviewed_at<=assessment.assessed_at AND r.tax_year=2025)
        THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Current restricted geographic award evidence required';
        END IF;
    END IF;
    IF NOT release AND (
        assessment.source_version<>current_version"""),
    ),
}


_CATALOG_GUARD_CHANGES = {
    "jireh_validate_final_snapshot": (
        ("    PERFORM 1 FROM public.financial_aid_aidapplication a",
         """    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question binding requires current transaction snapshot';
    END IF;
    PERFORM 1 FROM public.financial_aid_aidapplication a
    JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
    WHERE a.id=snapshot.application_id FOR UPDATE OF y;
    PERFORM 1 FROM public.financial_aid_aidapplication a"""),
        ("      AND r.questionnaire_revision=q.revision AND r.state_digest=snapshot.review_digest",
         """      AND r.questionnaire_revision=q.revision AND r.state_digest=snapshot.review_digest
      AND r.school_question_revision = (SELECT COALESCE(MAX(sq.revision),0)
          FROM public.financial_aid_syntheticschoolquestionrevision sq
          WHERE sq.school_id=a.school_id AND sq.academic_year_id=a.academic_year_id)"""),
    ),
}


def _director_session_guard():
    from ...financial_aid.director_award_guard import GUARD, guard_definition

    source = guard_definition(complete=True)
    return Routine(GUARD, (), "trigger", source.split("$body$")[1], security_definer=False,
                   provenance="src/jireh/financial_aid/director_award_guard.py")


def _information_request_guard():
    from ...financial_aid.information_request_guard import DELIVERY_SQL, GUARD

    return Routine(GUARD, (), "trigger", DELIVERY_SQL.split("$body$")[1], security_definer=False,
                   provenance="src/jireh/financial_aid/information_request_guard.py")


def _award_response_guards():
    from ...financial_aid import award_response_db_guard as storage

    interlock = import_module("jireh.financial_aid.migrations.0047_award_response_interlock")
    groups = (
        ((storage.IMMUTABLE, storage.EVENT, storage.HEAD, storage.COMPLETE), storage.SQL,
         "src/jireh/financial_aid/award_response_db_guard.py"),
        ((interlock.OFFER_GUARD, interlock.EVENT_GUARD, interlock.DECISION_GUARD), interlock.SQL,
         "src/jireh/financial_aid/migrations/0047_award_response_interlock.py"),
    )
    # Deferred constraint triggers can run after the transition function has
    # returned to the HTTP login. They need the reviewed NOLOGIN owner's
    # read/lock context, never direct private-table privileges for that login.
    deferred = {storage.COMPLETE, interlock.DECISION_GUARD}
    result = []
    for names, statements, provenance in groups:
        for name, statement in zip(names, statements, strict=True):
            if (not statement.startswith(f"CREATE FUNCTION public.{name}() RETURNS trigger")
                    or statement.count("$body$") != 2):
                raise ValueError("Reviewed award response guard source unavailable")
            result.append(Routine(name, (), "trigger", statement.split("$body$")[1],
                security_definer=name in deferred, provenance=provenance))
    return tuple(result)


def routines():
    captured = json.loads(_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    guards = []
    for value in captured["guards"]:
        data = {key: value[key] for key in Routine.__dataclass_fields__}
        data["arguments"] = tuple(tuple(argument) for argument in data["arguments"])
        routine = Routine(**data)
        body = routine.body
        for previous, updated in _V4_GUARD_CHANGES.get(routine.name, ()):
            if body.count(previous) != 1:
                raise ValueError("Reviewed geographic assessment guard anchor unavailable")
            body = body.replace(previous, updated)
        for previous, updated in _CATALOG_GUARD_CHANGES.get(routine.name, ()):
            if body.count(previous) != 1:
                raise ValueError("Reviewed school question binding guard anchor unavailable")
            body = body.replace(previous, updated)
        if routine.name == "jireh_sub_decision_guard":
            body = body.replace("public.jireh_restricted_private_contributor_hold_v1(NEW.actor_user_id,a.id)",
                                contributor_unresolved("NEW.actor_user_id", "a.id"))
        guards.append(replace(routine, body=body))
    result = (*guards, _director_session_guard(), _information_request_guard(),
              *_award_response_guards(), *OPERATIONS)
    if len({routine.signature for routine in result}) != len(result):
        raise ValueError("Duplicate reviewed routine signature")
    return result


def definition(routine):
    arguments = ", ".join(name + " " + kind for name, kind in routine.arguments)
    result = ("SETOF " if routine.set_returning else "") + routine.result_type
    if "$jireh_body$" in routine.body:
        raise ValueError("Source body conflicts with its SQL delimiter")
    return (f"CREATE OR REPLACE FUNCTION public.{routine.name}({arguments})\n"
        f"RETURNS {result} AS $jireh_body${routine.body}$jireh_body$\n"
        f"LANGUAGE {routine.language} " + {"v": "VOLATILE", "s": "STABLE", "i": "IMMUTABLE"}[routine.volatility]
        + " CALLED ON NULL INPUT PARALLEL UNSAFE\nSECURITY "
        + ("DEFINER" if routine.security_definer else "INVOKER")
        + "\nSET search_path = pg_catalog, public, pg_temp;")


def installation_statements(*, journal_role):
    """Return complete owner-bound DDL. Never supply invented/default role names."""
    if type(journal_role) is not str or _ROLE.fullmatch(journal_role) is None:
        raise ValueError("An explicit validated function-owner role is required")
    statements = []
    for routine in routines():
        statements.extend((definition(routine),
            f"REVOKE ALL ON FUNCTION {routine.signature} FROM PUBLIC;",
            f'ALTER FUNCTION {routine.signature} OWNER TO "{journal_role}";'))
    return tuple(statements)


def manifest():
    """Expected hashes derive from installer source, never pg_proc or a live DB."""
    from ..restricted_transition_contract import (AWARD_RESPONSE_TRIGGERS, BASELINE_TRIGGER_SOURCES,
        DIRECTOR_SESSION_TRIGGER, INFORMATION_REQUEST_TRIGGER)

    captured = json.loads(_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    result = {}
    for routine in routines():
        result[routine.signature] = dict(source_sha256=sha256(routine.body.encode("utf-8")).hexdigest(),
            security_definer=routine.security_definer, language=routine.language,
            argument_names=[name for name, _ in routine.arguments],
            argument_types=[kind for _, kind in routine.arguments], result_type=routine.result_type,
            volatility=routine.volatility, set_returning=routine.set_returning,
            search_path=["pg_catalog", "public", "pg_temp"], strict=False, input_only=True,
            variadic=False, argument_defaults=0, parallel="u", leakproof=False, planner_support=False,
            provenance=routine.provenance)
    return dict(contract_version=CONTRACT_VERSION, source_head=captured["source_head"],
        source_files=captured["source_files"], routines=result,
        triggers=[*captured["triggers"], *(asdict(trigger) | {"update_columns": []}
                  for trigger in (DIRECTOR_SESSION_TRIGGER, INFORMATION_REQUEST_TRIGGER, *AWARD_RESPONSE_TRIGGERS))],
        baseline_trigger_bindings=[dict(asdict(trigger), update_columns=list(trigger.update_columns),
            source_file=path, source_file_sha256=sha256(files("jireh").joinpath(
                *path.removeprefix("src/jireh/").split("/")).read_bytes()).hexdigest())
            for trigger, path in BASELINE_TRIGGER_SOURCES],
        guard_source_provenance={"public." + value["name"] + "(" +
            ",".join(kind for _, kind in value["arguments"]) + ")": dict(
                source_file=value["provenance"], original_source_sha256=value["original_source_sha256"],
                transformations=[*value.get("transformations", []), *(
                    ["Apply the reviewed V4 result shape and restricted version-specific reference-tax award guard."]
                    if value["name"] in _V4_GUARD_CHANGES else []), *(
                    ["Bind new submission and deferred commit to the current immutable school-year question revision under the publication lock."]
                    if value["name"] in _CATALOG_GUARD_CHANGES else [])]) for value in captured["guards"]},
        operation_signatures=[routine.signature for routine in OPERATIONS],
        prepared_only=True, database_executed=False)



def routine_pins():
    """Pins for the candidate auditor, generated only from this reviewed source."""
    from ..restricted_transition_contract import RoutinePin

    return {signature: RoutinePin(value["source_sha256"], value["security_definer"], value["language"],
        tuple(value["argument_names"]), value["volatility"], value["set_returning"], value["result_type"])
        for signature, value in manifest()["routines"].items()}


def expected_operations():
    from ..restricted_transition_contract import SUBMITTED_AID_OPERATIONS

    return SUBMITTED_AID_OPERATIONS


def expected_guards():
    from ..restricted_transition_contract import GUARD_ROUTINES, GuardRoutine

    core = {routine.signature for routine in GUARD_ROUTINES}
    operations = {routine.signature for routine in OPERATIONS}
    return tuple(GuardRoutine(routine.name, tuple(kind for _, kind in routine.arguments),
        routine.result_type, routine.language) for routine in routines()
        if routine.signature not in core and routine.signature not in operations)


def expected_triggers():
    from ..restricted_transition_contract import CORE_TRIGGERS, Trigger

    core = {(trigger.table, trigger.name) for trigger in CORE_TRIGGERS}
    return tuple(Trigger(**(trigger | {"update_columns": tuple(trigger.get("update_columns", ())) }))
        for trigger in manifest()["triggers"] if (trigger["table"], trigger["name"]) not in core)
