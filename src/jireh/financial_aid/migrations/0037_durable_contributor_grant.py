"""Migration-owned exact synthetic contributor authorization receipts."""
import uuid

from django.conf import settings
from django.db import migrations, models
from django.db.models import Q


GUARD = """
CREATE FUNCTION public.jireh_durable_contributor_grant_guard() RETURNS trigger AS $body$
DECLARE v_school uuid; v_household uuid; v_year uuid; v_expiry text; v_binding text;
BEGIN
    IF TG_OP='DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Contributor grant history is immutable';
    END IF;
    SELECT school_id,household_id,academic_year_id INTO v_school,v_household,v_year
      FROM public.schools_syntheticfinancialscopeadmission WHERE id=NEW.scope_id;
    PERFORM 1 FROM public.schools_school WHERE id=v_school FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Contributor grant scope unavailable';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.revoked_at IS NOT NULL OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.member_id='00000000-0000-0000-0000-000000000000'::uuid
           OR NEW.questionnaire_revision<1 OR NOT pg_catalog.isfinite(NEW.expires_at)
           OR NEW.expires_at<=pg_catalog.clock_timestamp()
           OR NOT EXISTS (
                SELECT 1 FROM public.schools_syntheticfinancialscopeadmission admission
                JOIN public.financial_aid_aidapplication a ON a.school_id=admission.school_id
                    AND a.household_id=admission.household_id AND a.academic_year_id=admission.academic_year_id
                JOIN public.schools_school s ON s.id=admission.school_id AND s.is_active
                JOIN public.schools_household h ON h.id=admission.household_id AND h.school_id=s.id AND h.is_active
                JOIN public.schools_academicyear y ON y.id=admission.academic_year_id AND y.school_id=s.id
                JOIN public.financial_aid_syntheticquestionnairedraft q ON q.application_id=a.id
                JOIN public.auth_user u ON u.id=NEW.user_id AND u.is_active
                    AND NOT u.is_staff AND NOT u.is_superuser
                WHERE admission.id=NEW.scope_id AND admission.revoked_at IS NULL
                    AND a.id=NEW.application_id AND a.status='DRAFT' AND q.revision=NEW.questionnaire_revision
                    AND NOT EXISTS (SELECT 1 FROM public.auth_user_groups g WHERE g.user_id=u.id)
                    AND NOT EXISTS (SELECT 1 FROM public.auth_user_user_permissions p WHERE p.user_id=u.id)
                    AND NOT EXISTS (SELECT 1 FROM public.schools_schoolstaffaccess g
                                    WHERE g.user_id=u.id AND g.is_active)
                    AND NOT EXISTS (SELECT 1 FROM public.schools_householdaccess g
                                    WHERE g.user_id=u.id AND g.household_id=h.id AND g.is_active)
           ) OR EXISTS (
                SELECT 1 FROM public.financial_aid_syntheticcontributorgrant g
                WHERE g.application_id=NEW.application_id
                    AND ((g.member_id=NEW.member_id AND g.user_id<>NEW.user_id)
                         OR (g.user_id=NEW.user_id AND g.member_id<>NEW.member_id))
           ) THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Contributor grant scope unavailable';
        END IF;
        v_expiry:=pg_catalog.to_char(NEW.expires_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')
            || CASE WHEN pg_catalog.mod(extract(microseconds FROM NEW.expires_at)::bigint, 1000000)=0
                    THEN '' ELSE '.'||pg_catalog.to_char(NEW.expires_at AT TIME ZONE 'UTC','US') END || '+00:00';
        v_binding:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            NEW.id::text||'|'||NEW.user_id::text||'|'||v_school::text||'|'||v_household::text||'|'
            ||v_year::text||'|'||NEW.application_id::text||'|'||NEW.member_id::text||'|'
            ||NEW.questionnaire_revision::text||'|'||v_expiry,'UTF8')),'hex');
        IF NEW.binding_sha256 IS DISTINCT FROM v_binding THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Contributor grant binding is invalid';
        END IF;
    ELSIF ROW(NEW.id,NEW.created_at,NEW.scope_id,NEW.application_id,NEW.user_id,NEW.member_id,
              NEW.questionnaire_revision,NEW.expires_at,NEW.binding_sha256)
        IS DISTINCT FROM ROW(OLD.id,OLD.created_at,OLD.scope_id,OLD.application_id,OLD.user_id,OLD.member_id,
                             OLD.questionnaire_revision,OLD.expires_at,OLD.binding_sha256)
        OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Contributor grant history is immutable';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, public, pg_temp;
"""


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(GUARD)
        schema_editor.execute("REVOKE ALL ON FUNCTION public.jireh_durable_contributor_grant_guard() FROM PUBLIC")
        schema_editor.execute("CREATE TRIGGER jireh_durable_contributor_grant_guard "
                              "BEFORE INSERT OR UPDATE OR DELETE ON public.financial_aid_syntheticcontributorgrant "
                              "FOR EACH ROW EXECUTE FUNCTION public.jireh_durable_contributor_grant_guard()")


def remove_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("DROP TRIGGER IF EXISTS jireh_durable_contributor_grant_guard "
                              "ON public.financial_aid_syntheticcontributorgrant")
        schema_editor.execute("DROP FUNCTION IF EXISTS public.jireh_durable_contributor_grant_guard()")


class Migration(migrations.Migration):
    dependencies = [
        ("financial_aid", "0036_supporting_document_admission"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="SyntheticContributorGrant",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("scope", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                            to="schools.syntheticfinancialscopeadmission")),
                ("application", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                                  to="financial_aid.aidapplication")),
                ("user", models.ForeignKey(on_delete=models.PROTECT, related_name="+",
                                           to=settings.AUTH_USER_MODEL)),
                ("member_id", models.UUIDField()),
                ("questionnaire_revision", models.PositiveIntegerField()),
                ("expires_at", models.DateTimeField()),
                ("binding_sha256", models.CharField(max_length=64)),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
            ],
        ),
        # Record each constraint independently in migration state. This keeps
        # the schema transition frozen without importing current model code.
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.UniqueConstraint(
                name="jireh_contributor_grant_member_rev",
                fields=("application", "member_id", "questionnaire_revision"),
            ),
        ),
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.UniqueConstraint(
                name="jireh_contributor_grant_user_rev",
                fields=("application", "user", "questionnaire_revision"),
            ),
        ),
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.CheckConstraint(
                name="jireh_contributor_grant_positive",
                condition=Q(questionnaire_revision__gt=0),
            ),
        ),
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.CheckConstraint(
                name="jireh_contributor_grant_digest",
                condition=Q(binding_sha256__regex=r"^[0-9a-f]{64}$"),
            ),
        ),
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.CheckConstraint(
                name="jireh_contributor_grant_expiry",
                condition=Q(expires_at__gt=models.F("created_at")),
            ),
        ),
        migrations.AddConstraint(
            model_name="syntheticcontributorgrant",
            constraint=models.CheckConstraint(
                name="jireh_contributor_grant_revocation",
                condition=Q(revoked_at__isnull=True) | Q(revoked_at__gte=models.F("created_at")),
            ),
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
