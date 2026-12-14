"""Admit bounded conditional requirements without changing existing catalog rows."""
from importlib import import_module

from django.db import migrations, models


_BASE = import_module("jireh.financial_aid.migrations.0040_school_question_catalog")
_REVIEW = import_module("jireh.financial_aid.migrations.0009_synthetic_application_review")
_FINAL = import_module("jireh.financial_aid.migrations.0021_synthetic_final_submission")

# Catalog publication, review creation and new submission must share the year
# row lock and a current statement snapshot. An older REPEATABLE READ snapshot
# can otherwise miss a committed append even after obtaining the row lock.
_READ_COMMITTED = """    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question binding requires current transaction snapshot';
    END IF;
"""
_REVIEW_LOCK = """    PERFORM 1 FROM public.financial_aid_syntheticquestionnairedraft q
    JOIN public.financial_aid_aidapplication a ON a.id=q.application_id
    JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
    WHERE q.id=NEW.questionnaire_id FOR UPDATE OF y;
"""
_FINAL_LOCK = """    PERFORM 1 FROM public.financial_aid_aidapplication a
    JOIN public.schools_academicyear y ON y.id=a.academic_year_id AND y.school_id=a.school_id
    WHERE a.id=snapshot.application_id FOR UPDATE OF y;
"""
_CURRENT_REVISION = """(SELECT COALESCE(MAX(sq.revision),0)
          FROM public.financial_aid_syntheticschoolquestionrevision sq
          WHERE sq.school_id=a.school_id AND sq.academic_year_id=a.academic_year_id)"""

_CONDITION_GUARD = """
    FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(NEW.catalog_payload->'questions') LOOP
        IF item ? 'required_when' THEN
            v_condition:=item->'required_when';
            IF pg_catalog.jsonb_typeof(v_condition) IS DISTINCT FROM 'object'
               OR v_condition - ARRAY['question_key','equals'] <> '{}'::jsonb
               OR NOT (v_condition ?& ARRAY['question_key','equals'])
               OR pg_catalog.jsonb_typeof(v_condition->'question_key') IS DISTINCT FROM 'string' THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question condition invalid';
            END IF;
            SELECT value INTO v_controller FROM pg_catalog.jsonb_array_elements(NEW.catalog_payload->'questions')
              WHERE value->>'question_key'=v_condition->>'question_key';
            IF NOT FOUND OR v_controller ? 'required_when' THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question condition invalid';
            END IF;
            IF v_controller->>'answer_type'='boolean' THEN
                IF pg_catalog.jsonb_typeof(v_condition->'equals') IS DISTINCT FROM 'boolean' THEN
                    RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question condition invalid';
                END IF;
            ELSIF pg_catalog.jsonb_typeof(v_condition->'equals') IS DISTINCT FROM 'string'
                OR NOT ((v_controller->'enum_options') @> pg_catalog.jsonb_build_array(v_condition->'equals')) THEN
                RAISE EXCEPTION USING ERRCODE='23514', MESSAGE='School question condition invalid';
            END IF;
        END IF;
    END LOOP;
"""


def _replace_once(source, old, new):
    if source.count(old) != 1:
        raise RuntimeError("Historical school question guard identity changed.")
    return source.replace(old, new)


def _replacement_guard():
    sql = _replace_once(_BASE.SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
    sql = _replace_once(sql, "    PERFORM 1 FROM public.schools_academicyear",
                        _READ_COMMITTED + "    PERFORM 1 FROM public.schools_academicyear")
    sql = _replace_once(sql, "DECLARE item jsonb;", "DECLARE item jsonb; v_condition jsonb; v_controller jsonb;")
    sql = _replace_once(sql, "item - ARRAY['question_key','label','answer_type','enum_options']",
                        "item - ARRAY['question_key','label','answer_type','enum_options','required_when']")
    return _replace_once(sql, "    SELECT COALESCE(MAX(revision),0)",
                         _CONDITION_GUARD + "    SELECT COALESCE(MAX(revision),0)")


def _historic_function(source, declaration):
    # Extract only the frozen migration's single routine, not its trigger DDL.
    if source.count(declaration) != 1:
        raise RuntimeError("Historical review binding routine unavailable.")
    tail = source.split(declaration, 1)[1]
    body, end, _ = tail.partition("$body$ LANGUAGE plpgsql;")
    if not end:
        raise RuntimeError("Historical review binding routine delimiter unavailable.")
    return declaration.replace("CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION public.", 1) + body + end


def _review_guard(*, legacy=False):
    sql = _historic_function(_REVIEW.SQL, "CREATE FUNCTION jireh_syn_review_guard() RETURNS trigger AS $body$")
    if legacy:
        return sql
    anchor = "    IF NEW.state_digest !~"
    sql = _replace_once(sql, anchor, _READ_COMMITTED + _REVIEW_LOCK + anchor)
    anchor = "          AND a.status='DRAFT'"
    sql = _replace_once(sql, anchor, "          AND NEW.school_question_revision = " + _CURRENT_REVISION + "\n" + anchor)
    return _replace_once(sql, "LANGUAGE plpgsql;", "LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp;")


def _final_guard(*, legacy=False):
    sql = _historic_function(_FINAL.GUARD, "CREATE FUNCTION jireh_validate_final_snapshot(snapshot financial_aid_syntheticfinalsubmission)\nRETURNS void AS $body$")
    if legacy:
        return sql
    anchor = "    PERFORM 1 FROM financial_aid_aidapplication a"
    sql = _replace_once(sql, anchor, _READ_COMMITTED + _FINAL_LOCK + anchor)
    anchor = "      AND r.questionnaire_revision=q.revision AND r.state_digest=snapshot.review_digest"
    sql = _replace_once(sql, anchor, anchor + "\n      AND r.school_question_revision = " + _CURRENT_REVISION)
    return _replace_once(sql, "LANGUAGE plpgsql;", "LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp;")


def install_conditions(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(_replacement_guard())
        schema_editor.execute(_review_guard())
        schema_editor.execute(_final_guard())


def remove_conditions(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(f"LOCK TABLE public.{_BASE.TABLE} IN ACCESS EXCLUSIVE MODE")
    revisions = apps.get_model("financial_aid", "SyntheticSchoolQuestionRevision")
    for payload in revisions.objects.using(schema_editor.connection.alias).values_list("catalog_payload", flat=True).iterator():
        if any("required_when" in row for row in payload["questions"]):
            raise RuntimeError("Retain conditional school question history before rollback.")
    reviews = apps.get_model("financial_aid", "SyntheticApplicationReview")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE public.financial_aid_syntheticapplicationreview IN ACCESS EXCLUSIVE MODE")
    if reviews.objects.using(schema_editor.connection.alias).filter(school_question_revision__gt=0).exists():
        raise RuntimeError("Retain school question review bindings before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(_final_guard(legacy=True))
        schema_editor.execute(_review_guard(legacy=True))
        schema_editor.execute(_replace_once(_BASE.SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0040_school_question_catalog")]
    operations = [
        migrations.AddField(model_name="syntheticapplicationreview", name="school_question_revision",
                            field=models.PositiveIntegerField(default=0)),
        migrations.RunPython(install_conditions, remove_conditions),
    ]
