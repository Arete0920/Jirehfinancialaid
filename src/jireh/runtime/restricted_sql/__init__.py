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
from importlib.resources import files
import re

from .operations import OPERATIONS, Routine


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
         "    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN\n"
         "        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic award integration remains held';\n"
         "    END IF;\n    SELECT * INTO head FROM public.financial_aid_syntheticaidpolicyrevision"),
    ),
}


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
        guards.append(replace(routine, body=body))
    result = (*guards, *OPERATIONS)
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
    from ..restricted_transition_contract import BASELINE_TRIGGER_SOURCES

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
        source_files=captured["source_files"], routines=result, triggers=captured["triggers"],
        baseline_trigger_bindings=[dict(asdict(trigger), update_columns=list(trigger.update_columns),
            source_file=path, source_file_sha256=sha256(files("jireh").joinpath(
                *path.removeprefix("src/jireh/").split("/")).read_bytes()).hexdigest())
            for trigger, path in BASELINE_TRIGGER_SOURCES],
        guard_source_provenance={"public." + value["name"] + "(" +
            ",".join(kind for _, kind in value["arguments"]) + ")": dict(
                source_file=value["provenance"], original_source_sha256=value["original_source_sha256"],
                transformations=[*value.get("transformations", []), *(
                    ["Apply the reviewed V4 result-shape or award guard from migration 0031."]
                    if value["name"] in _V4_GUARD_CHANGES else [])]) for value in captured["guards"]},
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
