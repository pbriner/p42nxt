"""The engine's own database objects, as numbered steps applied once each by `p42 upgrade`.

These are the rules every table follows, enforced by the database itself so they hold for every
way in, SQL outside the app included: system fields filled and protected, no real deletes, every
change in the audit log, the audit log append-only and hash-chained. Tables themselves come
from declarations, not from here.

A released step is never changed; a fix is a new step.
"""

from typing import Final

# Who did something when no context says so: SQL outside the app. Fixed, like SYSTEM_PERSON.
DATABASE_PERSON: Final = "00000000-0000-7000-8000-000000000002"

# Every table's system fields. The record trigger fills them; nobody else may.
SYSTEM_FIELDS: Final = (
    "sys_id",
    "created",
    "created_by",
    "updated",
    "updated_by",
    "source",
    "deleted",
    "deleted_by",
)
SYSTEM_COLUMNS: Final = """
    sys_id uuid PRIMARY KEY DEFAULT uuidv7(),
    created timestamptz NOT NULL,
    created_by uuid NOT NULL,
    updated timestamptz NOT NULL,
    updated_by uuid NOT NULL,
    source text NOT NULL,
    deleted timestamptz,
    deleted_by uuid
"""

_CONTEXT = f"""
CREATE FUNCTION sys.p42_person() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT coalesce(nullif(current_setting('p42.person_id', true), '')::uuid,
                    '{DATABASE_PERSON}'::uuid)
$$;

CREATE FUNCTION sys.p42_channel() RETURNS text LANGUAGE sql STABLE AS $$
    SELECT coalesce(nullif(current_setting('p42.channel', true), ''), 'db:' || session_user)
$$;

-- One request ID per transaction, also for SQL outside the app.
CREATE FUNCTION sys.p42_request() RETURNS uuid LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    id text := nullif(current_setting('p42.request_id', true), '');
BEGIN
    IF id IS NULL THEN
        id := uuidv7()::text;
        PERFORM set_config('p42.request_id', id, true);
    END IF;
    RETURN id::uuid;
END $$;
"""

_RECORD_RULES = """
CREATE FUNCTION sys.p42_record_fields() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    person uuid := sys.p42_person();
    system_fields text[] := ARRAY['sys_id', 'created', 'created_by', 'updated', 'updated_by',
                                  'source', 'deleted', 'deleted_by'];
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created := now();
        NEW.created_by := person;
        NEW.updated := NEW.created;
        NEW.updated_by := person;
        NEW.source := sys.p42_channel();
        NEW.deleted := NULL;
        NEW.deleted_by := NULL;
        RETURN NEW;
    END IF;
    IF NEW.sys_id IS DISTINCT FROM OLD.sys_id OR NEW.created IS DISTINCT FROM OLD.created
       OR NEW.created_by IS DISTINCT FROM OLD.created_by
       OR NEW.source IS DISTINCT FROM OLD.source THEN
        RAISE EXCEPTION 'sys_id, created, created_by and source never change'
            USING ERRCODE = 'P4201';
    END IF;
    IF OLD.deleted IS NULL AND NEW.deleted IS NOT NULL THEN
        NEW.deleted := now();
        NEW.deleted_by := person;
    ELSIF OLD.deleted IS NOT NULL AND NEW.deleted IS NULL THEN
        NEW.deleted_by := NULL;
    ELSE
        NEW.deleted := OLD.deleted;
        NEW.deleted_by := OLD.deleted_by;
        IF to_jsonb(NEW) - system_fields = to_jsonb(OLD) - system_fields THEN
            -- Nothing changed, so the audit log gets no entry: updated_by must not name
            -- someone the log can't account for.
            NEW.updated := OLD.updated;
            NEW.updated_by := OLD.updated_by;
            RETURN NEW;
        END IF;
    END IF;
    NEW.updated := now();
    NEW.updated_by := person;
    RETURN NEW;
END $$;

CREATE FUNCTION sys.p42_no_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'records are never deleted; set deleted instead' USING ERRCODE = 'P4202';
END $$;
"""

