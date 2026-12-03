"""Persist distinct geographic results only in the direct fictional acceptance path.

The existing restricted installer retains its reviewed non-geographic manifest.
The database checks normalized result shape, source scope, receipt existence and
time bounds; encrypted evidence and its authenticated replay remain application
responsibilities. Geographic decisions remain prohibited independently of Python.
"""
from importlib import import_module
import re

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


SCHEMA = "synthetic-submitted-assessment-v4"
POLICY = "synthetic-submitted-aid-policy-v4"
ASSESSMENT_EXTENSION = """
    IF p.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN
        IF current_user <> session_user
           OR (NEW.assessed_at AT TIME ZONE 'UTC')::date < (p.policy_payload->'geographic'->'terms'->>'effective_from')::date
           OR NEW.valid_until > ((p.policy_payload->'geographic'->'terms'->>'effective_until')::date::timestamp
                                AT TIME ZONE 'UTC')
           OR NOT EXISTS (
               SELECT 1 FROM financial_aid_syntheticresidencereview r
               WHERE r.submission_id = f.id AND r.source_version = NEW.source_version
                 AND r.amendment_id IS NOT DISTINCT FROM NEW.source_decision_id
                 AND r.created_at <= NEW.assessed_at AND r.effective_on <= (NEW.assessed_at AT TIME ZONE 'UTC')::date
           )
           OR EXISTS (
               SELECT 1 FROM schools_fictionalcontributorexception m
               WHERE m.application_id = a.id AND NOT EXISTS (
                   SELECT 1 FROM schools_fictionalcontributordecision d WHERE d.marker_id = m.id)
           )
           OR EXISTS (
               SELECT 1 FROM financial_aid_syntheticcontributorevidence c WHERE c.application_id = a.id
           ) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic assessment receipt, scope or period invalid';
        END IF;
    END IF;
"""
DECISION_EXTENSION = """
    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic award integration remains held';
    END IF;
"""


def _sources():
    original = import_module("jireh.financial_aid.migrations.0023_synthetic_submitted_aid").GUARD
    geographic = import_module("jireh.financial_aid.migrations.0030_geographic_policy_admission")
    result = geographic.previous_guards()[2]
    statements = []
    for name in ("jireh_sub_assessment_guard", "jireh_sub_decision_guard"):
        matches = re.findall(r"CREATE FUNCTION " + name + r"\(\) RETURNS trigger AS \$body\$.*?\$body\$ LANGUAGE plpgsql;",
                             original, re.S)
        if len(matches) != 1:
            raise RuntimeError("Previous submitted assessment guard unavailable.")
        statements.append(matches[0].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    return geographic, result, *statements


def install_guards(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    geographic, result, assessment, decision = _sources()
    result = geographic.extend(result,
        "explicit_costs := policy->>'schema' IN ('synthetic-submitted-aid-policy-v2','synthetic-submitted-aid-policy-v3');",
        "explicit_costs := policy->>'schema' IN ('synthetic-submitted-aid-policy-v2','synthetic-submitted-aid-policy-v3',"
        "'synthetic-submitted-aid-policy-v4');")
    anchor = "           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v3' THEN 'synthetic-submitted-assessment-v3'"
    result = geographic.extend(result, anchor,
        "           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v4' THEN 'synthetic-submitted-assessment-v4'\n" + anchor)
    assessment_anchor = "    IF EXISTS (SELECT 1 FROM financial_aid_syntheticsubmittedassessment prior"
    assessment = geographic.extend(assessment, assessment_anchor, ASSESSMENT_EXTENSION + assessment_anchor)
    decision_anchor = "    SELECT * INTO head FROM financial_aid_syntheticaidpolicyrevision"
    decision = geographic.extend(decision, decision_anchor, DECISION_EXTENSION + decision_anchor)
    for statement in (result, assessment, decision):
        schema_editor.execute(statement)


def restore_guards(apps, schema_editor):
    postgres = schema_editor.connection.vendor == "postgresql"
    if postgres:
        schema_editor.execute("LOCK TABLE financial_aid_syntheticsubmittedassessment IN SHARE ROW EXCLUSIVE MODE")
    rows = apps.get_model("financial_aid", "SyntheticSubmittedAssessment").objects.using(schema_editor.connection.alias)
    if rows.filter(result_payload__schema=SCHEMA).exists():
        raise IrreversibleError("Retain geographic assessment history before rolling back the application.")
    if postgres:
        geographic, result, assessment, decision = _sources()
        start = "    IF NOT jireh_sub_aid_policy_valid(policy)"
        result = geographic.extend(result, start,
            "    IF policy->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN RETURN false; END IF;\n" + start)
        for statement in (result, assessment, decision):
            schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0030_geographic_policy_admission")]
    operations = [migrations.RunPython(install_guards, restore_guards)]
