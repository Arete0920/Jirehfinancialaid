"""Migration-owned durable supporting-document admission and restricted insert guard."""
import uuid

from django.db import migrations, models
from django.db.models import F, Q


GUARDS = """
CREATE FUNCTION public.jireh_supporting_document_admission_guard() RETURNS trigger AS $body$
DECLARE v_school uuid;
BEGIN
    IF TG_OP='DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Supporting document admission history is immutable';
    END IF;
    SELECT school_id INTO v_school FROM public.schools_syntheticfinancialscopeadmission WHERE id=NEW.scope_id;
    PERFORM 1 FROM public.schools_school WHERE id=v_school FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Supporting document admission unavailable';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.revoked_at IS NOT NULL
           OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.sha256 !~ '^[0-9a-f]{64}$'
           OR NEW.byte_count<1 OR NEW.byte_count>10485760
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
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Supporting document admission unavailable';
        END IF;
    ELSIF ROW(NEW.id,NEW.created_at,NEW.scope_id,NEW.application_id,NEW.sha256,NEW.byte_count)
        IS DISTINCT FROM ROW(OLD.id,OLD.created_at,OLD.scope_id,OLD.application_id,OLD.sha256,OLD.byte_count)
        OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Supporting document admission history is immutable';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;

CREATE FUNCTION public.jireh_durable_supporting_document_guard() RETURNS trigger AS $body$
BEGIN
    IF pg_catalog.left(SESSION_USER::text,23)='jireh_durable_customer_'
       AND NEW.category='FICTIONAL_SUPPORTING' THEN
        PERFORM 1 FROM public.schools_school WHERE id=NEW.school_id AND is_active FOR UPDATE;
        IF NOT FOUND OR NEW.detected_media_type IS DISTINCT FROM 'application/pdf'
           OR NOT EXISTS (
                SELECT 1 FROM public.financial_aid_syntheticsupportingdocumentadmission d
                JOIN public.schools_syntheticfinancialscopeadmission admission ON admission.id=d.scope_id
                JOIN public.financial_aid_aidapplication a ON a.id=d.application_id
                    AND a.school_id=admission.school_id AND a.household_id=admission.household_id
                    AND a.academic_year_id=admission.academic_year_id AND a.status='DRAFT'
                JOIN public.schools_household h ON h.id=admission.household_id AND h.is_active
                    AND h.school_id=admission.school_id
                JOIN public.schools_academicyear y ON y.id=admission.academic_year_id AND y.school_id=admission.school_id
                WHERE d.application_id=NEW.application_id AND admission.school_id=NEW.school_id
                    AND admission.household_id=NEW.household_id AND admission.revoked_at IS NULL
                    AND d.revoked_at IS NULL AND d.sha256=NEW.sha256 AND d.byte_count=NEW.byte_count
           ) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Supporting document admission unavailable';
        END IF;
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;
"""


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(GUARDS)
        for name in ("jireh_supporting_document_admission_guard", "jireh_durable_supporting_document_guard"):
            cursor.execute("REVOKE ALL ON FUNCTION public." + name + "() FROM PUBLIC")
        cursor.execute("CREATE TRIGGER jireh_supporting_document_admission_guard "
                       "BEFORE INSERT OR UPDATE OR DELETE ON public.financial_aid_syntheticsupportingdocumentadmission "
                       "FOR EACH ROW EXECUTE FUNCTION public.jireh_supporting_document_admission_guard()")
        cursor.execute("CREATE TRIGGER jireh_durable_supporting_document_guard "
                       "BEFORE INSERT ON public.financial_aid_financialdocument "
                       "FOR EACH ROW EXECUTE FUNCTION public.jireh_durable_supporting_document_guard()")


def remove(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for table, name in (("financial_aid_financialdocument", "jireh_durable_supporting_document_guard"),
                            ("financial_aid_syntheticsupportingdocumentadmission", "jireh_supporting_document_admission_guard")):
            cursor.execute("DROP TRIGGER IF EXISTS " + name + " ON public." + table)
            cursor.execute("DROP FUNCTION IF EXISTS public." + name + "()")


class Migration(migrations.Migration):
    dependencies = [
        ("financial_aid", "0035_corrected_tax_review_source"),
        ("schools", "0032_synthetic_financial_scope_admission"),
    ]
    operations = [
        migrations.CreateModel(
            name="SyntheticSupportingDocumentAdmission",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("sha256", models.CharField(max_length=64)),
                ("byte_count", models.PositiveIntegerField()),
                ("revoked_at", models.DateTimeField(null=True, blank=True)),
                ("scope", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                            to="schools.syntheticfinancialscopeadmission")),
                ("application", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                                  to="financial_aid.aidapplication")),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=["application", "sha256"], name="jireh_supporting_doc_admission_unique"),
                models.CheckConstraint(condition=Q(sha256__regex=r"^[0-9a-f]{64}$"),
                                       name="jireh_supporting_doc_admission_digest"),
                models.CheckConstraint(condition=Q(byte_count__gte=1, byte_count__lte=10 * 1024 * 1024),
                                       name="jireh_supporting_doc_admission_size"),
                models.CheckConstraint(condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=F("created_at")),
                                       name="jireh_supporting_doc_admission_revocation"),
            ]},
        ),
        migrations.RunPython(install, remove),
    ]
