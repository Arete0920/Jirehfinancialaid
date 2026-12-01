"""Persist explicit staged detailed policy without changing V1/V2 evaluation."""
from importlib import import_module
import re

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


FORWARD_GUARD = """
CREATE OR REPLACE FUNCTION jireh_sub_aid_policy_valid(p jsonb) RETURNS boolean AS $body$
DECLARE r jsonb; code text; k text;
    treatment jsonb; rules jsonb;
    detailed_allowed CONSTANT jsonb := '{"assets.business":"ASSET","assets.cds":"ASSET","assets.checking":"ASSET","assets.investments":"ASSET","assets.other":"ASSET","assets.retirement":"ASSET","assets.savings":"ASSET","assets.trusts":"ASSET","businesses.gross_assets":"INFORMATIONAL","businesses.income_annual":"INFORMATIONAL","businesses.liabilities":"INFORMATIONAL","businesses.loss_annual":"INFORMATIONAL","businesses.net_equity":"INFORMATIONAL","circumstances.expected_income":"INFORMATIONAL","circumstances.extraordinary_expenses":"INFORMATIONAL","circumstances.tuition_contribution":"INFORMATIONAL","debts.credit_cards":"LIABILITY","debts.other":"LIABILITY","debts.personal_loans":"LIABILITY","debts.student_loans":"LIABILITY","education.education_savings":"ASSET","education.scholarships":"INFORMATIONAL","education.student_income":"INCOME","education.third_party_tuition":"INFORMATIONAL","education.trust_balance":"ASSET","education.tuition":"INFORMATIONAL","expenses.alimony_paid":"INFORMATIONAL","expenses.auto_insurance":"INFORMATIONAL","expenses.charitable_giving":"INFORMATIONAL","expenses.child_support_paid":"INFORMATIONAL","expenses.childcare":"INFORMATIONAL","expenses.clothing":"INFORMATIONAL","expenses.dependent_support":"INFORMATIONAL","expenses.eldercare":"INFORMATIONAL","expenses.electricity":"INFORMATIONAL","expenses.federal_taxes":"INFORMATIONAL","expenses.fuel":"INFORMATIONAL","expenses.groceries":"INFORMATIONAL","expenses.health_insurance":"INFORMATIONAL","expenses.heating":"INFORMATIONAL","expenses.life_insurance":"INFORMATIONAL","expenses.medical":"INFORMATIONAL","expenses.other":"INFORMATIONAL","expenses.other_loan_payments":"INFORMATIONAL","expenses.phone_internet":"INFORMATIONAL","expenses.public_transport":"INFORMATIONAL","expenses.retirement_contributions":"INFORMATIONAL","expenses.state_local_taxes":"INFORMATIONAL","expenses.trash":"INFORMATIONAL","expenses.vehicle_maintenance":"INFORMATIONAL","expenses.water_sewer":"INFORMATIONAL","housing.equity_loan_balance":"LIABILITY","housing.hoa_monthly":"INFORMATIONAL","housing.housing_assistance_monthly":"INFORMATIONAL","housing.insurance_annual":"INFORMATIONAL","housing.market_value":"ASSET","housing.mortgage_balance":"LIABILITY","housing.mortgage_interest_annual":"INFORMATIONAL","housing.mortgage_monthly":"INFORMATIONAL","housing.property_tax_annual":"INFORMATIONAL","housing.purchase_price":"INFORMATIONAL","housing.refinance_amount":"INFORMATIONAL","housing.rent_monthly":"INFORMATIONAL","housing.renters_insurance_annual":"INFORMATIONAL","income.alimony":"INCOME","income.business":"INCOME","income.capital_gains":"INCOME","income.child_support":"INCOME","income.disability":"INCOME","income.gifts":"INCOME","income.interest_dividends":"INCOME","income.other":"INCOME","income.rental":"INCOME","income.retirement":"INCOME","income.social_security":"INCOME","income.trust":"INCOME","income.unemployment":"INCOME","income.wages":"INCOME","properties.equity_loan_balance":"LIABILITY","properties.hoa_monthly":"INFORMATIONAL","properties.insurance_annual":"INFORMATIONAL","properties.market_value":"ASSET","properties.mortgage_balance":"LIABILITY","properties.mortgage_interest_annual":"INFORMATIONAL","properties.mortgage_monthly":"INFORMATIONAL","properties.property_tax_annual":"INFORMATIONAL","properties.purchase_price":"INFORMATIONAL","properties.refinance_amount":"INFORMATIONAL","vehicles.loan_balance":"LIABILITY","vehicles.market_value":"ASSET","vehicles.payment_monthly":"INFORMATIONAL"}'::jsonb;
BEGIN
    -- Staged V3 publishes explicit treatment only; no assessment result is allowed.
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v3' THEN
        treatment := p->'detailed_treatment';
        IF p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v3'
           OR NOT jireh_sub_aid_keys(treatment,ARRAY['version','school_id','academic_year_id',
               'reporting_year','balance_date','secured_debt_mode','missing_value_mode','profile_schema',
               'fields','expense_treatment','business_treatment'])
           OR jsonb_typeof(treatment->'version') IS DISTINCT FROM 'string'
           OR (treatment->>'version') !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63} authorizes only explicit, verified per-student amounts. Normalize its
    -- declared envelope to reuse every existing V1 policy-value check below.
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v2' THEN
        IF p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v2'
           OR p->'household_costs' IS DISTINCT FROM
              '{"discount_mode":"VERIFIED_PER_STUDENT_AMOUNTS"}'::jsonb THEN
            RETURN false;
        END IF;
        p := (p - 'household_costs') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v1','calculation_version','synthetic-arithmetic-v1');
    END IF;
    IF NOT jireh_sub_aid_keys(p,ARRAY['schema','currency','calculation_version','financial','need','bucket_rules',
        'limits','stacking','unresolved_evidence','budget_source','context_max_age_seconds',
        'assessment_max_age_seconds','adjustments','permissions'])
       OR p->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v1' OR p->>'currency' IS DISTINCT FROM 'USD'
       OR p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v1'
       OR p->>'unresolved_evidence' IS DISTINCT FROM 'WITHHOLD_ALL' OR p->>'budget_source' IS DISTINCT FROM 'PINNED_PLAN_ANNUAL_AID_BUDGET'
       OR NOT jireh_sub_aid_keys(p->'financial',ARRAY['reporting_year','balance_date','min_cents','max_cents','categories'])
       OR NOT jireh_sub_aid_keys(p->'financial'->'categories',ARRAY['income','assets','liabilities','expenses'])
       OR NOT jireh_sub_aid_keys(p->'need',ARRAY['dataset_version','dataset_year','dataset_sha256','crosswalk_sha256',
           'income_contribution_bps','asset_contribution_bps','rounding'])
       OR NOT jireh_sub_aid_keys(p->'bucket_rules',ARRAY['need','mission','marketing','merit','hardship'])
       OR NOT jireh_sub_aid_keys(p->'limits',ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
           'student_award_cap_cents','household_award_cap_cents'])
       OR NOT jireh_sub_aid_keys(p->'stacking',ARRAY['cost_basis','mode','allow_above_recommendation'])
       OR NOT jireh_sub_aid_keys(p->'adjustments',ARRAY['allow_zero_release_from_historical_assessment'])
       OR p->'permissions' IS DISTINCT FROM '{"configure":"configure_synthetic_aid_policy", "assess":"assess_synthetic_submitted_aid", "decide":"decide_synthetic_student_aid"}'::jsonb THEN
        RETURN false;
    END IF;
    IF jireh_sub_aid_cents(p->'financial'->'reporting_year') NOT BETWEEN 1 AND 9999
       OR jireh_sub_aid_cents(p->'need'->'dataset_year') NOT BETWEEN 1 AND 9999
       OR jsonb_typeof(p->'financial'->'balance_date') IS DISTINCT FROM 'string'
       OR (p->'financial'->>'balance_date') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR EXTRACT(YEAR FROM (p->'financial'->>'balance_date')::date) <> (p->'financial'->>'reporting_year')::integer
       OR jireh_sub_aid_cents(p->'financial'->'min_cents')>jireh_sub_aid_cents(p->'financial'->'max_cents')
       OR jsonb_typeof(p->'need'->'dataset_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'dataset_sha256') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'crosswalk_sha256') IS DISTINCT FROM 'string'
       OR p->'need'->>'dataset_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR p->'need'->>'dataset_sha256' !~ '^[0-9a-f]{64}$' OR p->'need'->>'crosswalk_sha256' !~ '^[0-9a-f]{64}$'
       OR jireh_sub_aid_cents(p->'need'->'income_contribution_bps')>10000
       OR jireh_sub_aid_cents(p->'need'->'asset_contribution_bps')>10000
       OR jsonb_typeof(p->'need'->'rounding') IS DISTINCT FROM 'string'
       OR p->'need'->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
       OR jsonb_typeof(p->'stacking'->'cost_basis') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'stacking'->'mode') IS DISTINCT FROM 'string'
       OR p->'stacking'->>'cost_basis' NOT IN ('NET_TUITION','NET_TUITION_AND_REQUIRED_FEES')
       OR p->'stacking'->>'mode' NOT IN ('SUM_WITHIN_COST','SINGLE_NONZERO_BUCKET')
       OR jsonb_typeof(p->'stacking'->'allow_above_recommendation') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p->'adjustments'->'allow_zero_release_from_historical_assessment') IS DISTINCT FROM 'boolean'
       OR jireh_sub_aid_cents(p->'context_max_age_seconds') NOT BETWEEN 1 AND 2147483647
       OR jireh_sub_aid_cents(p->'assessment_max_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
    FOREACH k IN ARRAY ARRAY['income','assets','liabilities','expenses'] LOOP
        r := p->'financial'->'categories'->k;
        IF jsonb_typeof(r) IS DISTINCT FROM 'array' OR jsonb_array_length(r)=0
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(r) x WHERE jsonb_typeof(x)<>'string'
               OR btrim(x#>>'{}',chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||chr(28)||chr(29)||chr(30)||chr(31)
                   ||chr(32)||chr(133)||chr(160)||chr(5760)||chr(8192)||chr(8193)||chr(8194)||chr(8195)
                   ||chr(8196)||chr(8197)||chr(8198)||chr(8199)||chr(8200)||chr(8201)||chr(8202)
                   ||chr(8232)||chr(8233)||chr(8239)||chr(8287)||chr(12288))='')
           OR (SELECT COUNT(DISTINCT x) FROM jsonb_array_elements(r) x)<>jsonb_array_length(r) THEN RETURN false; END IF;
    END LOOP;
    FOREACH k IN ARRAY ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
                             'student_award_cap_cents','household_award_cap_cents'] LOOP
        PERFORM jireh_sub_aid_cents(p->'limits'->k);
    END LOOP;
    FOREACH code IN ARRAY ARRAY['need','mission','marketing','merit','hardship'] LOOP
        r := p->'bucket_rules'->code;
        IF NOT jireh_sub_aid_keys(r,ARRAY['criterion_version','basis_source','numerator','denominator','rounding',
            'maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents','maximum_evidence_age_seconds'])
           OR jsonb_typeof(r->'criterion_version') IS DISTINCT FROM 'string'
           OR r->>'criterion_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR r->>'basis_source' IS DISTINCT FROM (CASE WHEN code='need' THEN 'DERIVED_REGIONAL_NEED_ALLOCATION' ELSE 'VERIFIED_FIXTURE_AMOUNT' END)
           OR jireh_sub_aid_cents(r->'denominator') NOT BETWEEN 1 AND 1000000
           OR jireh_sub_aid_cents(r->'numerator')>jireh_sub_aid_cents(r->'denominator')
           OR jsonb_typeof(r->'rounding') IS DISTINCT FROM 'string'
           OR r->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
           OR jireh_sub_aid_cents(r->'maximum_evidence_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
        FOREACH k IN ARRAY ARRAY['maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents'] LOOP
            PERFORM jireh_sub_aid_cents(r->k);
        END LOOP;
    END LOOP;
    RETURN true;
EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
    RETURN false;
END;

           OR jsonb_typeof(treatment->'school_id') IS DISTINCT FROM 'string'
           OR jsonb_typeof(treatment->'academic_year_id') IS DISTINCT FROM 'string'
           OR (treatment->>'school_id') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12} authorizes only explicit, verified per-student amounts. Normalize its
    -- declared envelope to reuse every existing V1 policy-value check below.
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v2' THEN
        IF p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v2'
           OR p->'household_costs' IS DISTINCT FROM
              '{"discount_mode":"VERIFIED_PER_STUDENT_AMOUNTS"}'::jsonb THEN
            RETURN false;
        END IF;
        p := (p - 'household_costs') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v1','calculation_version','synthetic-arithmetic-v1');
    END IF;
    IF NOT jireh_sub_aid_keys(p,ARRAY['schema','currency','calculation_version','financial','need','bucket_rules',
        'limits','stacking','unresolved_evidence','budget_source','context_max_age_seconds',
        'assessment_max_age_seconds','adjustments','permissions'])
       OR p->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v1' OR p->>'currency' IS DISTINCT FROM 'USD'
       OR p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v1'
       OR p->>'unresolved_evidence' IS DISTINCT FROM 'WITHHOLD_ALL' OR p->>'budget_source' IS DISTINCT FROM 'PINNED_PLAN_ANNUAL_AID_BUDGET'
       OR NOT jireh_sub_aid_keys(p->'financial',ARRAY['reporting_year','balance_date','min_cents','max_cents','categories'])
       OR NOT jireh_sub_aid_keys(p->'financial'->'categories',ARRAY['income','assets','liabilities','expenses'])
       OR NOT jireh_sub_aid_keys(p->'need',ARRAY['dataset_version','dataset_year','dataset_sha256','crosswalk_sha256',
           'income_contribution_bps','asset_contribution_bps','rounding'])
       OR NOT jireh_sub_aid_keys(p->'bucket_rules',ARRAY['need','mission','marketing','merit','hardship'])
       OR NOT jireh_sub_aid_keys(p->'limits',ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
           'student_award_cap_cents','household_award_cap_cents'])
       OR NOT jireh_sub_aid_keys(p->'stacking',ARRAY['cost_basis','mode','allow_above_recommendation'])
       OR NOT jireh_sub_aid_keys(p->'adjustments',ARRAY['allow_zero_release_from_historical_assessment'])
       OR p->'permissions' IS DISTINCT FROM '{"configure":"configure_synthetic_aid_policy", "assess":"assess_synthetic_submitted_aid", "decide":"decide_synthetic_student_aid"}'::jsonb THEN
        RETURN false;
    END IF;
    IF jireh_sub_aid_cents(p->'financial'->'reporting_year') NOT BETWEEN 1 AND 9999
       OR jireh_sub_aid_cents(p->'need'->'dataset_year') NOT BETWEEN 1 AND 9999
       OR jsonb_typeof(p->'financial'->'balance_date') IS DISTINCT FROM 'string'
       OR (p->'financial'->>'balance_date') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR EXTRACT(YEAR FROM (p->'financial'->>'balance_date')::date) <> (p->'financial'->>'reporting_year')::integer
       OR jireh_sub_aid_cents(p->'financial'->'min_cents')>jireh_sub_aid_cents(p->'financial'->'max_cents')
       OR jsonb_typeof(p->'need'->'dataset_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'dataset_sha256') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'crosswalk_sha256') IS DISTINCT FROM 'string'
       OR p->'need'->>'dataset_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR p->'need'->>'dataset_sha256' !~ '^[0-9a-f]{64}$' OR p->'need'->>'crosswalk_sha256' !~ '^[0-9a-f]{64}$'
       OR jireh_sub_aid_cents(p->'need'->'income_contribution_bps')>10000
       OR jireh_sub_aid_cents(p->'need'->'asset_contribution_bps')>10000
       OR jsonb_typeof(p->'need'->'rounding') IS DISTINCT FROM 'string'
       OR p->'need'->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
       OR jsonb_typeof(p->'stacking'->'cost_basis') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'stacking'->'mode') IS DISTINCT FROM 'string'
       OR p->'stacking'->>'cost_basis' NOT IN ('NET_TUITION','NET_TUITION_AND_REQUIRED_FEES')
       OR p->'stacking'->>'mode' NOT IN ('SUM_WITHIN_COST','SINGLE_NONZERO_BUCKET')
       OR jsonb_typeof(p->'stacking'->'allow_above_recommendation') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p->'adjustments'->'allow_zero_release_from_historical_assessment') IS DISTINCT FROM 'boolean'
       OR jireh_sub_aid_cents(p->'context_max_age_seconds') NOT BETWEEN 1 AND 2147483647
       OR jireh_sub_aid_cents(p->'assessment_max_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
    FOREACH k IN ARRAY ARRAY['income','assets','liabilities','expenses'] LOOP
        r := p->'financial'->'categories'->k;
        IF jsonb_typeof(r) IS DISTINCT FROM 'array' OR jsonb_array_length(r)=0
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(r) x WHERE jsonb_typeof(x)<>'string'
               OR btrim(x#>>'{}',chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||chr(28)||chr(29)||chr(30)||chr(31)
                   ||chr(32)||chr(133)||chr(160)||chr(5760)||chr(8192)||chr(8193)||chr(8194)||chr(8195)
                   ||chr(8196)||chr(8197)||chr(8198)||chr(8199)||chr(8200)||chr(8201)||chr(8202)
                   ||chr(8232)||chr(8233)||chr(8239)||chr(8287)||chr(12288))='')
           OR (SELECT COUNT(DISTINCT x) FROM jsonb_array_elements(r) x)<>jsonb_array_length(r) THEN RETURN false; END IF;
    END LOOP;
    FOREACH k IN ARRAY ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
                             'student_award_cap_cents','household_award_cap_cents'] LOOP
        PERFORM jireh_sub_aid_cents(p->'limits'->k);
    END LOOP;
    FOREACH code IN ARRAY ARRAY['need','mission','marketing','merit','hardship'] LOOP
        r := p->'bucket_rules'->code;
        IF NOT jireh_sub_aid_keys(r,ARRAY['criterion_version','basis_source','numerator','denominator','rounding',
            'maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents','maximum_evidence_age_seconds'])
           OR jsonb_typeof(r->'criterion_version') IS DISTINCT FROM 'string'
           OR r->>'criterion_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR r->>'basis_source' IS DISTINCT FROM (CASE WHEN code='need' THEN 'DERIVED_REGIONAL_NEED_ALLOCATION' ELSE 'VERIFIED_FIXTURE_AMOUNT' END)
           OR jireh_sub_aid_cents(r->'denominator') NOT BETWEEN 1 AND 1000000
           OR jireh_sub_aid_cents(r->'numerator')>jireh_sub_aid_cents(r->'denominator')
           OR jsonb_typeof(r->'rounding') IS DISTINCT FROM 'string'
           OR r->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
           OR jireh_sub_aid_cents(r->'maximum_evidence_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
        FOREACH k IN ARRAY ARRAY['maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents'] LOOP
            PERFORM jireh_sub_aid_cents(r->k);
        END LOOP;
    END LOOP;
    RETURN true;
EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
    RETURN false;
END;

           OR (treatment->>'academic_year_id') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12} authorizes only explicit, verified per-student amounts. Normalize its
    -- declared envelope to reuse every existing V1 policy-value check below.
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v2' THEN
        IF p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v2'
           OR p->'household_costs' IS DISTINCT FROM
              '{"discount_mode":"VERIFIED_PER_STUDENT_AMOUNTS"}'::jsonb THEN
            RETURN false;
        END IF;
        p := (p - 'household_costs') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v1','calculation_version','synthetic-arithmetic-v1');
    END IF;
    IF NOT jireh_sub_aid_keys(p,ARRAY['schema','currency','calculation_version','financial','need','bucket_rules',
        'limits','stacking','unresolved_evidence','budget_source','context_max_age_seconds',
        'assessment_max_age_seconds','adjustments','permissions'])
       OR p->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v1' OR p->>'currency' IS DISTINCT FROM 'USD'
       OR p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v1'
       OR p->>'unresolved_evidence' IS DISTINCT FROM 'WITHHOLD_ALL' OR p->>'budget_source' IS DISTINCT FROM 'PINNED_PLAN_ANNUAL_AID_BUDGET'
       OR NOT jireh_sub_aid_keys(p->'financial',ARRAY['reporting_year','balance_date','min_cents','max_cents','categories'])
       OR NOT jireh_sub_aid_keys(p->'financial'->'categories',ARRAY['income','assets','liabilities','expenses'])
       OR NOT jireh_sub_aid_keys(p->'need',ARRAY['dataset_version','dataset_year','dataset_sha256','crosswalk_sha256',
           'income_contribution_bps','asset_contribution_bps','rounding'])
       OR NOT jireh_sub_aid_keys(p->'bucket_rules',ARRAY['need','mission','marketing','merit','hardship'])
       OR NOT jireh_sub_aid_keys(p->'limits',ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
           'student_award_cap_cents','household_award_cap_cents'])
       OR NOT jireh_sub_aid_keys(p->'stacking',ARRAY['cost_basis','mode','allow_above_recommendation'])
       OR NOT jireh_sub_aid_keys(p->'adjustments',ARRAY['allow_zero_release_from_historical_assessment'])
       OR p->'permissions' IS DISTINCT FROM '{"configure":"configure_synthetic_aid_policy", "assess":"assess_synthetic_submitted_aid", "decide":"decide_synthetic_student_aid"}'::jsonb THEN
        RETURN false;
    END IF;
    IF jireh_sub_aid_cents(p->'financial'->'reporting_year') NOT BETWEEN 1 AND 9999
       OR jireh_sub_aid_cents(p->'need'->'dataset_year') NOT BETWEEN 1 AND 9999
       OR jsonb_typeof(p->'financial'->'balance_date') IS DISTINCT FROM 'string'
       OR (p->'financial'->>'balance_date') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR EXTRACT(YEAR FROM (p->'financial'->>'balance_date')::date) <> (p->'financial'->>'reporting_year')::integer
       OR jireh_sub_aid_cents(p->'financial'->'min_cents')>jireh_sub_aid_cents(p->'financial'->'max_cents')
       OR jsonb_typeof(p->'need'->'dataset_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'dataset_sha256') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'crosswalk_sha256') IS DISTINCT FROM 'string'
       OR p->'need'->>'dataset_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR p->'need'->>'dataset_sha256' !~ '^[0-9a-f]{64}$' OR p->'need'->>'crosswalk_sha256' !~ '^[0-9a-f]{64}$'
       OR jireh_sub_aid_cents(p->'need'->'income_contribution_bps')>10000
       OR jireh_sub_aid_cents(p->'need'->'asset_contribution_bps')>10000
       OR jsonb_typeof(p->'need'->'rounding') IS DISTINCT FROM 'string'
       OR p->'need'->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
       OR jsonb_typeof(p->'stacking'->'cost_basis') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'stacking'->'mode') IS DISTINCT FROM 'string'
       OR p->'stacking'->>'cost_basis' NOT IN ('NET_TUITION','NET_TUITION_AND_REQUIRED_FEES')
       OR p->'stacking'->>'mode' NOT IN ('SUM_WITHIN_COST','SINGLE_NONZERO_BUCKET')
       OR jsonb_typeof(p->'stacking'->'allow_above_recommendation') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p->'adjustments'->'allow_zero_release_from_historical_assessment') IS DISTINCT FROM 'boolean'
       OR jireh_sub_aid_cents(p->'context_max_age_seconds') NOT BETWEEN 1 AND 2147483647
       OR jireh_sub_aid_cents(p->'assessment_max_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
    FOREACH k IN ARRAY ARRAY['income','assets','liabilities','expenses'] LOOP
        r := p->'financial'->'categories'->k;
        IF jsonb_typeof(r) IS DISTINCT FROM 'array' OR jsonb_array_length(r)=0
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(r) x WHERE jsonb_typeof(x)<>'string'
               OR btrim(x#>>'{}',chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||chr(28)||chr(29)||chr(30)||chr(31)
                   ||chr(32)||chr(133)||chr(160)||chr(5760)||chr(8192)||chr(8193)||chr(8194)||chr(8195)
                   ||chr(8196)||chr(8197)||chr(8198)||chr(8199)||chr(8200)||chr(8201)||chr(8202)
                   ||chr(8232)||chr(8233)||chr(8239)||chr(8287)||chr(12288))='')
           OR (SELECT COUNT(DISTINCT x) FROM jsonb_array_elements(r) x)<>jsonb_array_length(r) THEN RETURN false; END IF;
    END LOOP;
    FOREACH k IN ARRAY ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
                             'student_award_cap_cents','household_award_cap_cents'] LOOP
        PERFORM jireh_sub_aid_cents(p->'limits'->k);
    END LOOP;
    FOREACH code IN ARRAY ARRAY['need','mission','marketing','merit','hardship'] LOOP
        r := p->'bucket_rules'->code;
        IF NOT jireh_sub_aid_keys(r,ARRAY['criterion_version','basis_source','numerator','denominator','rounding',
            'maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents','maximum_evidence_age_seconds'])
           OR jsonb_typeof(r->'criterion_version') IS DISTINCT FROM 'string'
           OR r->>'criterion_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR r->>'basis_source' IS DISTINCT FROM (CASE WHEN code='need' THEN 'DERIVED_REGIONAL_NEED_ALLOCATION' ELSE 'VERIFIED_FIXTURE_AMOUNT' END)
           OR jireh_sub_aid_cents(r->'denominator') NOT BETWEEN 1 AND 1000000
           OR jireh_sub_aid_cents(r->'numerator')>jireh_sub_aid_cents(r->'denominator')
           OR jsonb_typeof(r->'rounding') IS DISTINCT FROM 'string'
           OR r->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
           OR jireh_sub_aid_cents(r->'maximum_evidence_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
        FOREACH k IN ARRAY ARRAY['maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents'] LOOP
            PERFORM jireh_sub_aid_cents(r->k);
        END LOOP;
    END LOOP;
    RETURN true;
EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
    RETURN false;
END;

           OR treatment->>'school_id'='00000000-0000-0000-0000-000000000000'
           OR treatment->>'academic_year_id'='00000000-0000-0000-0000-000000000000'
           OR jireh_sub_aid_cents(treatment->'reporting_year') NOT BETWEEN 1900 AND 9998
           OR treatment->'reporting_year' IS DISTINCT FROM p->'financial'->'reporting_year'
           OR treatment->'balance_date' IS DISTINCT FROM p->'financial'->'balance_date'
           OR treatment->>'profile_schema' IS DISTINCT FROM 'fictional-financial-detail-v1'
           OR jsonb_typeof(treatment->'secured_debt_mode') IS DISTINCT FROM 'string'
           OR treatment->>'secured_debt_mode' NOT IN ('FULL_BALANCE','CAP_AT_ASSET_VALUE')
           OR jsonb_typeof(treatment->'missing_value_mode') IS DISTINCT FROM 'string'
           OR treatment->>'missing_value_mode' NOT IN ('EXPLICIT_VALUES_ONLY','ATTESTED_NOT_APPLICABLE')
           OR treatment->>'expense_treatment' IS DISTINCT FROM 'REGIONAL_ALLOWANCE_ONLY'
           OR treatment->>'business_treatment' IS DISTINCT FROM 'RECONCILE_REPORTED_HOUSEHOLD_SHARE_V1'
           OR jsonb_typeof(treatment->'fields') IS DISTINCT FROM 'array'
           OR jsonb_typeof(p->'detailed_treatment_sha256') IS DISTINCT FROM 'string'
           OR p->>'detailed_treatment_sha256' IS DISTINCT FROM
               encode(sha256(convert_to(jireh_sub_aid_canonical(treatment),'UTF8')),'hex') THEN
            RETURN false;
        END IF;
        FOR r IN SELECT value FROM jsonb_array_elements(treatment->'fields') LOOP
            IF jsonb_typeof(r) IS DISTINCT FROM 'array' THEN RETURN false; END IF;
            IF jsonb_array_length(r)<>2
               OR jsonb_typeof(r->0) IS DISTINCT FROM 'string'
               OR jsonb_typeof(r->1) IS DISTINCT FROM 'string'
               OR NOT (detailed_allowed ? (r->>0))
               OR (r->>1) NOT IN ('INFORMATIONAL',detailed_allowed->>(r->>0)) THEN
                RETURN false;
            END IF;
        END LOOP;
        IF (SELECT array_agg(value->>0 ORDER BY ordinality) FROM
               jsonb_array_elements(treatment->'fields') WITH ORDINALITY)
            IS DISTINCT FROM
               (SELECT array_agg(key ORDER BY key COLLATE "C") FROM jsonb_each(detailed_allowed)) THEN
            RETURN false;
        END IF;
        SELECT jsonb_object_agg(value->>0,value->>1) INTO rules FROM jsonb_array_elements(treatment->'fields');
        IF NOT EXISTS (SELECT 1 FROM jsonb_each_text(rules) WHERE value='INCOME')
           OR (rules->>'housing.mortgage_balance'='LIABILITY' AND rules->>'housing.market_value'<>'ASSET')
           OR (rules->>'housing.equity_loan_balance'='LIABILITY' AND rules->>'housing.market_value'<>'ASSET')
           OR (rules->>'properties.mortgage_balance'='LIABILITY' AND rules->>'properties.market_value'<>'ASSET')
           OR (rules->>'properties.equity_loan_balance'='LIABILITY' AND rules->>'properties.market_value'<>'ASSET')
           OR (rules->>'vehicles.loan_balance'='LIABILITY' AND rules->>'vehicles.market_value'<>'ASSET') THEN
            RETURN false;
        END IF;
        p := (p - 'detailed_treatment' - 'detailed_treatment_sha256') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v2','calculation_version','synthetic-arithmetic-v2');
    END IF;
    -- V2 authorizes only explicit, verified per-student amounts. Normalize its
    -- declared envelope to reuse every existing V1 policy-value check below.
    IF p->>'schema' = 'synthetic-submitted-aid-policy-v2' THEN
        IF p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v2'
           OR p->'household_costs' IS DISTINCT FROM
              '{"discount_mode":"VERIFIED_PER_STUDENT_AMOUNTS"}'::jsonb THEN
            RETURN false;
        END IF;
        p := (p - 'household_costs') || jsonb_build_object(
            'schema','synthetic-submitted-aid-policy-v1','calculation_version','synthetic-arithmetic-v1');
    END IF;
    IF NOT jireh_sub_aid_keys(p,ARRAY['schema','currency','calculation_version','financial','need','bucket_rules',
        'limits','stacking','unresolved_evidence','budget_source','context_max_age_seconds',
        'assessment_max_age_seconds','adjustments','permissions'])
       OR p->>'schema' IS DISTINCT FROM 'synthetic-submitted-aid-policy-v1' OR p->>'currency' IS DISTINCT FROM 'USD'
       OR p->>'calculation_version' IS DISTINCT FROM 'synthetic-arithmetic-v1'
       OR p->>'unresolved_evidence' IS DISTINCT FROM 'WITHHOLD_ALL' OR p->>'budget_source' IS DISTINCT FROM 'PINNED_PLAN_ANNUAL_AID_BUDGET'
       OR NOT jireh_sub_aid_keys(p->'financial',ARRAY['reporting_year','balance_date','min_cents','max_cents','categories'])
       OR NOT jireh_sub_aid_keys(p->'financial'->'categories',ARRAY['income','assets','liabilities','expenses'])
       OR NOT jireh_sub_aid_keys(p->'need',ARRAY['dataset_version','dataset_year','dataset_sha256','crosswalk_sha256',
           'income_contribution_bps','asset_contribution_bps','rounding'])
       OR NOT jireh_sub_aid_keys(p->'bucket_rules',ARRAY['need','mission','marketing','merit','hardship'])
       OR NOT jireh_sub_aid_keys(p->'limits',ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
           'student_award_cap_cents','household_award_cap_cents'])
       OR NOT jireh_sub_aid_keys(p->'stacking',ARRAY['cost_basis','mode','allow_above_recommendation'])
       OR NOT jireh_sub_aid_keys(p->'adjustments',ARRAY['allow_zero_release_from_historical_assessment'])
       OR p->'permissions' IS DISTINCT FROM '{"configure":"configure_synthetic_aid_policy", "assess":"assess_synthetic_submitted_aid", "decide":"decide_synthetic_student_aid"}'::jsonb THEN
        RETURN false;
    END IF;
    IF jireh_sub_aid_cents(p->'financial'->'reporting_year') NOT BETWEEN 1 AND 9999
       OR jireh_sub_aid_cents(p->'need'->'dataset_year') NOT BETWEEN 1 AND 9999
       OR jsonb_typeof(p->'financial'->'balance_date') IS DISTINCT FROM 'string'
       OR (p->'financial'->>'balance_date') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
       OR EXTRACT(YEAR FROM (p->'financial'->>'balance_date')::date) <> (p->'financial'->>'reporting_year')::integer
       OR jireh_sub_aid_cents(p->'financial'->'min_cents')>jireh_sub_aid_cents(p->'financial'->'max_cents')
       OR jsonb_typeof(p->'need'->'dataset_version') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'dataset_sha256') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'need'->'crosswalk_sha256') IS DISTINCT FROM 'string'
       OR p->'need'->>'dataset_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR p->'need'->>'dataset_sha256' !~ '^[0-9a-f]{64}$' OR p->'need'->>'crosswalk_sha256' !~ '^[0-9a-f]{64}$'
       OR jireh_sub_aid_cents(p->'need'->'income_contribution_bps')>10000
       OR jireh_sub_aid_cents(p->'need'->'asset_contribution_bps')>10000
       OR jsonb_typeof(p->'need'->'rounding') IS DISTINCT FROM 'string'
       OR p->'need'->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
       OR jsonb_typeof(p->'stacking'->'cost_basis') IS DISTINCT FROM 'string'
       OR jsonb_typeof(p->'stacking'->'mode') IS DISTINCT FROM 'string'
       OR p->'stacking'->>'cost_basis' NOT IN ('NET_TUITION','NET_TUITION_AND_REQUIRED_FEES')
       OR p->'stacking'->>'mode' NOT IN ('SUM_WITHIN_COST','SINGLE_NONZERO_BUCKET')
       OR jsonb_typeof(p->'stacking'->'allow_above_recommendation') IS DISTINCT FROM 'boolean'
       OR jsonb_typeof(p->'adjustments'->'allow_zero_release_from_historical_assessment') IS DISTINCT FROM 'boolean'
       OR jireh_sub_aid_cents(p->'context_max_age_seconds') NOT BETWEEN 1 AND 2147483647
       OR jireh_sub_aid_cents(p->'assessment_max_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
    FOREACH k IN ARRAY ARRAY['income','assets','liabilities','expenses'] LOOP
        r := p->'financial'->'categories'->k;
        IF jsonb_typeof(r) IS DISTINCT FROM 'array' OR jsonb_array_length(r)=0
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(r) x WHERE jsonb_typeof(x)<>'string'
               OR btrim(x#>>'{}',chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||chr(28)||chr(29)||chr(30)||chr(31)
                   ||chr(32)||chr(133)||chr(160)||chr(5760)||chr(8192)||chr(8193)||chr(8194)||chr(8195)
                   ||chr(8196)||chr(8197)||chr(8198)||chr(8199)||chr(8200)||chr(8201)||chr(8202)
                   ||chr(8232)||chr(8233)||chr(8239)||chr(8287)||chr(12288))='')
           OR (SELECT COUNT(DISTINCT x) FROM jsonb_array_elements(r) x)<>jsonb_array_length(r) THEN RETURN false; END IF;
    END LOOP;
    FOREACH k IN ARRAY ARRAY['student_review_ceiling_cents','household_review_ceiling_cents',
                             'student_award_cap_cents','household_award_cap_cents'] LOOP
        PERFORM jireh_sub_aid_cents(p->'limits'->k);
    END LOOP;
    FOREACH code IN ARRAY ARRAY['need','mission','marketing','merit','hardship'] LOOP
        r := p->'bucket_rules'->code;
        IF NOT jireh_sub_aid_keys(r,ARRAY['criterion_version','basis_source','numerator','denominator','rounding',
            'maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents','maximum_evidence_age_seconds'])
           OR jsonb_typeof(r->'criterion_version') IS DISTINCT FROM 'string'
           OR r->>'criterion_version' !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
           OR r->>'basis_source' IS DISTINCT FROM (CASE WHEN code='need' THEN 'DERIVED_REGIONAL_NEED_ALLOCATION' ELSE 'VERIFIED_FIXTURE_AMOUNT' END)
           OR jireh_sub_aid_cents(r->'denominator') NOT BETWEEN 1 AND 1000000
           OR jireh_sub_aid_cents(r->'numerator')>jireh_sub_aid_cents(r->'denominator')
           OR jsonb_typeof(r->'rounding') IS DISTINCT FROM 'string'
           OR r->>'rounding' NOT IN ('FLOOR','HALF_UP','CEILING')
           OR jireh_sub_aid_cents(r->'maximum_evidence_age_seconds') NOT BETWEEN 1 AND 2147483647 THEN RETURN false; END IF;
        FOREACH k IN ARRAY ARRAY['maximum_basis_cents','maximum_recommendation_cents','maximum_award_cents'] LOOP
            PERFORM jireh_sub_aid_cents(r->k);
        END LOOP;
    END LOOP;
    RETURN true;
EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN
    RETURN false;
END;
$body$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION jireh_sub_aid_policy_guard() RETURNS trigger AS $body$
DECLARE allocated numeric; budget numeric;
BEGIN
    IF TG_OP<>'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Submitted aid policy history is immutable';
    END IF;
    IF NOT jireh_sub_aid_authority(NEW.created_by_id,NEW.actor_grant_id,NEW.school_id,'configure_synthetic_aid_policy')
       OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.version !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
       OR NEW.created_at>clock_timestamp() OR NEW.updated_at<NEW.created_at
       OR EXISTS (SELECT 1 FROM financial_aid_syntheticaidpolicyrevision
          WHERE school_id=NEW.school_id AND academic_year_id=NEW.academic_year_id AND created_at>NEW.created_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Scoped policy configuration authority required';
    END IF;
    IF NOT jireh_sub_aid_audited(NEW.school_id,NEW.academic_year_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Audit each allocation before changing its school policy';
    END IF;
    PERFORM 1 FROM schools_academicyear y JOIN financial_aid_fictionalschoolplanrevision p
        ON p.academic_year_id=y.id AND p.school_id=y.school_id
        WHERE y.id=NEW.academic_year_id AND y.school_id=NEW.school_id AND p.id=NEW.plan_id
          AND p.created_at<=NEW.created_at FOR UPDATE OF y;
    IF NOT FOUND OR NEW.revision<>(SELECT COALESCE(MAX(revision),0)+1
        FROM financial_aid_syntheticaidpolicyrevision WHERE school_id=NEW.school_id AND academic_year_id=NEW.academic_year_id)
       OR NOT jireh_sub_aid_policy_valid(NEW.policy_payload)
       OR (NEW.policy_payload->>'schema'='synthetic-submitted-aid-policy-v3' AND
           (NEW.policy_payload->'detailed_treatment'->>'school_id' IS DISTINCT FROM NEW.school_id::text
            OR NEW.policy_payload->'detailed_treatment'->>'academic_year_id' IS DISTINCT FROM NEW.academic_year_id::text))
       OR NEW.policy_sha256 IS DISTINCT FROM encode(sha256(convert_to(jireh_sub_aid_canonical(NEW.policy_payload),'UTF8')),'hex') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Exact scoped policy version and complete rules required';
    END IF;
    SELECT COALESCE(SUM(amount_cents),0) INTO allocated FROM jireh_sub_aid_latest(NEW.school_id,NEW.academic_year_id);
    SELECT jireh_sub_aid_cents(plan_payload->'annual_aid_budget_cents') INTO budget
        FROM financial_aid_fictionalschoolplanrevision WHERE id=NEW.plan_id;
    IF allocated>budget THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Policy budget cannot strand existing commitments';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION jireh_sub_assessment_result_valid(result jsonb, policy jsonb, plan jsonb, selections jsonb)
RETURNS boolean AS $body$
DECLARE s jsonb; b jsonb; current_bucket text; k text; total numeric:=0; student_total numeric;
    all_ready boolean:=true; student_ready boolean; tuition_total numeric:=0; discount_total numeric:=0;
    least_tuition numeric; expected_discount numeric; costs numeric; selected_count integer; explicit_costs boolean;
BEGIN
    IF policy->>'schema' = 'synthetic-submitted-aid-policy-v3' THEN RETURN false; END IF;
    IF NOT jireh_sub_aid_policy_valid(policy) THEN RETURN false; END IF;
    explicit_costs := policy->>'schema' = 'synthetic-submitted-aid-policy-v2';
    IF NOT jireh_sub_aid_keys(result,ARRAY['schema','source_version','policy_sha256','plan_id','school_budget_cents',
        'ready','students','household_recommendation_cents'])
       OR result->>'schema' IS DISTINCT FROM (CASE WHEN explicit_costs
           THEN 'synthetic-submitted-assessment-v2' ELSE 'synthetic-submitted-assessment-v1' END)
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


def install_guards(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(FORWARD_GUARD)


def restore_previous_guards(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE financial_aid_syntheticaidpolicyrevision IN SHARE ROW EXCLUSIVE MODE")
    rows = apps.get_model("financial_aid", "SyntheticAidPolicyRevision").objects.using(schema_editor.connection.alias)
    if rows.filter(policy_payload__schema="synthetic-submitted-aid-policy-v3").exists():
        raise IrreversibleError("Retain detailed policy history; restore the matching encrypted backup in isolation.")
    if schema_editor.connection.vendor != "postgresql":
        return
    v2 = import_module("jireh.financial_aid.migrations.0024_explicit_household_costs").FORWARD_GUARD
    v1 = import_module("jireh.financial_aid.migrations.0023_synthetic_submitted_aid").GUARD
    for name, source in (
        ("jireh_sub_aid_policy_valid", v2),
        ("jireh_sub_aid_policy_guard", v1),
        ("jireh_sub_assessment_result_valid", v2),
    ):
        statements = re.findall(r"CREATE (?:OR REPLACE )?FUNCTION " + name +
                                r"\([^)]*\)\s*RETURNS\b.*?\$body\$ LANGUAGE plpgsql;", source, re.S)
        if len(statements) != 1:
            raise RuntimeError("Previous submitted-aid validator source is unavailable.")
        schema_editor.execute(statements[0].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0024_explicit_household_costs")]
    operations = [migrations.RunPython(install_guards, restore_previous_guards)]
