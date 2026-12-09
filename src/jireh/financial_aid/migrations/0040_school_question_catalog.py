"""Append-only synthetic school-question catalogs, preserving historical definitions."""
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


TABLE = "financial_aid_syntheticschoolquestionrevision"
GUARD = "jireh_school_question_revision_guard"
SQL = """
CREATE FUNCTION public.jireh_school_question_revision_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
DECLARE item jsonb; option jsonb; v_key text; v_label text; v_option text;
    v_keys text[] := ARRAY[]::text[]; v_options text[]; v_revision integer; v_sha text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question history is immutable';
    END IF;
    PERFORM 1 FROM public.schools_academicyear y JOIN public.schools_school s ON s.id=y.school_id
      WHERE y.id=NEW.academic_year_id AND s.id=NEW.school_id AND s.is_active FOR UPDATE OF y;
    IF NOT FOUND OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid OR NOT EXISTS (
        SELECT 1 FROM public.schools_schoolstaffaccess g JOIN public.auth_user u ON u.id=g.user_id
        WHERE g.id=NEW.actor_grant_id AND g.school_id=NEW.school_id AND u.id=NEW.created_by_id
          AND g.is_active AND g.role='AID_DIRECTOR' AND u.is_active AND NOT u.is_superuser
    ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question scope invalid';
    END IF;
    IF pg_catalog.jsonb_typeof(NEW.catalog_payload) IS DISTINCT FROM 'object'
       OR pg_catalog.octet_length(NEW.catalog_payload::text)>65536
       OR NEW.catalog_payload - 'questions' <> '{}'::jsonb
       OR pg_catalog.jsonb_typeof(NEW.catalog_payload->'questions') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question catalog invalid';
    END IF;
    IF pg_catalog.jsonb_array_length(NEW.catalog_payload->'questions')>32 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question catalog invalid';
    END IF;
    FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(NEW.catalog_payload->'questions') LOOP
        IF pg_catalog.jsonb_typeof(item) IS DISTINCT FROM 'object'
           OR item - ARRAY['question_key','label','answer_type','enum_options'] <> '{}'::jsonb
           OR NOT (item ?& ARRAY['question_key','label','answer_type','enum_options'])
           OR pg_catalog.jsonb_typeof(item->'question_key') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(item->'label') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(item->'answer_type') IS DISTINCT FROM 'string' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question definition invalid';
        END IF;
        v_key:=item->>'question_key'; v_label:=item->>'label';
        IF v_key !~ '^[a-z0-9][a-z0-9_-]{0,79}$' OR v_key ~ '-version$' OR v_key=ANY(v_keys)
           OR pg_catalog.char_length(v_label) NOT BETWEEN 1 AND 120
           OR v_label ~ '^[[:space:]]|[[:space:]]$|[[:cntrl:]]' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question definition invalid';
        END IF;
        v_keys:=pg_catalog.array_append(v_keys,v_key);
        IF item->>'answer_type'='boolean' THEN
            IF item->'enum_options' IS DISTINCT FROM 'null'::jsonb THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question options invalid';
            END IF;
        ELSIF item->>'answer_type'='enum' THEN
            IF pg_catalog.jsonb_typeof(item->'enum_options') IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question options invalid';
            END IF;
            IF pg_catalog.jsonb_array_length(item->'enum_options') NOT BETWEEN 1 AND 16 THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question options invalid';
            END IF;
            v_options:=ARRAY[]::text[];
            FOR option IN SELECT value FROM pg_catalog.jsonb_array_elements(item->'enum_options') LOOP
                IF pg_catalog.jsonb_typeof(option) IS DISTINCT FROM 'string' THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question options invalid';
                END IF;
                v_option:=option#>>'{}';
                IF pg_catalog.char_length(v_option) NOT BETWEEN 1 AND 80 OR v_option=ANY(v_options)
                   OR v_option ~ '^[[:space:]]|[[:space:]]$|[[:cntrl:]]' THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question options invalid';
                END IF;
                v_options:=pg_catalog.array_append(v_options,v_option);
            END LOOP;
        ELSE
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question type invalid';
        END IF;
    END LOOP;
    SELECT COALESCE(MAX(revision),0) INTO v_revision FROM public.financial_aid_syntheticschoolquestionrevision
      WHERE school_id=NEW.school_id AND academic_year_id=NEW.academic_year_id;
    v_sha:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.jireh_sub_aid_canonical(NEW.catalog_payload),'UTF8')),'hex');
    IF NEW.revision::bigint<>v_revision::bigint+1 OR NEW.catalog_sha256 IS DISTINCT FROM v_sha THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question revision integrity invalid';
    END IF;
    RETURN NEW;
END;
$body$;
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
    revision = apps.get_model("financial_aid", "SyntheticSchoolQuestionRevision")
    if revision.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Retain school question history before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP TRIGGER {GUARD} ON public.{TABLE}")
        schema_editor.execute(f"DROP FUNCTION public.{GUARD}()")


class Migration(migrations.Migration):
    dependencies = [
        ('financial_aid', '0039_durable_geographic_assessment'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SyntheticSchoolQuestionRevision',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('action_id', models.UUIDField(unique=True)),
                ('school', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.school')),
                ('academic_year', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.academicyear')),
                ('revision', models.PositiveIntegerField()),
                ('created_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('actor_grant', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.schoolstaffaccess')),
                ('catalog_payload', models.JSONField()),
                ('catalog_sha256', models.CharField(max_length=64)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("school", "academic_year", "revision"),
                                        name="jireh_school_question_revision"),
                models.CheckConstraint(condition=models.Q(revision__gt=0, catalog_sha256__regex=r"^[0-9a-f]{64}$"),
                                       name="jireh_school_question_metadata"),
            ]},
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
