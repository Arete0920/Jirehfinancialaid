"""Preserve historical child inclusions and guard draft roster corrections."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


GUARD = """
CREATE FUNCTION jireh_selection_history_guard() RETURNS trigger AS $body$
DECLARE
    previous_generation integer;
    invalidation_time timestamptz;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Child selection history is immutable';
    END IF;
    PERFORM 1 FROM financial_aid_aidapplication a
    JOIN schools_school s ON s.id=a.school_id
    JOIN schools_household h ON h.id=a.household_id AND h.school_id=s.id
    WHERE a.id=NEW.application_id AND a.status='DRAFT' AND s.is_active AND h.is_active
    FOR UPDATE OF a;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM financial_aid_syntheticaidsubmission
                             WHERE application_id=NEW.application_id) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Child selection unavailable';
    END IF;
    IF TG_OP = 'INSERT' THEN
        SELECT COALESCE(MAX(generation), 0) INTO previous_generation
        FROM financial_aid_aidapplicationstudent
        WHERE application_id=NEW.application_id AND household_student_id=NEW.household_student_id;
        IF NEW.generation <> previous_generation + 1 OR NEW.removed_at IS NOT NULL
                OR NEW.removed_by_id IS NOT NULL THEN
            RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Invalid child selection generation';
        END IF;
    ELSIF OLD.removed_at IS NOT NULL OR NEW.removed_at IS NULL OR NEW.removed_by_id IS NULL
        OR NEW.removed_at < OLD.created_at OR NEW.removed_at > clock_timestamp()
        OR ROW(NEW.id, NEW.application_id, NEW.household_student_id, NEW.generation, NEW.created_at)
            IS DISTINCT FROM ROW(OLD.id, OLD.application_id, OLD.household_student_id, OLD.generation, OLD.created_at)
        OR NOT EXISTS (
            SELECT 1 FROM financial_aid_aidapplication a
            JOIN schools_householdaccess g ON g.household_id=a.household_id
            JOIN auth_user u ON u.id=g.user_id
            WHERE a.id=NEW.application_id AND g.user_id=NEW.removed_by_id AND g.is_active AND u.is_active
        ) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Invalid child removal evidence';
    END IF;
    invalidation_time := clock_timestamp();
    UPDATE financial_aid_syntheticpendingpayment
       SET invalidated_at=invalidation_time, updated_at=invalidation_time
     WHERE application_id=NEW.application_id AND invalidated_at IS NULL;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql;
CREATE TRIGGER jireh_selection_history_guard
BEFORE INSERT OR UPDATE OR DELETE ON financial_aid_aidapplicationstudent
FOR EACH ROW EXECUTE FUNCTION jireh_selection_history_guard();

CREATE FUNCTION jireh_active_receipt_child_guard() RETURNS trigger AS $body$
BEGIN
    PERFORM 1 FROM financial_aid_aidapplication WHERE id=NEW.application_id FOR UPDATE;
    IF NOT EXISTS (SELECT 1 FROM financial_aid_aidapplicationstudent
                   WHERE application_id=NEW.application_id AND removed_at IS NULL) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Active child selection required';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql;
CREATE TRIGGER jireh_active_receipt_child_guard
BEFORE INSERT ON financial_aid_syntheticaidsubmission
FOR EACH ROW EXECUTE FUNCTION jireh_active_receipt_child_guard();

CREATE FUNCTION jireh_active_offer_child_guard() RETURNS trigger AS $body$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM financial_aid_aidapplicationstudent
                   WHERE id=NEW.student_selection_id AND application_id=NEW.application_id
                   AND removed_at IS NULL) THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='Active child selection required';
    END IF;
    RETURN NEW;
END;
$body$ LANGUAGE plpgsql;
CREATE TRIGGER jireh_active_offer_child_guard
BEFORE INSERT ON financial_aid_syntheticaidoffer
FOR EACH ROW EXECUTE FUNCTION jireh_active_offer_child_guard();
"""
DROP_GUARD = """
DROP TRIGGER jireh_active_offer_child_guard ON financial_aid_syntheticaidoffer;
DROP FUNCTION jireh_active_offer_child_guard();
DROP TRIGGER jireh_active_receipt_child_guard ON financial_aid_syntheticaidsubmission;
DROP FUNCTION jireh_active_receipt_child_guard();
DROP TRIGGER jireh_selection_history_guard ON financial_aid_aidapplicationstudent;
DROP FUNCTION jireh_selection_history_guard();
"""


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(GUARD)


def remove_guard(apps, schema_editor):
    # Do not collapse or discard historical episodes on a schema downgrade.
    rows = apps.get_model("financial_aid", "AidApplicationStudent").objects.using(schema_editor.connection.alias)
    if rows.filter(removed_at__isnull=False).exists() or rows.filter(generation__gt=1).exists():
        raise RuntimeError("Restore a verified pre-migration backup instead of discarding child history.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(DROP_GUARD)


class Migration(migrations.Migration):

    dependencies = [
        ('financial_aid', '0018_bind_pending_payment_consent'),
        ('schools', '0030_director_assertion_history_guard'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='aidapplicationstudent',
            name='jireh_aid_application_student_unique',
        ),
        migrations.AddField(
            model_name='aidapplicationstudent',
            name='generation',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='aidapplicationstudent',
            name='removed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='aidapplicationstudent',
            name='removed_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='jireh_child_selections_removed', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddConstraint(
            model_name='aidapplicationstudent',
            constraint=models.UniqueConstraint(condition=models.Q(('removed_at__isnull', True)), fields=('application', 'household_student'), name='jireh_aid_one_active_child'),
        ),
        migrations.AddConstraint(
            model_name='aidapplicationstudent',
            constraint=models.UniqueConstraint(fields=('application', 'household_student', 'generation'), name='jireh_aid_child_generation'),
        ),
        migrations.AddConstraint(
            model_name='aidapplicationstudent',
            constraint=models.CheckConstraint(condition=models.Q(('generation__gte', 1)), name='jireh_child_generation_positive'),
        ),
        migrations.AddConstraint(
            model_name='aidapplicationstudent',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('removed_at__isnull', True), ('removed_by__isnull', True)), models.Q(('removed_at__isnull', False), ('removed_by__isnull', False)), _connector='OR'), name='jireh_child_removal_pair'),
        ),
        migrations.RunPython(install_guard, remove_guard),
    ]