_AUDIT_LOG = """
CREATE TABLE sys.audit_log (
    sys_id uuid NOT NULL DEFAULT uuidv7(),
    created timestamptz NOT NULL DEFAULT now(),
    table_name text,
    record_id uuid,
    operation text NOT NULL,
    person_id uuid NOT NULL,
    on_behalf_of uuid,
    channel text NOT NULL,
    request_id uuid NOT NULL,
    changes jsonb NOT NULL DEFAULT '{}',
    seq bigint,
    chain_hash bytea,
    PRIMARY KEY (sys_id),
    CHECK ((table_name IS NULL) = (record_id IS NULL))
) PARTITION BY RANGE (sys_id);
CREATE INDEX audit_log_record ON sys.audit_log (table_name, record_id, sys_id);
CREATE INDEX audit_log_request ON sys.audit_log (request_id);
CREATE INDEX audit_log_seq ON sys.audit_log (seq);

-- Months are ranges of sys_id: a UUIDv7 starts with its time, so the smallest one of a month
-- bounds it. Months are UTC, whatever the session's time zone, so bounds always line up.
CREATE FUNCTION sys.p42_uuidv7_floor(ts timestamptz) RETURNS uuid LANGUAGE sql IMMUTABLE AS $$
    SELECT (lpad(to_hex((extract(epoch FROM ts) * 1000)::bigint), 12, '0')
            || '70008000000000000000')::uuid
$$;

CREATE FUNCTION sys.p42_create_audit_partitions(first_month date, last_month date)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    month date := date_trunc('month', first_month);
BEGIN
    WHILE month <= last_month LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS sys.%I PARTITION OF sys.audit_log'
            ' FOR VALUES FROM (%L) TO (%L)',
            'audit_log_' || to_char(month, 'YYYY_MM'),
            sys.p42_uuidv7_floor(month::timestamp AT TIME ZONE 'UTC'),
            sys.p42_uuidv7_floor((month + interval '1 month')::timestamp AT TIME ZONE 'UTC'));
        month := month + interval '1 month';
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION sys.p42_create_audit_partitions(date, date) FROM PUBLIC;
"""

_AUDIT_TRIGGER = """
-- Written with the owner's rights, so no module role needs to be able to write the log.
CREATE FUNCTION sys.p42_audit() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    old_row jsonb := CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE '{}'::jsonb END;
    new_row jsonb := to_jsonb(NEW);
    changes jsonb := '{}'::jsonb;
    operation text;
    key text;
    system_fields text[] := ARRAY['sys_id', 'created', 'created_by', 'updated', 'updated_by',
                                  'source', 'deleted', 'deleted_by'];
BEGIN
    IF TG_OP = 'INSERT' THEN
        operation := 'insert';
    ELSIF OLD.deleted IS NULL AND NEW.deleted IS NOT NULL THEN
        operation := 'delete';
    ELSIF OLD.deleted IS NOT NULL AND NEW.deleted IS NULL THEN
        operation := 'restore';
    ELSE
        operation := 'update';
    END IF;
    FOR key IN SELECT jsonb_object_keys(new_row) LOOP
        CONTINUE WHEN key = ANY (system_fields);
        CONTINUE WHEN TG_OP = 'INSERT' AND new_row -> key = 'null'::jsonb;
        CONTINUE WHEN old_row -> key IS NOT DISTINCT FROM new_row -> key;
        IF key = ANY (TG_ARGV) THEN
            -- A secret: that it changed, never its values.
            changes := changes || jsonb_build_object(key, '(changed)');
        ELSE
            changes := changes || jsonb_build_object(
                key, jsonb_build_array(old_row -> key, new_row -> key));
        END IF;
    END LOOP;
    IF operation = 'update' AND changes = '{}'::jsonb THEN
        RETURN NULL;  -- nothing changed that anyone could see
    END IF;
    INSERT INTO sys.audit_log
        (table_name, record_id, operation, person_id, channel, request_id, changes)
    VALUES (TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME, NEW.sys_id, operation,
            sys.p42_person(), sys.p42_channel(), sys.p42_request(), changes);
    RETURN NULL;
END $$;
-- Triggers fire without EXECUTE; this only stops anyone else attaching it to a table.
REVOKE ALL ON FUNCTION sys.p42_audit() FROM PUBLIC;

-- Puts the rules on a table: called by the engine for every table it builds.
CREATE FUNCTION sys.p42_attach_record_rules(target regclass, secrets text[] DEFAULT '{}')
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    arguments text := coalesce(
        (SELECT string_agg(quote_literal(s), ', ') FROM unnest(secrets) AS s), '');
BEGIN
    EXECUTE format('CREATE TRIGGER p42_record_fields BEFORE INSERT OR UPDATE ON %s'
                   ' FOR EACH ROW EXECUTE FUNCTION sys.p42_record_fields()', target);
    EXECUTE format('CREATE TRIGGER p42_no_delete BEFORE DELETE ON %s'
                   ' FOR EACH ROW EXECUTE FUNCTION sys.p42_no_delete()', target);
    EXECUTE format('CREATE TRIGGER p42_no_truncate BEFORE TRUNCATE ON %s'
                   ' FOR EACH STATEMENT EXECUTE FUNCTION sys.p42_no_delete()', target);
    EXECUTE format('CREATE TRIGGER p42_audit AFTER INSERT OR UPDATE ON %s'
                   ' FOR EACH ROW EXECUTE FUNCTION sys.p42_audit(%s)', target, arguments);
END $$;
REVOKE ALL ON FUNCTION sys.p42_attach_record_rules(regclass, text[]) FROM PUBLIC;
"""

