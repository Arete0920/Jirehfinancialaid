"""Migration-owned admission for exact fictional geographic assessment inputs."""
import django.db.models.deletion
import uuid
from django.db import migrations, models


TABLE = "financial_aid_syntheticgeographicassessmentadmission"
GUARD = "jireh_geographic_assessment_admission_guard"
SQL = """
CREATE FUNCTION public.jireh_geographic_assessment_admission_guard() RETURNS trigger AS $body$
DECLARE v_school uuid; v_version integer;
BEGIN
    IF TG_OP='DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic assessment admission history is immutable';
    END IF;
    SELECT a.school_id INTO v_school
        FROM public.financial_aid_syntheticfinalsubmission f
        JOIN public.financial_aid_aidapplication a ON a.id=f.application_id
        WHERE f.id=NEW.submission_id;
    PERFORM 1 FROM public.schools_school WHERE id=v_school FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic assessment admission scope unavailable';
    END IF;
    IF TG_OP='UPDATE' THEN
        IF (pg_catalog.to_jsonb(NEW)-'revoked_at'-'updated_at')
                IS DISTINCT FROM (pg_catalog.to_jsonb(OLD)-'revoked_at'-'updated_at')
           OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
           OR (NEW.revoked_at IS NOT NULL AND NOT pg_catalog.isfinite(NEW.revoked_at)) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic assessment admission history is immutable';
        END IF;
        RETURN NEW;
    END IF;
    v_version:=public.jireh_amendment_scope(NEW.submission_id,true);
    IF NEW.source_version IS DISTINCT FROM v_version OR NEW.revoked_at IS NOT NULL
       OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.fixture_id='00000000-0000-0000-0000-000000000000'::uuid
       OR NOT pg_catalog.isfinite(NEW.expires_at) OR NEW.expires_at<=pg_catalog.clock_timestamp()
       OR pg_catalog.octet_length(NEW.fixture_ciphertext) NOT BETWEEN 29 AND 262172
       OR NOT EXISTS (
           SELECT 1 FROM public.financial_aid_syntheticfinalsubmission f
           JOIN public.financial_aid_aidapplication a ON a.id=f.application_id
           JOIN public.schools_syntheticfinancialscopeadmission scope ON scope.id=NEW.scope_id
                AND scope.school_id=a.school_id AND scope.household_id=a.household_id
                AND scope.academic_year_id=a.academic_year_id AND scope.revoked_at IS NULL
           JOIN public.financial_aid_syntheticaidpolicyrevision p ON p.id=NEW.policy_id
                AND p.school_id=a.school_id AND p.academic_year_id=a.academic_year_id
                AND p.revision=NEW.policy_revision AND p.plan_id=NEW.plan_id
           WHERE f.id=NEW.submission_id AND f.plan_id=NEW.plan_id
               AND p.policy_payload->>'schema'='synthetic-submitted-aid-policy-v4'
               AND p.policy_payload->'geographic'->'terms'->>'version'='fictional-geographic-reference-tax-2025-line22-v1'
               AND p.revision=(SELECT max(revision) FROM public.financial_aid_syntheticaidpolicyrevision
                               WHERE school_id=a.school_id AND academic_year_id=a.academic_year_id)
       ) OR (v_version>1 AND NOT EXISTS (
           SELECT 1 FROM public.financial_aid_syntheticamendmentdecision d
           JOIN public.financial_aid_syntheticamendmentreceipt r ON r.id=d.request_id
           WHERE d.id=NEW.source_decision_id AND d.submission_id=NEW.submission_id
               AND d.applied_version=v_version AND d.outcome='APPROVED' AND r.purpose='CORRECTION_REQUEST'
       )) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Geographic assessment admission scope unavailable';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;
"""


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(SQL)
        schema_editor.execute(f"REVOKE ALL ON FUNCTION public.{GUARD}() FROM PUBLIC")
        schema_editor.execute(f"CREATE TRIGGER {GUARD} BEFORE INSERT OR UPDATE OR DELETE ON public.{TABLE} "
                              f"FOR EACH ROW EXECUTE FUNCTION public.{GUARD}()")


def remove_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE")
    admission = apps.get_model("financial_aid", "SyntheticGeographicAssessmentAdmission")
    if admission.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Retain durable geographic assessment admission history before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP TRIGGER {GUARD} ON public.{TABLE}")
        schema_editor.execute(f"DROP FUNCTION public.{GUARD}()")


class Migration(migrations.Migration):

    dependencies = [
        ('financial_aid', '0038_durable_tax_pack'),
        ('schools', '0032_synthetic_financial_scope_admission'),
    ]

    operations = [
        migrations.CreateModel(
            name='SyntheticGeographicAssessmentAdmission',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('scope', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='schools.syntheticfinancialscopeadmission')),
                ('submission', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='financial_aid.syntheticfinalsubmission')),
                ('source_version', models.PositiveIntegerField()),
                ('source_decision', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='financial_aid.syntheticamendmentdecision')),
                ('policy', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='financial_aid.syntheticaidpolicyrevision')),
                ('policy_revision', models.PositiveIntegerField()),
                ('plan', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='financial_aid.fictionalschoolplanrevision')),
                ('fixture_id', models.UUIDField()),
                ('fixture_revision', models.PositiveIntegerField()),
                ('fixture_sha256', models.CharField(max_length=64)),
                ('result_sha256', models.CharField(max_length=64)),
                ('fixture_ciphertext', models.BinaryField(max_length=262172)),
                ('expires_at', models.DateTimeField()),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("submission", "fixture_id", "fixture_revision"),
                                        name="jireh_geographic_admission_fixture"),
                models.CheckConstraint(condition=models.Q(source_version=1, source_decision__isnull=True)
                                       | models.Q(source_version__gt=1, source_decision__isnull=False),
                                       name="jireh_geographic_admission_source"),
                models.CheckConstraint(condition=models.Q(fixture_revision__gt=0, policy_revision__gt=0,
                                                           fixture_sha256__regex=r"^[0-9a-f]{64}$",
                                                           result_sha256__regex=r"^[0-9a-f]{64}$"),
                                       name="jireh_geographic_admission_metadata"),
                models.CheckConstraint(condition=models.Q(revoked_at__isnull=True)
                                       | models.Q(revoked_at__gte=models.F("created_at")),
                                       name="jireh_geographic_admission_revocation"),
            ]},
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
