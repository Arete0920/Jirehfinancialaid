"""Admit fresh tax review of the current approved corrected source.

Preserve original-source receipts and their authenticated identities.
No geographic assessment, award, live data or provider authority is added.
"""
from importlib import import_module

from django.db import migrations, models


GUARD = """
CREATE OR REPLACE FUNCTION jireh_tax_wage_review_guard() RETURNS trigger AS $body$
DECLARE
    original RECORD;
    case_app RECORD;
    document_count integer;
    digest_count integer;
    source_documents jsonb;
    source_created timestamptz;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax wage review history is immutable';
    END IF;
    SELECT * INTO original FROM financial_aid_syntheticfinalsubmission WHERE id=NEW.submission_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax wage review scope unavailable';
    END IF;
    SELECT * INTO case_app FROM financial_aid_aidapplication WHERE id=original.application_id;
    IF NOT FOUND OR NOT jireh_sub_aid_authority(NEW.reviewer_id,NEW.reviewer_grant_id,
        case_app.school_id,'assess_synthetic_submitted_aid') THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax wage review authority required';
    END IF;
    PERFORM 1 FROM schools_academicyear WHERE id=case_app.academic_year_id
        AND school_id=case_app.school_id FOR UPDATE;
    IF NOT FOUND OR NEW.source_version<1 OR NEW.tax_year<>2025
        OR jireh_amendment_scope(NEW.submission_id,true)<>NEW.source_version
        OR NEW.reviewer_id=original.actor_user_id
        OR EXISTS (SELECT 1 FROM schools_householdaccess WHERE household_id=case_app.household_id
            AND user_id=NEW.reviewer_id AND is_active)
        OR EXISTS (SELECT 1 FROM schools_fictionalcontributorexception m WHERE m.application_id=case_app.id
            AND NOT EXISTS (SELECT 1 FROM schools_fictionalcontributordecision WHERE marker_id=m.id))
        OR EXISTS (SELECT 1 FROM financial_aid_syntheticcontributorevidence WHERE application_id=case_app.id)
        OR NOT EXISTS (SELECT 1 FROM financial_aid_syntheticaidpolicyrevision p WHERE p.id=NEW.policy_id
            AND p.school_id=case_app.school_id AND p.academic_year_id=case_app.academic_year_id
            AND p.plan_id=original.plan_id AND p.id=(SELECT id FROM financial_aid_syntheticaidpolicyrevision
                WHERE school_id=case_app.school_id AND academic_year_id=case_app.academic_year_id
                ORDER BY revision DESC LIMIT 1))
        OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid
        OR NEW.confirmation_digest !~ '^[0-9a-f]{64}$'
        OR NEW.reviewed_at<original.created_at OR NEW.reviewed_at>NEW.created_at
        OR NEW.created_at>clock_timestamp() OR NEW.updated_at<NEW.created_at
        OR octet_length(NEW.review_ciphertext) NOT BETWEEN 29 AND 32796
    THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax wage review evidence scope mismatch';
    END IF;
    source_documents := original.document_ids;
    source_created := original.created_at;
    IF NEW.source_version>1 THEN
        SELECT p.document_ids,d.created_at INTO source_documents,source_created
        FROM financial_aid_syntheticamendmentdecision d
        JOIN financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
        JOIN financial_aid_syntheticamendmentproposal p ON p.id=r.proposal_id
        WHERE d.submission_id=original.id AND d.outcome='APPROVED'
            AND d.applied_version=NEW.source_version AND r.submission_id=original.id
            AND r.purpose='CORRECTION_REQUEST' AND r.withdrawn_at IS NULL
            AND r.actor_user_id<>NEW.reviewer_id AND p.submission_id=original.id
            AND p.base_version=NEW.source_version-1 AND r.base_version=p.base_version
            AND r.collection_id=p.collection_id AND r.review_digest=p.review_digest
            AND p.document_ids=original.document_ids AND p.selection_ids=original.selection_ids;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Current approved tax review source required';
        END IF;
    END IF;
    IF NEW.reviewed_at<source_created THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Fresh tax review required';
    END IF;
    SELECT count(*),count(DISTINCT sha256) INTO document_count,digest_count
        FROM financial_aid_financialdocument WHERE application_id=case_app.id
            AND school_id=case_app.school_id AND household_id=case_app.household_id
            AND category='FICTIONAL_TAX_WAGE' AND state='ACTIVE' AND detected_media_type='application/pdf'
            AND source_documents ? id::text;
    IF document_count NOT BETWEEN 2 AND 16 OR document_count<>digest_count THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Frozen fictional tax wage documents required';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER
SET search_path TO pg_catalog, public, pg_temp;
REVOKE ALL ON FUNCTION jireh_tax_wage_review_guard() FROM PUBLIC;
"""


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(GUARD)


def remove_guard(apps, schema_editor):
    review = apps.get_model("financial_aid", "SyntheticTaxWageReview")
    if review.objects.using(schema_editor.connection.alias).filter(source_version__gt=1).exists():
        raise RuntimeError("Retain corrected tax wage review history before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        previous = import_module("jireh.financial_aid.migrations.0033_synthetic_tax_wage_review")
        original = previous.GUARD.split("$body$")[1]
        schema_editor.execute(
            "CREATE OR REPLACE FUNCTION jireh_tax_wage_review_guard() RETURNS trigger AS $body$"
            + original + "$body$ LANGUAGE plpgsql SECURITY INVOKER "
            "SET search_path TO pg_catalog, public, pg_temp;"
        )
        schema_editor.execute("REVOKE ALL ON FUNCTION jireh_tax_wage_review_guard() FROM PUBLIC")


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0034_private_contributor_reconciliation")]
    operations = [
        migrations.RemoveConstraint(model_name="synthetictaxwagereview",
                                    name="jireh_tax_wage_review_source"),
        migrations.AddConstraint(
            model_name="synthetictaxwagereview",
            constraint=models.CheckConstraint(
                condition=models.Q(source_version__gte=1, tax_year=2025),
                name="jireh_tax_wage_review_source",
            ),
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
