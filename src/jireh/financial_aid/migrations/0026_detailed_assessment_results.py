"""Accept distinct V3 assessment results under the existing award guard."""
from importlib import import_module
import re

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


FORWARD_GUARD = """
CREATE OR REPLACE FUNCTION jireh_sub_assessment_result_valid(result jsonb, policy jsonb, plan jsonb, selections jsonb)
RETURNS boolean AS $body$
DECLARE s jsonb; b jsonb; current_bucket text; k text; total numeric:=0; student_total numeric;
    all_ready boolean:=true; student_ready boolean; tuition_total numeric:=0; discount_total numeric:=0;
    least_tuition numeric; expected_discount numeric; costs numeric; selected_count integer; explicit_costs boolean;
BEGIN
    IF NOT jireh_sub_aid_policy_valid(policy) THEN RETURN false; END IF;
    explicit_costs := policy->>'schema' IN ('synthetic-submitted-aid-policy-v2','synthetic-submitted-aid-policy-v3');
    IF NOT jireh_sub_aid_keys(result,ARRAY['schema','source_version','policy_sha256','plan_id','school_budget_cents',
        'ready','students','household_recommendation_cents'])
       OR result->>'schema' IS DISTINCT FROM (CASE
           WHEN policy->>'schema'='synthetic-submitted-aid-policy-v3' THEN 'synthetic-submitted-assessment-v3'
           WHEN explicit_costs THEN 'synthetic-submitted-assessment-v2'
           ELSE 'synthetic-submitted-assessment-v1' END)
       OR jsonb_typeof(result->'ready') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(result->'students') IS DISTINCT FROM 'array' THEN RETURN false; END IF;
    selected_count := jsonb_array_length(result->'students');
    IF selected_count<1 OR (NOT explicit_costs AND selected_count>2)
       OR selected_count<>jsonb_array_length(selections)
       OR (SELECT COUNT(DISTINCT x->'selection_id') FROM jsonb_array_elements(result->'students') x)<>selected_count
       OR jireh_sub_aid_cents(result->'school_budget_cents')<>jireh_sub_aid_cents(plan->'annual_aid_budget_cents') THEN
        RETURN false;
    END IF;
    FOR s IN SELECT value FROM jsonb_array_elements(result->'students') LOOP
        IF NOT jireh_sub_aid_keys(s,ARRAY['selection_id','tuition_cents','sibling_discount_cents','required_fee_cents',
            'cost_ceiling_cents','ready','buckets','recommendation_cents'])
           OR NOT selections @> jsonb_build_array(s->'selection_id')
           OR jsonb_typeof(s->'ready') IS DISTINCT FROM 'boolean'
           OR jsonb_typeof(s->'buckets') IS DISTINCT FROM 'array' OR jsonb_array_length(s->'buckets')<>5
           OR (SELECT array_agg(x->>'bucket' ORDER BY n) FROM jsonb_array_elements(s->'buckets') WITH ORDINALITY q(x,n))
               IS DISTINCT FROM ARRAY['need','mission','marketing','merit','hardship'] THEN RETURN false; END IF;
        FOREACH k IN ARRAY ARRAY['tuition_cents','sibling_discount_cents','required_fee_cents','cost_ceiling_cents'] LOOP
            PERFORM jireh_sub_aid_cents(s->k);
        END LOOP;
        IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(plan->'grade_bands') grade
                       WHERE grade->'tuition_cents'=s->'tuition_cents')
           OR jireh_sub_aid_cents(s->'sibling_discount_cents')>jireh_sub_aid_cents(s->'tuition_cents')
           OR s->'required_fee_cents' IS DISTINCT FROM plan->'required_fee_cents' THEN RETURN false; END IF;
        costs := jireh_sub_aid_cents(s->'tuition_cents')-jireh_sub_aid_cents(s->'sibling_discount_cents')
            + CASE WHEN policy->'stacking'->>'cost_basis'='NET_TUITION_AND_REQUIRED_FEES'
              THEN jireh_sub_aid_cents(s->'required_fee_cents') ELSE 0 END;
        IF costs<>jireh_sub_aid_cents(s->'cost_ceiling_cents') THEN RETURN false; END IF;
        tuition_total := tuition_total+jireh_sub_aid_cents(s->'tuition_cents');
        least_tuition := LEAST(least_tuition,jireh_sub_aid_cents(s->'tuition_cents'));
        discount_total := discount_total+jireh_sub_aid_cents(s->'sibling_discount_cents');
        student_ready := true; student_total := 0;
        FOR b IN SELECT value FROM jsonb_array_elements(s->'buckets') LOOP
            current_bucket := b->>'bucket';
            IF NOT jireh_sub_aid_keys(b,ARRAY['bucket','state','recommendation_cents'])
               OR jsonb_typeof(b->'state') IS DISTINCT FROM 'string'
               OR b->>'state' NOT IN ('ready','missing','unverified','ineligible','stale') THEN RETURN false; END IF;
            student_ready := student_ready AND b->>'state'='ready';
            IF result->'ready'='true'::jsonb THEN
                IF jireh_sub_aid_cents(b->'recommendation_cents')>
                   jireh_sub_aid_cents(policy->'bucket_rules'->current_bucket->'maximum_recommendation_cents') THEN RETURN false; END IF;
                student_total := student_total+jireh_sub_aid_cents(b->'recommendation_cents');
            ELSIF b->'recommendation_cents' IS DISTINCT FROM 'null'::jsonb THEN RETURN false;
            END IF;
        END LOOP;
        IF s->'ready' IS DISTINCT FROM to_jsonb(student_ready) THEN RETURN false; END IF;
        all_ready := all_ready AND student_ready;
        IF result->'ready'='true'::jsonb THEN
            IF student_total<>jireh_sub_aid_cents(s->'recommendation_cents')
               OR student_total>jireh_sub_aid_cents(policy->'limits'->'student_review_ceiling_cents') THEN RETURN false; END IF;
            total := total+student_total;
        ELSIF s->'recommendation_cents' IS DISTINCT FROM 'null'::jsonb THEN RETURN false;
        END IF;
    END LOOP;
    IF NOT explicit_costs THEN
        expected_discount := CASE WHEN selected_count=2 THEN
            floor((2*least_tuition*jireh_sub_aid_cents(plan->'sibling_discount_bps')+10000)/20000) ELSE 0 END;
        IF discount_total<>expected_discount THEN RETURN false; END IF;
    END IF;
    IF result->'ready' IS DISTINCT FROM to_jsonb(all_ready) THEN RETURN false; END IF;
    IF all_ready THEN
        IF total<>jireh_sub_aid_cents(result->'household_recommendation_cents')
           OR total>jireh_sub_aid_cents(policy->'limits'->'household_review_ceiling_cents') THEN RETURN false; END IF;
    ELSIF result->'household_recommendation_cents' IS DISTINCT FROM 'null'::jsonb THEN RETURN false;
    END IF;
    RETURN true;
END;
$body$ LANGUAGE plpgsql;
"""


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(FORWARD_GUARD)


def restore_previous_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE financial_aid_syntheticsubmittedassessment IN SHARE ROW EXCLUSIVE MODE")
    rows = apps.get_model("financial_aid", "SyntheticSubmittedAssessment").objects.using(schema_editor.connection.alias)
    if rows.filter(result_payload__schema="synthetic-submitted-assessment-v3").exists():
        raise IrreversibleError("Retain detailed assessment history; restore a matching backup in isolation.")
    if schema_editor.connection.vendor != "postgresql":
        return
    source = import_module("jireh.financial_aid.migrations.0025_detailed_policy_publication").FORWARD_GUARD
    statements = re.findall(r"CREATE OR REPLACE FUNCTION jireh_sub_assessment_result_valid"
                            r"\([^)]*\)\s*RETURNS\b.*?\$body\$ LANGUAGE plpgsql;", source, re.S)
    if len(statements) != 1:
        raise RuntimeError("Previous submitted assessment guard unavailable.")
    schema_editor.execute(statements[0])


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0025_detailed_policy_publication")]
    operations = [migrations.RunPython(install_guard, restore_previous_guard)]