# The hash of each entry covers the previous hash and every field of the entry, each
# length-prefixed so no two different entries read the same. verify_chain (audit.py) computes
# the same in Python.
_CHAIN = """
CREATE TABLE sys.audit_chain (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    seq bigint NOT NULL DEFAULT 0,
    hash bytea NOT NULL DEFAULT ''::bytea,
    pruned_seq bigint NOT NULL DEFAULT 0,
    pruned_hash bytea NOT NULL DEFAULT ''::bytea
);
INSERT INTO sys.audit_chain DEFAULT VALUES;

CREATE FUNCTION sys.p42_part(value text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN value IS NULL THEN '-'
                ELSE octet_length(convert_to(value, 'UTF8')) || ':' || value END
$$;

-- Runs at commit (a deferred trigger), so a transaction holds the chain's head only while it
-- commits, and entries get their numbers in the order transactions commit.
CREATE FUNCTION sys.p42_audit_seal() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    head sys.audit_chain;
    next_seq bigint;
    next_hash bytea;
BEGIN
    SELECT * INTO head FROM sys.audit_chain FOR UPDATE;
    next_seq := head.seq + 1;
    next_hash := sha256(head.hash || convert_to(
        sys.p42_part(next_seq::text) || sys.p42_part(NEW.sys_id::text)
        || sys.p42_part(((extract(epoch FROM NEW.created) * 1000000)::bigint)::text)
        || sys.p42_part(NEW.table_name) || sys.p42_part(NEW.record_id::text)
        || sys.p42_part(NEW.operation) || sys.p42_part(NEW.person_id::text)
        || sys.p42_part(NEW.on_behalf_of::text) || sys.p42_part(NEW.channel)
        || sys.p42_part(NEW.request_id::text) || sys.p42_part(NEW.changes::text), 'UTF8'));
    UPDATE sys.audit_log SET seq = next_seq, chain_hash = next_hash WHERE sys_id = NEW.sys_id;
    UPDATE sys.audit_chain SET seq = next_seq, hash = next_hash;
    RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION sys.p42_audit_seal() FROM PUBLIC;

CREATE CONSTRAINT TRIGGER p42_audit_seal AFTER INSERT ON sys.audit_log
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION sys.p42_audit_seal();

-- Append-only: the only change ever allowed is sealing an entry once.
CREATE FUNCTION sys.p42_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.seq IS NULL AND NEW.seq IS NOT NULL
       AND to_jsonb(NEW) - 'seq' - 'chain_hash' = to_jsonb(OLD) - 'seq' - 'chain_hash' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'the audit log can only be added to' USING ERRCODE = 'P4203';
END $$;
CREATE TRIGGER p42_append_only BEFORE UPDATE OR DELETE ON sys.audit_log
    FOR EACH ROW EXECUTE FUNCTION sys.p42_audit_append_only();
CREATE FUNCTION sys.p42_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the audit log can only be added to' USING ERRCODE = 'P4203';
END $$;
CREATE TRIGGER p42_no_truncate BEFORE TRUNCATE ON sys.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION sys.p42_no_truncate();
CREATE TRIGGER p42_no_truncate BEFORE TRUNCATE ON sys.audit_chain
    FOR EACH STATEMENT EXECUTE FUNCTION sys.p42_no_truncate();

GRANT SELECT ON sys.audit_log, sys.audit_chain TO p42_mod_sys;
"""

