"""Admit scoped V4 policy revisions while the monetary assessment is held."""

from importlib import import_module
import re

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


SCHEMA = "synthetic-submitted-aid-policy-v4"
POLICY_EXTENSION = """
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN
        geographic := p->'geographic';
        terms := geographic->'terms';
        regional := terms->'regional';
        IF p->>'calculation_version' IS DISTINCT FROM 'fictional-geographic-need-v1'
           OR NOT jireh_sub_aid_keys(geographic, ARRAY['terms','terms_sha256','housing','aggregate_rows','components'])
           OR NOT jireh_sub_aid_keys(terms, ARRAY['schema','school_id','academic_year_id','version','effective_from',
               'effective_until','asset_protection_cents','allowance_breakdown_sha256','tax_categories',
               'additional_categories','regional'])
           OR terms->>'schema' IS DISTINCT FROM 'fictional-geographic-policy-v1'
           OR terms->>'school_id' IS DISTINCT FROM p->'detailed_treatment'->>'school_id'
           OR terms->>'academic_year_id' IS DISTINCT FROM p->'detailed_treatment'->>'academic_year_id'
           OR jsonb_typeof(geographic->'terms_sha256') IS DISTINCT FROM 'string'
           OR geographic->>'terms_sha256' IS DISTINCT FROM
               encode(sha256(convert_to(jireh_sub_aid_canonical(terms),'UTF8')),'hex')
           OR NOT jireh_sub_aid_keys(geographic->'housing',
               ARRAY['bedrooms','dataset_version','dataset_schema','workbook_sha256','extract_sha256'])
           OR jireh_sub_aid_cents(geographic->'housing'->'bedrooms') NOT BETWEEN 0 AND 4
           OR jsonb_typeof(geographic->'aggregate_rows') IS DISTINCT FROM 'array'
           OR jsonb_typeof(geographic->'components') IS DISTINCT FROM 'array'
           OR jsonb_array_length(geographic->'aggregate_rows') < 1
           OR jsonb_array_length(geographic->'aggregate_rows') <> jsonb_array_length(geographic->'components') THEN
            RETURN false;
        END IF;
        IF (geographic->'housing') - 'bedrooms' IS DISTINCT FROM '{
            "dataset_version":"hud-fy2027-safmr","dataset_schema":"hud-fy2027-safmr-zip-area-cents-v1",
            "workbook_sha256":"532d862a0a95ebb6ef7ff35a9a12924d2451a5fc985ca57a83fc334f229f0a8a",
            "extract_sha256":"15b242a812ae8d289bae2b93a83bfba66c8ad3911caaa838c26cdbf121e768f1"}'::jsonb
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(geographic->'aggregate_rows') row
              WHERE jsonb_typeof(row) <> 'array' OR jsonb_array_length(row) <> 4
                OR row->>0 IS DISTINCT FROM 'METRO38300M38300'
                OR jireh_sub_aid_cents(row->1) < 1) THEN
            RETURN false;
        END IF;
        SELECT jsonb_agg(row ORDER BY jireh_sub_aid_cents(row->1), jireh_sub_aid_cents(row->2))
          INTO aggregate_rows FROM jsonb_array_elements(geographic->'aggregate_rows') row;
        IF regional->>'dataset_sha256' IS DISTINCT FROM encode(sha256(convert_to(jireh_sub_aid_canonical(
               jsonb_build_array(regional->'dataset_version', regional->'dataset_year', aggregate_rows)), 'UTF8')), 'hex') THEN
            RETURN false;
        END IF;
        p := (p - 'geographic') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v3','calculation_version','synthetic-arithmetic-v3');
    END IF;
"""

SCOPE_EXTENSION = """
    IF NEW.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN
        terms := NEW.policy_payload->'geographic'->'terms';
        from_date := (terms->>'effective_from')::date;
        until_date := (terms->>'effective_until')::date;
        -- The mounted restricted journal writes through SECURITY DEFINER.
        -- This experimental publication is only admitted directly.
        IF current_user <> session_user
           OR terms->>'school_id' IS DISTINCT FROM NEW.school_id::text
           OR terms->>'academic_year_id' IS DISTINCT FROM NEW.academic_year_id::text
           OR from_date IS NULL OR until_date IS NULL OR from_date >= until_date
           OR from_date < DATE '2026-10-01' OR until_date > DATE '2027-10-01'
           OR NOT EXISTS (SELECT 1 FROM schools_academicyear
               WHERE id = NEW.academic_year_id AND school_id = NEW.school_id
                 AND from_date >= start_date AND until_date - 1 <= end_date) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic policy scope or period is invalid';
        END IF;
    END IF;
"""


def previous_guards():
    publication = import_module("jireh.financial_aid.migrations.0025_detailed_policy_publication").FORWARD_GUARD
    assessment = import_module("jireh.financial_aid.migrations.0026_detailed_assessment_results").FORWARD_GUARD
    guards = []
    for name, source in (
        ("jireh_sub_aid_policy_valid", publication),
        ("jireh_sub_aid_policy_guard", publication),
        ("jireh_sub_assessment_result_valid", assessment),
    ):
        statements = re.findall(r"CREATE OR REPLACE FUNCTION " + name
                                + r"\([^)]*\).*?\$body\$ LANGUAGE plpgsql;", source, re.S)
        if len(statements) != 1:
            raise RuntimeError("Previous submitted geographic guard source unavailable.")
        guards.append(statements[0])
    return guards


def extend(source, anchor, replacement):
    if source.count(anchor) != 1:
        raise RuntimeError("Previous submitted geographic guard anchor unavailable.")
    return source.replace(anchor, replacement, 1)


def install_guards(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    valid, scope, result = previous_guards()
    declaration = "DECLARE r jsonb; code text; k text;"
    staged = "    -- Staged V3 publishes explicit treatment only; no assessment result is allowed."
    valid = extend(valid, declaration, declaration + " geographic jsonb; terms jsonb; regional jsonb; aggregate_rows jsonb;")
    valid = extend(valid, staged, POLICY_EXTENSION + staged)
    declaration = "DECLARE allocated numeric; budget numeric;"
    budget = "    SELECT COALESCE(SUM(amount_cents),0) INTO allocated"
    scope = extend(scope, declaration, declaration + " terms jsonb; from_date date; until_date date;")
    scope = extend(scope, budget, SCOPE_EXTENSION + budget)
    start = "    IF NOT jireh_sub_aid_policy_valid(policy)"
    result = extend(result, start, (
        "    IF policy->>'schema' = 'synthetic-submitted-aid-policy-v4' THEN RETURN false; END IF;\n" + start
    ))
    for statement in (valid, scope, result):
        schema_editor.execute(statement)


def restore_guards(apps, schema_editor):
    postgres = schema_editor.connection.vendor == "postgresql"
    if postgres:
        schema_editor.execute("LOCK TABLE financial_aid_syntheticaidpolicyrevision IN SHARE ROW EXCLUSIVE MODE")
    rows = apps.get_model("financial_aid", "SyntheticAidPolicyRevision").objects.using(schema_editor.connection.alias)
    if rows.filter(policy_payload__schema=SCHEMA).exists():
        raise IrreversibleError("Retain geographic policy history before rolling back the application.")
    if postgres:
        for statement in previous_guards():
            schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0029_synthetic_residence_review")]
    operations = [migrations.RunPython(install_guards, restore_guards)]
