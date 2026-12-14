"""Append-only synthetic director session events; no restricted runtime grants."""

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


TABLE = "financial_aid_syntheticdirectorawardsessionevent"
GUARD = "jireh_director_session_event_guard"
SQL = """
CREATE FUNCTION public.jireh_director_session_event_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
DECLARE prior public.financial_aid_syntheticdirectorawardsessionevent%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session history is immutable';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session requires current transaction snapshot';
    END IF;
    PERFORM 1 FROM public.schools_school s WHERE s.id=NEW.school_id AND s.is_active FOR UPDATE OF s;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    PERFORM 1 FROM public.schools_schoolstaffaccess g
      JOIN public.auth_user u ON u.id=g.user_id
      WHERE g.id=NEW.actor_grant_id AND g.school_id=NEW.school_id AND u.id=NEW.actor_user_id
        AND g.is_active AND g.role='AID_DIRECTOR' AND u.is_active AND NOT u.is_superuser
      FOR UPDATE OF g,u;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    PERFORM 1 FROM public.schools_academicyear y
      WHERE y.id=NEW.academic_year_id AND y.school_id=NEW.school_id FOR UPDATE OF y;
    IF NOT FOUND OR NEW.id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.session_id='00000000-0000-0000-0000-000000000000'::uuid
       OR NEW.action_id='00000000-0000-0000-0000-000000000000'::uuid
       OR pg_catalog.octet_length(NEW.payload_ciphertext) NOT BETWEEN 29 AND 262172 THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session scope invalid';
    END IF;
    SELECT * INTO prior FROM public.financial_aid_syntheticdirectorawardsessionevent
      WHERE session_id=NEW.session_id ORDER BY revision DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.revision<>1 OR NEW.stage<>'CONFIGURED' THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session initial stage invalid';
        END IF;
    ELSIF NEW.school_id<>prior.school_id OR NEW.academic_year_id<>prior.academic_year_id
       OR NEW.actor_user_id<>prior.actor_user_id OR NEW.actor_grant_id<>prior.actor_grant_id
       OR NEW.revision::bigint<>prior.revision::bigint+1
       OR NOT ((prior.stage='CONFIGURED' AND NEW.stage='BUCKETS_SAVED')
          OR (prior.stage='BUCKETS_SAVED' AND NEW.stage IN ('BUCKETS_SAVED','AWARDS_STAGED'))
          OR (prior.stage IN ('AWARDS_STAGED','PREVIEWED')
              AND NEW.stage IN ('BUCKETS_SAVED','AWARDS_STAGED','PREVIEWED'))) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Director session transition invalid';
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
    events = apps.get_model("financial_aid", "SyntheticDirectorAwardSessionEvent")
    if events.objects.using(schema_editor.connection.alias).exists():
        raise RuntimeError("Retain director session history before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"DROP TRIGGER {GUARD} ON public.{TABLE}")
        schema_editor.execute(f"DROP FUNCTION public.{GUARD}()")


class Migration(migrations.Migration):

    dependencies = [
        ('financial_aid', '0041_conditional_school_questions'),
        ('schools', '0032_synthetic_financial_scope_admission'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SyntheticDirectorAwardSessionEvent',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('action_id', models.UUIDField(unique=True)),
                ('session_id', models.UUIDField()),
                ('revision', models.PositiveIntegerField()),
                ('stage', models.CharField(max_length=16)),
                ('payload_ciphertext', models.BinaryField(max_length=262172)),
                ('academic_year', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.academicyear')),
                ('actor_grant', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.schoolstaffaccess')),
                ('actor_user', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('school', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='schools.school')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('session_id', 'revision'), name='jireh_dir_session_revision'), models.CheckConstraint(condition=models.Q(('revision__gt', 0), ('stage__in', ('CONFIGURED', 'BUCKETS_SAVED', 'AWARDS_STAGED', 'PREVIEWED'))), name='jireh_dir_session_stage')],
            },
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