# Every process keeps the metadata in memory; this tells them all when it changed.
_METADATA_CHANGED = """
CREATE FUNCTION sys.p42_metadata_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('p42_metadata', TG_TABLE_NAME);
    RETURN NULL;
END $$;
"""

# Text filters ignore case and accents (`muller` finds `Müller`). A trusted extension, so the
# owner can add it without an administrator.
_UNACCENT = """
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA sys;
"""

# Personal records (access.py): whether a record is shared with a person, and whose a record is.
# With the owner's rights, so module roles needn't read the shares; the names in the dynamic SQL
# come from the metadata, never from the caller.
_PERSONAL = """
CREATE FUNCTION sys.p42_shared(in_table text, in_record uuid, in_person uuid, in_edit boolean)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, sys AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 FROM sys.share s JOIN sys."table" t ON t.sys_id = s."table"
        WHERE t."schema" || '.' || t.name = in_table AND s.record = in_record
          AND s.person = in_person AND s.deleted IS NULL
          AND (s.until IS NULL OR s.until > now()) AND (s.edit OR NOT in_edit));
END $$;

CREATE FUNCTION sys.p42_owner_of(in_table text, in_record uuid)
RETURNS uuid LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, sys AS $$
DECLARE
    target record;
    owner_id uuid;
BEGIN
    SELECT "schema", name, owner_field INTO target FROM sys."table"
    WHERE "schema" || '.' || name = in_table AND deleted IS NULL AND owner_field IS NOT NULL;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    EXECUTE format('SELECT %I FROM %I.%I WHERE sys_id = $1',
                   target.owner_field, target."schema", target.name)
        INTO owner_id USING in_record;
    RETURN owner_id;
END $$;
REVOKE ALL ON FUNCTION sys.p42_shared(text, uuid, uuid, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sys.p42_shared(text, uuid, uuid, boolean) TO p42_mod_sys;
REVOKE ALL ON FUNCTION sys.p42_owner_of(text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sys.p42_owner_of(text, uuid) TO p42_mod_sys;
"""

# Security events (sign-ins, failures, sign-outs, credential changes): audit entries without a
# record, written by the core alone. The index finds recent failures, to slow guessing down.
_SECURITY_EVENTS = """
CREATE FUNCTION sys.p42_security_event(in_event text, in_details jsonb)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, sys AS $$
    INSERT INTO sys.audit_log (operation, person_id, channel, request_id, changes)
    VALUES (in_event, sys.p42_person(), sys.p42_channel(), sys.p42_request(),
            coalesce(in_details, '{}'::jsonb));
$$;
REVOKE ALL ON FUNCTION sys.p42_security_event(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sys.p42_security_event(text, jsonb) TO p42_mod_sys;
CREATE INDEX audit_log_security ON sys.audit_log (operation, created) WHERE table_name IS NULL;
"""

# References filled from a key (data/types/reference.py): per link the trigger gets four
# arguments, written by the engine: the reference, the key field, the target table, and the
# target's key fields (dots between). Run as the owner, so the writer needn't read the target.
_LINKS = """
CREATE FUNCTION sys.p42_link() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    given text;
    found uuid;
    matched text;
    patch jsonb := '{}'::jsonb;
BEGIN
    WHILE i < TG_NARGS LOOP
        given := to_jsonb(NEW) ->> TG_ARGV[i + 1];
        found := NULL;
        IF given IS NOT NULL THEN
            SELECT string_agg(format('%I', part), ' || ''.'' || ' ORDER BY n) INTO matched
            FROM unnest(string_to_array(TG_ARGV[i + 3], '.')) WITH ORDINALITY AS p(part, n);
            EXECUTE format('SELECT sys_id FROM %s WHERE %s = $1 AND deleted IS NULL LIMIT 1',
                           TG_ARGV[i + 2]::regclass, matched)
                INTO found USING given;
        END IF;
        patch := patch || jsonb_build_object(TG_ARGV[i], found);
        i := i + 4;
    END LOOP;
    NEW := jsonb_populate_record(NEW, patch);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sys.p42_link() FROM PUBLIC;
"""

