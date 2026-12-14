"""Add terminal stages without rewriting existing encrypted session history."""

from django.db import migrations, models

from jireh.financial_aid.director_award_guard import TABLE, guard_definition


def replace_guard(schema_editor, *, complete):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(guard_definition(complete=complete), params=None)


def install_guard(apps, schema_editor):
    replace_guard(schema_editor, complete=True)


def restore_guard(apps, schema_editor):
    alias = schema_editor.connection.alias
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"LOCK TABLE public.{TABLE} IN ACCESS EXCLUSIVE MODE")
    events = apps.get_model("financial_aid", "SyntheticDirectorAwardSessionEvent")
    if events.objects.using(alias).filter(stage__in=("COMMITTED", "VERIFIED")).exists():
        raise RuntimeError("Retain completed director session history before rollback.")
    replace_guard(schema_editor, complete=False)


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0042_director_award_session")]
    operations = [
        migrations.RemoveConstraint(
            model_name="syntheticdirectorawardsessionevent", name="jireh_dir_session_stage",
        ),
        migrations.AddConstraint(
            model_name="syntheticdirectorawardsessionevent",
            constraint=models.CheckConstraint(
                condition=models.Q(revision__gt=0, stage__in=(
                    "CONFIGURED", "BUCKETS_SAVED", "AWARDS_STAGED", "PREVIEWED", "COMMITTED", "VERIFIED",
                )),
                name="jireh_dir_session_stage",
            ),
        ),
        migrations.RunPython(install_guard, restore_guard),
    ]
