"""PostgreSQL structural guards; cryptographic and actor checks remain in services."""
from .award_response_db import EVENT_TABLE, HEAD_TABLE, OFFER_TABLE

IMMUTABLE = "jireh_award_response_immutable"
EVENT = "jireh_award_response_append"
HEAD = "jireh_award_response_advance"
COMPLETE = "jireh_award_response_complete"

SQL = (
    f"""CREATE FUNCTION public.{IMMUTABLE}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            RAISE EXCEPTION 'Award response history is immutable' USING ERRCODE='23514';
        END IF;
        IF octet_length(NEW.ciphertext) NOT BETWEEN 29 AND 16412 THEN
            RAISE EXCEPTION 'Award response ciphertext size' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $body$""",
    f"""CREATE FUNCTION public.{EVENT}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    DECLARE prior public.{HEAD_TABLE}%ROWTYPE;
    BEGIN
        PERFORM 1 FROM public.{OFFER_TABLE} WHERE id=NEW.offer_id FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Award response offer missing' USING ERRCODE='23514';
        END IF;
        SELECT * INTO prior FROM public.{HEAD_TABLE} WHERE offer_id=NEW.offer_id;
        IF FOUND THEN
            IF NEW.revision <> prior.count + 1 OR NEW.previous_sha256 <> prior.tail_sha256 THEN
                RAISE EXCEPTION 'Award response predecessor mismatch' USING ERRCODE='23514';
            END IF;
        ELSIF NEW.revision <> 1 THEN
            RAISE EXCEPTION 'Award response initial revision' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $body$""",
    f"""CREATE FUNCTION public.{HEAD}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'Award response head is protected' USING ERRCODE='23514';
        END IF;
        PERFORM 1 FROM public.{OFFER_TABLE} WHERE id=NEW.offer_id FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Award response offer missing' USING ERRCODE='23514';
        END IF;
        IF TG_OP = 'UPDATE' THEN
            IF NEW.offer_id <> OLD.offer_id OR NEW.count <> OLD.count + 1
               OR NEW.tail_sha256 = OLD.tail_sha256 OR NEW.authenticator = OLD.authenticator
               OR NOT EXISTS (SELECT 1 FROM public.{EVENT_TABLE} e WHERE e.offer_id=NEW.offer_id
                   AND e.revision=NEW.count AND e.previous_sha256=OLD.tail_sha256) THEN
                RAISE EXCEPTION 'Award response head transition invalid' USING ERRCODE='23514';
            END IF;
        ELSIF NEW.count <> 1 OR NOT EXISTS (SELECT 1 FROM public.{EVENT_TABLE} e
                WHERE e.offer_id=NEW.offer_id AND e.revision=1) THEN
            RAISE EXCEPTION 'Award response initial head invalid' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END; $body$""",
    f"""CREATE FUNCTION public.{COMPLETE}() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $body$
    DECLARE target uuid; expected integer; actual integer; last_revision integer;
    BEGIN
        IF TG_TABLE_NAME = '{OFFER_TABLE}' THEN target := NEW.id;
        ELSE target := NEW.offer_id; END IF;
        SELECT count INTO expected FROM public.{HEAD_TABLE} WHERE offer_id=target;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Award response head missing at commit' USING ERRCODE='23514';
        END IF;
        SELECT count(*),max(revision) INTO actual,last_revision FROM public.{EVENT_TABLE} WHERE offer_id=target;
        IF actual <> expected OR last_revision IS DISTINCT FROM expected THEN
            RAISE EXCEPTION 'Award response history incomplete at commit' USING ERRCODE='23514';
        END IF;
        RETURN NULL;
    END; $body$""",
)

TRIGGERS = (
    (OFFER_TABLE, IMMUTABLE, f"BEFORE INSERT OR UPDATE OR DELETE ON public.{OFFER_TABLE} FOR EACH ROW"),
    (EVENT_TABLE, IMMUTABLE, f"BEFORE INSERT OR UPDATE OR DELETE ON public.{EVENT_TABLE} FOR EACH ROW"),
    (EVENT_TABLE, EVENT, f"BEFORE INSERT ON public.{EVENT_TABLE} FOR EACH ROW"),
    (HEAD_TABLE, HEAD, f"BEFORE INSERT OR UPDATE OR DELETE ON public.{HEAD_TABLE} FOR EACH ROW"),
)


def install_guard(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in SQL:
        schema_editor.execute(statement, params=None)
    for function in (IMMUTABLE, EVENT, HEAD, COMPLETE):
        schema_editor.execute(f"REVOKE ALL ON FUNCTION public.{function}() FROM PUBLIC")
    for table, function, timing in TRIGGERS:
        schema_editor.execute(f"CREATE TRIGGER {function} {timing} EXECUTE FUNCTION public.{function}()")
    for table in (OFFER_TABLE, HEAD_TABLE, EVENT_TABLE):
        schema_editor.execute(f"REVOKE ALL ON TABLE public.{table} FROM PUBLIC")
        schema_editor.execute(f"CREATE CONSTRAINT TRIGGER {COMPLETE} AFTER INSERT OR UPDATE ON public.{table} "
            f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.{COMPLETE}()")


def remove_guard(apps, schema_editor):
    alias = schema_editor.connection.alias
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("LOCK TABLE " + ", ".join("public." + table for table in
            (OFFER_TABLE, HEAD_TABLE, EVENT_TABLE)) + " IN ACCESS EXCLUSIVE MODE")
    for name in ("SyntheticAwardResponseOffer", "SyntheticAwardResponseHead", "SyntheticAwardResponseEvent"):
        if apps.get_model("financial_aid", name).objects.using(alias).exists():
            raise RuntimeError("Retain award response history before rollback.")
    if schema_editor.connection.vendor == "postgresql":
        for table in (OFFER_TABLE, HEAD_TABLE, EVENT_TABLE):
            schema_editor.execute(f"DROP TRIGGER {COMPLETE} ON public.{table}")
        for table, function, _ in TRIGGERS:
            schema_editor.execute(f"DROP TRIGGER {function} ON public.{table}")
        for function in (COMPLETE, HEAD, EVENT, IMMUTABLE):
            schema_editor.execute(f"DROP FUNCTION public.{function}()")