# Links both ways: a link picked (set on a new record without its name, or changed while the name
# stayed) fills in the name from the target's key; otherwise the name finds the link, as before.
_LINKS_BOTH_WAYS = """
CREATE OR REPLACE FUNCTION sys.p42_link() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    fresh jsonb := to_jsonb(NEW);
    before jsonb := CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE '{}'::jsonb END;
    given_key text;
    given_ref text;
    found uuid;
    found_key text;
    matched text;
    picked boolean;
    patch jsonb := '{}'::jsonb;
BEGIN
    WHILE i < TG_NARGS LOOP
        given_ref := fresh ->> TG_ARGV[i];
        given_key := fresh ->> TG_ARGV[i + 1];
        SELECT string_agg(format('%I', part), ' || ''.'' || ' ORDER BY n) INTO matched
        FROM unnest(string_to_array(TG_ARGV[i + 3], '.')) WITH ORDINALITY AS p(part, n);
        picked := given_ref IS NOT NULL AND (
            (TG_OP = 'INSERT' AND given_key IS NULL)
            OR (TG_OP = 'UPDATE' AND given_ref IS DISTINCT FROM before ->> TG_ARGV[i]
                AND given_key IS NOT DISTINCT FROM before ->> TG_ARGV[i + 1]));
        IF picked THEN
            EXECUTE format('SELECT %s FROM %s WHERE sys_id = $1', matched,
                           TG_ARGV[i + 2]::regclass)
                INTO found_key USING given_ref::uuid;
            patch := patch || jsonb_build_object(TG_ARGV[i + 1], found_key);
        ELSE
            found := NULL;
            IF given_key IS NOT NULL THEN
                EXECUTE format('SELECT sys_id FROM %s WHERE %s = $1 AND deleted IS NULL LIMIT 1',
                               TG_ARGV[i + 2]::regclass, matched)
                    INTO found USING given_key;
            END IF;
            patch := patch || jsonb_build_object(TG_ARGV[i], found);
        END IF;
        i := i + 4;
    END LOOP;
    NEW := jsonb_populate_record(NEW, patch);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sys.p42_link() FROM PUBLIC;
"""

# Hierarchies (a table's `parent` field, its name the one argument): a record can't be under itself
# or one of its own, nor deeper than 30; nor under a deleted record; a record with active records
# under it isn't deleted. Moves in one table wait for each other, so two moves can't make a loop
# together. Refusals name the field with a kind the records service turns into a field error
# (records.py `refusal`): t a loop, k records under it, p a deleted parent.
_TREES = """
CREATE FUNCTION sys.p42_tree() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    col text := TG_ARGV[0];
    up uuid := (to_jsonb(NEW) ->> TG_ARGV[0])::uuid;
    was uuid := CASE WHEN TG_OP = 'UPDATE' THEN (to_jsonb(OLD) ->> TG_ARGV[0])::uuid END;
    depth integer := 0;
    found boolean;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.deleted IS NOT NULL AND OLD.deleted IS NULL THEN
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s WHERE %I = $1 AND deleted IS NULL)',
                       TG_RELID::regclass, col) INTO found USING NEW.sys_id;
        IF found THEN
            RAISE EXCEPTION 'records are under it'
                USING ERRCODE = '23514', CONSTRAINT = 'p42_' || col || '_k';
        END IF;
        RETURN NEW;
    END IF;
    IF up IS NULL OR NEW.deleted IS NOT NULL THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND up IS NOT DISTINCT FROM was AND OLD.deleted IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(TG_RELID::bigint);
    EXECUTE format('SELECT deleted IS NULL FROM %s WHERE sys_id = $1', TG_RELID::regclass)
        INTO found USING up;
    IF found IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'its parent is deleted'
            USING ERRCODE = '23514', CONSTRAINT = 'p42_' || col || '_p';
    END IF;
    WHILE up IS NOT NULL LOOP
        depth := depth + 1;
        IF up = NEW.sys_id OR depth > 30 THEN
            RAISE EXCEPTION 'a loop'
                USING ERRCODE = '23514', CONSTRAINT = 'p42_' || col || '_t';
        END IF;
        EXECUTE format('SELECT %I FROM %s WHERE sys_id = $1', col, TG_RELID::regclass)
            INTO up USING up;
    END LOOP;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sys.p42_tree() FROM PUBLIC;
"""

# Files' contents, sealed with the master key (services/files). Apart from the records describing
# them, unaudited (the audit log would copy every file) and never changed or removed: the core
# adds and reads them only.
_FILE_DATA = """
CREATE TABLE sys.file_data (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    sealed text NOT NULL,
    created timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON sys.file_data FROM PUBLIC;
GRANT SELECT, INSERT ON sys.file_data TO p42_mod_sys;
"""

