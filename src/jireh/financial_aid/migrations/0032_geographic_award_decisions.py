"""Enable the existing audited award guard for direct fictional V4 assessments.

Historical zero releases remain governed by their original policy. Restricted
transition routines and commercial configuration remain unmodified.
"""
from importlib import import_module

from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError


POLICY = "synthetic-submitted-aid-policy-v4"
RUNTIME_EXTENSION = """
    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' AND (
        current_user <> session_user
        OR assessment.result_payload->>'schema' IS DISTINCT FROM 'synthetic-submitted-assessment-v4'
    ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Direct fictional geographic assessment required';
    END IF;
"""
CURRENT_EVIDENCE_EXTENSION = """
    IF policy.policy_payload->>'schema' = 'synthetic-submitted-aid-policy-v4' AND NOT release THEN
        IF NOT EXISTS (
            SELECT 1 FROM financial_aid_syntheticresidencereview r
            WHERE r.submission_id=f.id AND r.source_version=assessment.source_version
              AND r.amendment_id IS NOT DISTINCT FROM assessment.source_decision_id
              AND r.created_at<=assessment.assessed_at
              AND r.effective_on<=(assessment.assessed_at AT TIME ZONE 'UTC')::date
              AND r.reviewer_id<>f.actor_user_id
              AND NOT EXISTS (SELECT 1 FROM schools_householdaccess h
                  WHERE h.household_id=a.household_id AND h.user_id=r.reviewer_id AND h.is_active)
              AND jireh_sub_aid_authority(r.reviewer_id,r.reviewer_grant_id,a.school_id,
                                         'assess_synthetic_submitted_aid')
        )
        OR EXISTS (
            SELECT 1 FROM schools_fictionalcontributorexception m
            WHERE m.application_id=a.id AND NOT EXISTS (
                SELECT 1 FROM schools_fictionalcontributordecision d WHERE d.marker_id=m.id)
        )
        OR EXISTS (SELECT 1 FROM financial_aid_syntheticcontributorevidence c WHERE c.application_id=a.id)
        THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Current geographic residence and contributor authority required';
        END IF;
    END IF;
"""


def _previous():
    persistence = import_module("jireh.financial_aid.migrations.0031_geographic_assessment_records")
    geographic, _, _, decision = persistence._sources()
    return persistence, geographic, decision


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    _, geographic, decision = _previous()
    anchor = "    SELECT * INTO head FROM financial_aid_syntheticaidpolicyrevision"
    decision = geographic.extend(decision, anchor, RUNTIME_EXTENSION + anchor)
    anchor = "    IF NOT release AND (\n        assessment.source_version<>current_version"
    decision = geographic.extend(decision, anchor, CURRENT_EVIDENCE_EXTENSION + anchor)
    schema_editor.execute(decision)


def restore_guard(apps, schema_editor):
    postgres = schema_editor.connection.vendor == "postgresql"
    if postgres:
        schema_editor.execute("LOCK TABLE financial_aid_syntheticstudentaiddecision IN SHARE ROW EXCLUSIVE MODE")
    rows = apps.get_model("financial_aid", "SyntheticStudentAidDecision").objects.using(schema_editor.connection.alias)
    if rows.filter(assessment__policy__policy_payload__schema=POLICY).exists():
        raise IrreversibleError("Retain geographic award history before rolling back the application.")
    if postgres:
        persistence, geographic, decision = _previous()
        anchor = "    SELECT * INTO head FROM financial_aid_syntheticaidpolicyrevision"
        schema_editor.execute(geographic.extend(decision, anchor, persistence.DECISION_EXTENSION + anchor))


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0031_geographic_assessment_records")]
    operations = [migrations.RunPython(install_guard, restore_guard)]
