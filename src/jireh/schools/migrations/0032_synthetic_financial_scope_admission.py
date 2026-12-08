"""Migration-owned synthetic financial scope receipts; no runtime activation."""
import uuid

from django.db import migrations, models
from django.db.models import F, Q


GUARD = """
CREATE FUNCTION public.jireh_synthetic_financial_scope_guard() RETURNS trigger AS $body$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Financial scope history is immutable';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.revoked_at IS NOT NULL OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.school_id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.household_id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.academic_year_id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.evidence_sha256 !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Invalid financial scope receipt';
        END IF;
        PERFORM 1 FROM public.schools_school s
            JOIN public.schools_household h ON h.school_id=s.id
            JOIN public.schools_academicyear y ON y.school_id=s.id
            WHERE s.id=NEW.school_id AND h.id=NEW.household_id AND y.id=NEW.academic_year_id
                AND s.is_active AND h.is_active
            FOR SHARE OF s,h,y;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Financial scope unavailable';
        END IF;
    ELSIF ROW(NEW.id, NEW.created_at, NEW.school_id, NEW.household_id, NEW.academic_year_id, NEW.evidence_sha256)
       IS DISTINCT FROM ROW(OLD.id, OLD.created_at, OLD.school_id, OLD.household_id,
                            OLD.academic_year_id, OLD.evidence_sha256)
       OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Financial scope history is immutable';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;
"""


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(GUARD)
        cursor.execute("REVOKE ALL ON FUNCTION public.jireh_synthetic_financial_scope_guard() FROM PUBLIC")
        cursor.execute("CREATE TRIGGER jireh_synthetic_financial_scope_guard "
                       "BEFORE INSERT OR UPDATE OR DELETE ON public.schools_syntheticfinancialscopeadmission "
                       "FOR EACH ROW EXECUTE FUNCTION public.jireh_synthetic_financial_scope_guard()")


def remove(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP TRIGGER IF EXISTS jireh_synthetic_financial_scope_guard "
                       "ON public.schools_syntheticfinancialscopeadmission")
        cursor.execute("DROP FUNCTION IF EXISTS public.jireh_synthetic_financial_scope_guard()")


class Migration(migrations.Migration):
    dependencies = [("schools", "0031_restricted_surface_sessions")]

    operations = [
        migrations.CreateModel(
            name="SyntheticFinancialScopeAdmission",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("evidence_sha256", models.CharField(max_length=64)),
                ("revoked_at", models.DateTimeField(null=True, blank=True)),
                ("academic_year", models.ForeignKey(on_delete=models.PROTECT, related_name="+", to="schools.academicyear")),
                ("household", models.ForeignKey(on_delete=models.PROTECT, related_name="+", to="schools.household")),
                ("school", models.ForeignKey(on_delete=models.PROTECT, related_name="+", to="schools.school")),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=["school", "household", "academic_year"],
                                        name="jireh_unique_synthetic_financial_scope"),
                models.CheckConstraint(condition=Q(evidence_sha256__regex=r"^[0-9a-f]{64}$"),
                                       name="jireh_financial_scope_evidence_digest"),
                models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=F("created_at")),
                                       name="jireh_financial_scope_revocation_time"),
            ]},
        ),
        migrations.RunPython(install, remove),
    ]