# The audit log's months, prepared ahead by the core's weekly job and not only at an upgrade: an
# installation running for months without one would otherwise stop saving changes. Only the
# current month and up to twelve ahead, with the owner's rights.
_AUDIT_MONTHS_AHEAD = """
CREATE FUNCTION sys.p42_audit_months_ahead(months integer) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, sys AS $$
BEGIN
    IF months < 0 OR months > 12 THEN
        RAISE EXCEPTION 'from 0 to 12 months ahead';
    END IF;
    PERFORM sys.p42_create_audit_partitions(
        date_trunc('month', now())::date,
        (date_trunc('month', now()) + make_interval(months => months))::date);
END $$;
REVOKE ALL ON FUNCTION sys.p42_audit_months_ahead(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sys.p42_audit_months_ahead(integer) TO p42_mod_sys;
"""

# Record numbers (types/number.py), four arguments per field: its column, its counter, its prefix
# ('-' for none) and its digits. A new record always gets the next number, whatever was sent; a
# record without one yet (the field is new) gets it on its next change; a number never changes
# (kind n). Run as the owner, so the counter needs no grant.
_NUMBERS = """
CREATE FUNCTION sys.p42_number() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    fresh jsonb := to_jsonb(NEW);
    before jsonb := CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE '{}'::jsonb END;
    n bigint;
    given text;
    patch jsonb := '{}'::jsonb;
BEGIN
    WHILE i < TG_NARGS LOOP
        IF TG_OP = 'INSERT' OR before ->> TG_ARGV[i] IS NULL THEN
            n := nextval(TG_ARGV[i + 1]::regclass);
            given := lpad(n::text, greatest(TG_ARGV[i + 3]::integer, length(n::text)), '0');
            IF TG_ARGV[i + 2] <> '-' THEN
                given := TG_ARGV[i + 2] || '-' || given;
            END IF;
            patch := patch || jsonb_build_object(TG_ARGV[i], given);
        ELSIF fresh ->> TG_ARGV[i] IS DISTINCT FROM before ->> TG_ARGV[i] THEN
            RAISE EXCEPTION 'a record number never changes'
                USING ERRCODE = '23514', CONSTRAINT = 'p42_' || TG_ARGV[i] || '_n';
        END IF;
        i := i + 4;
    END LOOP;
    NEW := jsonb_populate_record(NEW, patch);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sys.p42_number() FROM PUBLIC;
"""

# A record others still point to through a reference declaring on_delete="restrict" isn't deleted
# (kind u), however it's written; two arguments per such reference: its table and its column.
# The records service refuses first, with what points to it; this is the backstop.
_IN_USE = """
CREATE FUNCTION sys.p42_in_use() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    found boolean;
BEGIN
    IF NEW.deleted IS NULL OR OLD.deleted IS NOT NULL THEN
        RETURN NEW;
    END IF;
    WHILE i < TG_NARGS LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM %s WHERE %I = $1 AND deleted IS NULL)',
                       TG_ARGV[i]::regclass, TG_ARGV[i + 1]) INTO found USING NEW.sys_id;
        IF found THEN
            RAISE EXCEPTION 'records still point to it'
                USING ERRCODE = '23503', CONSTRAINT = 'p42_deleted_u';
        END IF;
        i := i + 2;
    END LOOP;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sys.p42_in_use() FROM PUBLIC;
"""

