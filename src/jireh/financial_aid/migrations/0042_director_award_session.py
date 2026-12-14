"""Append-only synthetic director session events; no restricted runtime grants."""

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models

from jireh.financial_aid.director_award_guard import GUARD, SQL, TABLE


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(SQL, params=None)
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
