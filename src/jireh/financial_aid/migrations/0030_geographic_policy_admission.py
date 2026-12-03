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
           OR COALESCE(terms->>'version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR COALESCE(terms->>'effective_from', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
           OR COALESCE(terms->>'effective_until', '') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
           OR jsonb_typeof(terms->'version') IS DISTINCT FROM 'string'
           OR terms->>'school_id' IS DISTINCT FROM p->'detailed_treatment'->>'school_id'
           OR terms->>'academic_year_id' IS DISTINCT FROM p->'detailed_treatment'->>'academic_year_id'
           OR jsonb_typeof(terms->'allowance_breakdown_sha256') IS DISTINCT FROM 'string'
           OR jsonb_typeof(geographic->'terms_sha256') IS DISTINCT FROM 'string'
           OR geographic->>'terms_sha256' IS DISTINCT FROM
               encode(sha256(convert_to(jireh_sub_aid_canonical(terms),'UTF8')),'hex')
           OR NOT jireh_sub_aid_keys(geographic->'housing',
               ARRAY['bedrooms','dataset_version','dataset_schema','workbook_sha256','extract_sha256'])
           OR NOT jireh_sub_aid_keys(regional, ARRAY['dataset_version','dataset_year','dataset_sha256',
               'asset_contribution_bps','rounding','schedule_version','brackets'])
           OR jsonb_typeof(regional->'dataset_version') IS DISTINCT FROM 'string'
           OR COALESCE(regional->>'dataset_version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR jsonb_typeof(regional->'dataset_sha256') IS DISTINCT FROM 'string'
           OR jsonb_typeof(regional->'schedule_version') IS DISTINCT FROM 'string'
           OR COALESCE(regional->>'schedule_version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR COALESCE(regional->>'rounding', '') NOT IN ('FLOOR','HALF_UP','CEILING')
           OR jireh_sub_aid_cents(regional->'dataset_year') NOT BETWEEN 1 AND 9999
           OR jireh_sub_aid_cents(regional->'asset_contribution_bps') > 10000
           OR jsonb_typeof(regional->'brackets') IS DISTINCT FROM 'array'
           OR jsonb_array_length(regional->'brackets') < 1
           OR jsonb_typeof(terms->'tax_categories') IS DISTINCT FROM 'array'
           OR jsonb_typeof(terms->'additional_categories') IS DISTINCT FROM 'array'
           OR jireh_sub_aid_cents(geographic->'housing'->'bedrooms') NOT BETWEEN 0 AND 4
           OR jsonb_typeof(geographic->'aggregate_rows') IS DISTINCT FROM 'array'
           OR jsonb_typeof(geographic->'components') IS DISTINCT FROM 'array'
           OR jsonb_array_length(geographic->'aggregate_rows') < 1
           OR jsonb_array_length(geographic->'aggregate_rows') <> jsonb_array_length(geographic->'components') THEN
            RETURN false;
        END IF;
        PERFORM jireh_sub_aid_cents(terms->'asset_protection_cents');
        covered := ARRAY(SELECT jsonb_array_elements_text(terms->'tax_categories'));
        IF covered IS DISTINCT FROM ARRAY(SELECT DISTINCT x COLLATE "C" FROM unnest(covered) x ORDER BY 1)
           OR EXISTS (SELECT 1 FROM unnest(covered) x WHERE x IS NULL
               OR x NOT IN ('employee_payroll_tax','federal_income_tax','state_income_tax','local_income_tax')) THEN
            RETURN false;
        END IF;
        covered := ARRAY(SELECT jsonb_array_elements_text(terms->'additional_categories'));
        IF covered IS DISTINCT FROM ARRAY(SELECT DISTINCT x COLLATE "C" FROM unnest(covered) x ORDER BY 1)
           OR EXISTS (SELECT 1 FROM unnest(covered) x WHERE x IS NULL OR NOT (x = ANY(component_categories))) THEN
            RETURN false;
        END IF;
        next_lower := 0;
        FOR r IN SELECT value FROM jsonb_array_elements(regional->'brackets') LOOP
            IF NOT jireh_sub_aid_keys(r, ARRAY['lower_cents','upper_cents','rate_bps'])
               OR next_lower IS NULL OR jireh_sub_aid_cents(r->'lower_cents') <> next_lower
               OR jireh_sub_aid_cents(r->'rate_bps') > 10000 THEN
                RETURN false;
            END IF;
            IF r->'upper_cents' = 'null'::jsonb THEN
                next_lower := NULL;
            ELSE
                IF jireh_sub_aid_cents(r->'upper_cents') <= next_lower THEN RETURN false; END IF;
                next_lower := jireh_sub_aid_cents(r->'upper_cents');
            END IF;
        END LOOP;
        IF next_lower IS NOT NULL THEN RETURN false; END IF;
        IF (geographic->'housing') - 'bedrooms' IS DISTINCT FROM '{
            "dataset_version":"hud-fy2027-safmr","dataset_schema":"hud-fy2027-safmr-zip-area-cents-v1",
            "workbook_sha256":"532d862a0a95ebb6ef7ff35a9a12924d2451a5fc985ca57a83fc334f229f0a8a",
            "extract_sha256":"15b242a812ae8d289bae2b93a83bfba66c8ad3911caaa838c26cdbf121e768f1"}'::jsonb THEN
            RETURN false;
        END IF;
        FOR r IN SELECT value FROM jsonb_array_elements(geographic->'aggregate_rows') LOOP
            IF jsonb_typeof(r) <> 'array' OR jsonb_array_length(r) <> 4
               OR r->>0 IS DISTINCT FROM 'METRO38300M38300' OR jireh_sub_aid_cents(r->1) < 1 THEN
                RETURN false;
            END IF;
            PERFORM jireh_sub_aid_cents(r->2);
            PERFORM jireh_sub_aid_cents(r->3);
        END LOOP;
        SELECT jsonb_agg(row ORDER BY jireh_sub_aid_cents(row->1), jireh_sub_aid_cents(row->2))
          INTO aggregate_rows FROM jsonb_array_elements(geographic->'aggregate_rows') row;
        IF regional->>'dataset_sha256' IS DISTINCT FROM encode(sha256(convert_to(jireh_sub_aid_canonical(
               jsonb_build_array(regional->'dataset_version', regional->'dataset_year', aggregate_rows)), 'UTF8')), 'hex') THEN
            RETURN false;
        END IF;

        component_rows := '[]'::jsonb;
        seen := ARRAY[]::text[];
        FOR component IN SELECT value FROM jsonb_array_elements(geographic->'components')
            ORDER BY jireh_sub_aid_cents(value->'adults'), jireh_sub_aid_cents(value->'children') LOOP
            IF NOT jireh_sub_aid_keys(component, ARRAY['region_code','adults','children','allowances'])
               OR component->>'region_code' IS DISTINCT FROM 'METRO38300M38300'
               OR jireh_sub_aid_cents(component->'adults') < 1
               OR jsonb_typeof(component->'allowances') IS DISTINCT FROM 'array' THEN
                RETURN false;
            END IF;
            component_key := (component->>'adults') || ':' || (component->>'children');
            IF component_key = ANY(seen) THEN RETURN false; END IF;
            seen := array_append(seen, component_key);
            covered := ARRAY[]::text[];
            lines := '[]'::jsonb;
            subtotal := 0;
            housing_found := false;
            FOR line IN SELECT value FROM jsonb_array_elements(component->'allowances') LOOP
                IF NOT jireh_sub_aid_keys(line, ARRAY['dataset_version','dataset_sha256','annual_cents','categories'])
                   OR jsonb_typeof(line->'dataset_version') IS DISTINCT FROM 'string'
                   OR COALESCE(line->>'dataset_version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
                   OR jsonb_typeof(line->'dataset_sha256') IS DISTINCT FROM 'string'
                   OR COALESCE(line->>'dataset_sha256', '') !~ '^[0-9a-f]{64}$'
                   OR jsonb_typeof(line->'categories') IS DISTINCT FROM 'array' THEN
                    RETURN false;
                END IF;
                categories := ARRAY(SELECT value FROM jsonb_array_elements_text(line->'categories')
                                     ORDER BY value COLLATE "C");
                IF cardinality(categories) = 0 THEN RETURN false; END IF;
                FOREACH category IN ARRAY categories LOOP
                    IF category IS NULL OR NOT (category = ANY(component_categories)) OR category = ANY(covered) THEN
                        RETURN false;
                    END IF;
                    covered := array_append(covered, category);
                END LOOP;
                cents := jireh_sub_aid_cents(line->'annual_cents');
                subtotal := subtotal + cents;
                IF line->>'dataset_version' = 'hud-fy2027-safmr' THEN
                    IF categories <> ARRAY['basic_utilities','shelter']
                       OR line->>'dataset_sha256' IS DISTINCT FROM geographic->'housing'->>'extract_sha256'
                       OR cents <> (ARRAY[1416000,1500000,1824000,2328000,2532000])[
                           jireh_sub_aid_cents(geographic->'housing'->'bedrooms')::integer + 1] THEN
                        RETURN false;
                    END IF;
                    housing_found := true;
                END IF;
                lines := lines || jsonb_build_array(jsonb_build_array(categories,
                    line->'dataset_version', line->'dataset_sha256', cents));
            END LOOP;
            -- Match the entire ordered row to distinguish adult and child counts.
            IF NOT housing_found OR NOT EXISTS (
                SELECT 1 FROM jsonb_array_elements(aggregate_rows)
                 WHERE value = jsonb_build_array(component->'region_code', component->'adults',
                                                 component->'children', subtotal)
            ) THEN
                RETURN false;
            END IF;
            -- Non-overlap makes every normalized line's first category unique.
            SELECT jsonb_agg(value ORDER BY (value->0->>0) COLLATE "C") INTO lines FROM jsonb_array_elements(lines);
            component_rows := component_rows || jsonb_build_array(jsonb_build_array(
                component->'region_code', component->'adults', component->'children', lines));
        END LOOP;
        IF terms->>'allowance_breakdown_sha256' IS DISTINCT FROM encode(sha256(convert_to(jireh_sub_aid_canonical(
               jsonb_build_array('geographic-allowance-breakdown-v1', component_rows)), 'UTF8')), 'hex') THEN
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
    valid = extend(valid, declaration, declaration + """
    geographic jsonb; terms jsonb; regional jsonb; aggregate_rows jsonb;
    component jsonb; line jsonb; lines jsonb; component_rows jsonb;
    component_key text; seen text[]; category text; categories text[]; covered text[];
    next_lower numeric; cents numeric; subtotal numeric; housing_found boolean;
    component_categories CONSTANT text[] := ARRAY['shelter','basic_utilities','communications','food_at_home',
        'basic_clothing','household_supplies','transportation','health_insurance','medical_out_of_pocket',
        'childcare','disability_support'];""")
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
