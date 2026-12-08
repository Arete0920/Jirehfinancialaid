"""Independent encrypted fictional tax pack and exact document admission."""
import uuid

from django.db import migrations, models
from django.db.models import Q


GUARDS = """
CREATE FUNCTION public.jireh_tax_pack_admission_guard() RETURNS trigger AS $body$
DECLARE v_school uuid;
BEGIN
    IF TG_OP='DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax pack history is immutable';
    END IF;
    SELECT school_id INTO v_school FROM public.schools_syntheticfinancialscopeadmission WHERE id=NEW.scope_id;
    PERFORM 1 FROM public.schools_school WHERE id=v_school FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax pack admission unavailable';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.revoked_at IS NOT NULL OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.pack_sha256 !~ '^[0-9a-f]{64}$' OR octet_length(NEW.pack_ciphertext) NOT BETWEEN 29 AND 262172
           OR pg_catalog.jsonb_typeof(NEW.inventory) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax pack admission unavailable';
        END IF;
        IF (SELECT count(*) FROM pg_catalog.jsonb_object_keys(NEW.inventory)) NOT BETWEEN 1 AND 16
           OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(NEW.inventory) AS e(key,value)
                      WHERE e.key !~ '^[0-9a-f]{64}$' OR pg_catalog.jsonb_typeof(e.value)<>'number'
                         OR e.value::text !~ '^[1-9][0-9]{0,3}$'
                         OR e.value NOT BETWEEN '1'::jsonb AND '4096'::jsonb)
           OR NOT EXISTS (
                SELECT 1 FROM public.schools_syntheticfinancialscopeadmission admission
                JOIN public.financial_aid_aidapplication a ON a.school_id=admission.school_id
                    AND a.household_id=admission.household_id AND a.academic_year_id=admission.academic_year_id
                JOIN public.schools_school s ON s.id=admission.school_id AND s.is_active
                JOIN public.schools_household h ON h.id=admission.household_id AND h.school_id=s.id AND h.is_active
                JOIN public.schools_academicyear y ON y.id=admission.academic_year_id AND y.school_id=s.id
                WHERE admission.id=NEW.scope_id AND admission.revoked_at IS NULL
                    AND a.id=NEW.application_id AND a.status='DRAFT'
           ) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax pack admission unavailable';
        END IF;
    ELSIF ROW(NEW.id,NEW.created_at,NEW.scope_id,NEW.application_id,NEW.pack_sha256,NEW.pack_ciphertext,NEW.inventory)
        IS DISTINCT FROM ROW(OLD.id,OLD.created_at,OLD.scope_id,OLD.application_id,OLD.pack_sha256,OLD.pack_ciphertext,OLD.inventory)
        OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax pack history is immutable';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;

CREATE FUNCTION public.jireh_durable_tax_document_guard() RETURNS trigger AS $body$
BEGIN
    IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
       AND NEW.category='FICTIONAL_TAX_WAGE' THEN
        PERFORM 1 FROM public.schools_school WHERE id=NEW.school_id AND is_active FOR UPDATE;
        IF NOT FOUND OR NEW.detected_media_type IS DISTINCT FROM 'application/pdf'
           OR NOT EXISTS (
                SELECT 1 FROM public.financial_aid_synthetictaxpackadmission t
                JOIN public.schools_syntheticfinancialscopeadmission admission ON admission.id=t.scope_id
                JOIN public.financial_aid_aidapplication a ON a.id=t.application_id
                    AND a.school_id=admission.school_id AND a.household_id=admission.household_id
                    AND a.academic_year_id=admission.academic_year_id AND a.status='DRAFT'
                JOIN public.schools_household h ON h.id=admission.household_id AND h.is_active
                    AND h.school_id=admission.school_id
                JOIN public.schools_academicyear y ON y.id=admission.academic_year_id AND y.school_id=admission.school_id
                WHERE t.application_id=NEW.application_id AND admission.school_id=NEW.school_id
                    AND admission.household_id=NEW.household_id AND admission.revoked_at IS NULL
                    AND t.revoked_at IS NULL AND t.inventory->NEW.sha256=pg_catalog.to_jsonb(NEW.byte_count)
           ) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Tax document admission unavailable';
        END IF;
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;
"""
_BINDINGS = (
    ("financial_aid_synthetictaxpackadmission", "jireh_tax_pack_admission_guard", "INSERT OR UPDATE OR DELETE"),
    ("financial_aid_financialdocument", "jireh_durable_tax_document_guard", "INSERT"),
)


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(GUARDS)
        for table, routine, event in _BINDINGS:
            schema_editor.execute(f"REVOKE ALL ON FUNCTION public.{routine}() FROM PUBLIC")
            schema_editor.execute(f"CREATE TRIGGER {routine} BEFORE {event} ON public.{table} "
                                  f"FOR EACH ROW EXECUTE FUNCTION public.{routine}()")


def remove_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        for table, routine, _ in reversed(_BINDINGS):
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {routine} ON public.{table}")
            schema_editor.execute(f"DROP FUNCTION IF EXISTS public.{routine}()")


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0037_durable_contributor_grant")]
    operations = [
        migrations.CreateModel(
            name="SyntheticTaxPackAdmission",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("scope", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                            to="schools.syntheticfinancialscopeadmission")),
                ("application", models.OneToOneField(on_delete=models.PROTECT, related_name="+",
                                                     to="financial_aid.aidapplication")),
                ("pack_sha256", models.CharField(max_length=64)),
                ("pack_ciphertext", models.BinaryField(max_length=262172, editable=False)),
                ("inventory", models.JSONField()),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
            ],
        ),
        migrations.AddConstraint(
            model_name="synthetictaxpackadmission",
            constraint=models.CheckConstraint(name="jireh_tax_pack_admission_digest",
                condition=Q(pack_sha256__regex=r"^[0-9a-f]{64}$")),
        ),
        migrations.AddConstraint(
            model_name="synthetictaxpackadmission",
            constraint=models.CheckConstraint(name="jireh_tax_pack_admission_revocation",
                condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at"))),
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
