"""Atomic relational binding of published offers and their zero successors."""
import django.db.models.deletion
from django.db import migrations, models

from jireh.financial_aid.award_response_db import DECISION_TABLE, EVENT_TABLE, HEAD_TABLE, OFFER_TABLE

OFFER_GUARD = "jireh_award_offer_current"
EVENT_GUARD = "jireh_award_event_successor"
DECISION_GUARD = "jireh_award_successor_complete"

SQL = (
    f"""CREATE FUNCTION public.{OFFER_GUARD}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    BEGIN
        PERFORM 1 FROM public.{DECISION_TABLE} WHERE id=NEW.decision_id AND amount_cents>0 FOR UPDATE;
        IF NOT FOUND OR EXISTS (SELECT 1 FROM public.{DECISION_TABLE} WHERE supersedes_id=NEW.decision_id) THEN
            RAISE EXCEPTION 'Award publication requires current positive decision' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $body$""",
    f"""CREATE FUNCTION public.{EVENT_GUARD}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    DECLARE prior_id uuid; successor public.{DECISION_TABLE}%ROWTYPE;
    BEGIN
        SELECT decision_id INTO prior_id FROM public.{OFFER_TABLE} WHERE id=NEW.offer_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Award event requires offer' USING ERRCODE='23514';
        END IF;
        PERFORM 1 FROM public.{DECISION_TABLE} WHERE id=prior_id FOR UPDATE;
        SELECT * INTO successor FROM public.{DECISION_TABLE} WHERE supersedes_id=prior_id;
        IF FOUND THEN
            IF NEW.successor_id IS DISTINCT FROM successor.id OR NEW.revision<2
               OR successor.amount_cents<>0 OR successor.action_id<>NEW.action_id
               OR NOT EXISTS (SELECT 1 FROM public.{DECISION_TABLE} p WHERE p.id=prior_id
                   AND p.assessment_id=successor.assessment_id AND p.selection_id=successor.selection_id
                   AND p.bucket=successor.bucket AND p.submission_id=successor.submission_id
                   AND p.revision+1=successor.revision)
               OR NOT EXISTS (SELECT 1 FROM public.financial_aid_syntheticstudentaiddecisionaudit a
                   WHERE a.decision_id=successor.id AND a.action_id=NEW.action_id
                   AND a.actor_user_id=successor.actor_user_id AND a.metadata->'release'='true'::jsonb) THEN
                RAISE EXCEPTION 'Award event requires exact audited zero successor' USING ERRCODE='23514';
            END IF;
        ELSIF NEW.successor_id IS NOT NULL THEN
            RAISE EXCEPTION 'Award event successor is not current replacement' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $body$""",
    # A trigger-only, fixed-search-path definer reads the protected response
    # tables without granting any new table or function access to runtime roles.
    f"""CREATE FUNCTION public.{DECISION_GUARD}() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $body$
    DECLARE target uuid;
    BEGIN
        IF NEW.supersedes_id IS NULL THEN RETURN NULL; END IF;
        PERFORM 1 FROM public.{DECISION_TABLE} WHERE id=NEW.supersedes_id FOR UPDATE;
        SELECT id INTO target FROM public.{OFFER_TABLE} WHERE decision_id=NEW.supersedes_id;
        IF FOUND AND (NEW.amount_cents<>0 OR NOT EXISTS (
            SELECT 1 FROM public.{EVENT_TABLE} e JOIN public.{HEAD_TABLE} h ON h.offer_id=e.offer_id
            WHERE e.offer_id=target AND e.successor_id=NEW.id AND e.action_id=NEW.action_id
              AND e.revision=h.count)) THEN
            RAISE EXCEPTION 'Published award requires atomic economic response' USING ERRCODE='23514';
        END IF;
        RETURN NULL;
    END; $body$""",
)


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in SQL:
        schema_editor.execute(statement, params=None)
    for function in (OFFER_GUARD, EVENT_GUARD, DECISION_GUARD):
        schema_editor.execute(f"REVOKE ALL ON FUNCTION public.{function}() FROM PUBLIC")
    schema_editor.execute(f"CREATE TRIGGER {OFFER_GUARD} BEFORE INSERT ON public.{OFFER_TABLE} "
                          f"FOR EACH ROW EXECUTE FUNCTION public.{OFFER_GUARD}()")
    schema_editor.execute(f"CREATE TRIGGER {EVENT_GUARD} BEFORE INSERT ON public.{EVENT_TABLE} "
                          f"FOR EACH ROW EXECUTE FUNCTION public.{EVENT_GUARD}()")
    schema_editor.execute(f"CREATE CONSTRAINT TRIGGER {DECISION_GUARD} AFTER INSERT ON public.{DECISION_TABLE} "
                          f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.{DECISION_GUARD}()")


def remove(apps, schema_editor):
    alias = schema_editor.connection.alias
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE " + ", ".join("public." + t for t in
            (DECISION_TABLE, OFFER_TABLE, EVENT_TABLE)) + " IN ACCESS EXCLUSIVE MODE")
    if apps.get_model("financial_aid", "SyntheticAwardResponseOffer").objects.using(alias).exists():
        raise RuntimeError("Retain published award history before interlock rollback.")
    if schema_editor.connection.vendor == "postgresql":
        for table, function in ((OFFER_TABLE, OFFER_GUARD), (EVENT_TABLE, EVENT_GUARD), (DECISION_TABLE, DECISION_GUARD)):
            schema_editor.execute(f"DROP TRIGGER {function} ON public.{table}")
            schema_editor.execute(f"DROP FUNCTION public.{function}()")


class Migration(migrations.Migration):
    dependencies = [("financial_aid", "0046_award_response_storage")]
    operations = [
        migrations.AddField(model_name="syntheticawardresponseevent", name="successor",
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                to="financial_aid.syntheticstudentaiddecision")),
        migrations.RunPython(install, remove),
    ]