# Calculated fields (types/formula.py): three arguments per field, its column, its SQL over the
# record `r` (made by formulas.py from checked names and numbers only) and its column type. As the
# person saving: it reads only the record being saved.
_FORMULAS = """
CREATE FUNCTION sys.p42_formula() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    result text;
    patch jsonb := '{}'::jsonb;
BEGIN
    WHILE i < TG_NARGS LOOP
        EXECUTE format('SELECT CAST((%s) AS %s)::text FROM (SELECT ($1).*) r',
                       TG_ARGV[i + 1], TG_ARGV[i + 2]) INTO result USING NEW;
        patch := patch || jsonb_build_object(TG_ARGV[i], result);
        i := i + 3;
    END LOOP;
    NEW := jsonb_populate_record(NEW, patch);
    RETURN NEW;
END $$;

-- Roll-ups (types/rollup.py), on the related table: six arguments per roll-up, the parent table,
-- its column, the reference to it, the aggregate over the records `c`, the condition and the
-- column type. The parent records the change was about (before and after a move) are worked out
-- again, whoever may write them: the total follows its lines.
CREATE FUNCTION sys.p42_rollup() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, sys AS $$
DECLARE
    i integer := 0;
    fresh jsonb := to_jsonb(NEW);
    before jsonb := CASE WHEN TG_OP = 'UPDATE' THEN to_jsonb(OLD) ELSE '{}'::jsonb END;
    parent uuid;
    parents uuid[];
    total text;
BEGIN
    WHILE i < TG_NARGS LOOP
        parents := ARRAY[]::uuid[];
        IF fresh ->> TG_ARGV[i + 2] IS NOT NULL THEN
            parents := parents || (fresh ->> TG_ARGV[i + 2])::uuid;
        END IF;
        IF before ->> TG_ARGV[i + 2] IS NOT NULL
           AND before ->> TG_ARGV[i + 2] IS DISTINCT FROM fresh ->> TG_ARGV[i + 2] THEN
            parents := parents || (before ->> TG_ARGV[i + 2])::uuid;
        END IF;
        FOREACH parent IN ARRAY parents LOOP
            EXECUTE format('SELECT CAST(coalesce(%s, 0) AS %s)::text FROM %s c'
                           ' WHERE c.%I = $1 AND c.deleted IS NULL AND (%s)',
                           TG_ARGV[i + 3], TG_ARGV[i + 5], TG_RELID::regclass, TG_ARGV[i + 2],
                           TG_ARGV[i + 4]) INTO total USING parent;
            EXECUTE format('UPDATE %s SET %I = CAST($2 AS %s) WHERE sys_id = $1'
                           ' AND %I IS DISTINCT FROM CAST($2 AS %s)',
                           TG_ARGV[i]::regclass, TG_ARGV[i + 1], TG_ARGV[i + 5], TG_ARGV[i + 1],
                           TG_ARGV[i + 5]) USING parent, total;
        END LOOP;
        i := i + 6;
    END LOOP;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION sys.p42_rollup() FROM PUBLIC;
"""

# A share names a person or one of the owner's sharing groups; a group's members see what's
# shared with it for as long as they're in it.
_SHARED_WITH_GROUPS = """
CREATE OR REPLACE FUNCTION sys.p42_shared(
    in_table text, in_record uuid, in_person uuid, in_edit boolean)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, sys AS $$
BEGIN
    RETURN EXISTS (
        SELECT 1 FROM sys.share s JOIN sys."table" t ON t.sys_id = s."table"
        WHERE t."schema" || '.' || t.name = in_table AND s.record = in_record
          AND s.deleted IS NULL
          AND (s.until IS NULL OR s.until > now()) AND (s.edit OR NOT in_edit)
          AND (s.person = in_person OR EXISTS (
              SELECT 1 FROM sys.share_member m JOIN sys.share_group g ON g.sys_id = m."group"
              WHERE m."group" = s."group" AND m.person = in_person
                AND m.deleted IS NULL AND g.deleted IS NULL)));
END $$;
REVOKE ALL ON FUNCTION sys.p42_shared(text, uuid, uuid, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION sys.p42_shared(text, uuid, uuid, boolean) TO p42_mod_sys;
"""

STEPS: Final[tuple[tuple[str, str], ...]] = (
    ("0001_context", _CONTEXT),
    ("0002_record_rules", _RECORD_RULES),
    ("0003_audit_log", _AUDIT_LOG),
    ("0004_audit_trigger", _AUDIT_TRIGGER),
    ("0005_audit_chain", _CHAIN),
    ("0006_metadata_changed", _METADATA_CHANGED),
    ("0007_unaccent", _UNACCENT),
    ("0008_personal", _PERSONAL),
    ("0009_security_events", _SECURITY_EVENTS),
    ("0010_links", _LINKS),
    ("0011_links_both_ways", _LINKS_BOTH_WAYS),
    ("0012_trees", _TREES),
    ("0013_file_data", _FILE_DATA),
    ("0014_audit_months_ahead", _AUDIT_MONTHS_AHEAD),
    ("0015_record_numbers", _NUMBERS),
    ("0016_in_use", _IN_USE),
    ("0017_formulas_and_rollups", _FORMULAS),
    ("0018_shared_with_groups", _SHARED_WITH_GROUPS),
)
