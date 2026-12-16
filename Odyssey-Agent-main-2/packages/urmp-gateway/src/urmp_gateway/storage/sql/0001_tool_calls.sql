-- The audit ledger (doc 10, storage schema 3; ADR-012). Append-only: the gateway computes
-- ledger_id and the hash chain under a table lock, so ledger_id is not a sequence.
CREATE TABLE gateway.tool_calls (
    ledger_id       bigint PRIMARY KEY CHECK (ledger_id > 0),
    at              timestamptz NOT NULL,
    run_id          text,
    tenant          text NOT NULL,
    principal       text NOT NULL,
    role            text NOT NULL,
    skill           text,
    tool            text NOT NULL,
    dry_run         boolean NOT NULL,
    operation_id    text,
    manifest_hash   text,
    args_sha256     text NOT NULL,
    outcome         text NOT NULL,
    provider_status integer,
    latency_ms      integer NOT NULL CHECK (latency_ms >= 0),
    artifact_ref    text,
    prev_hash       text NOT NULL,
    row_hash        text NOT NULL UNIQUE
);

CREATE FUNCTION gateway.refuse_ledger_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'gateway.tool_calls is append-only';
END
$$;

CREATE TRIGGER tool_calls_append_only
    BEFORE UPDATE OR DELETE ON gateway.tool_calls
    FOR EACH ROW EXECUTE FUNCTION gateway.refuse_ledger_change();

CREATE TRIGGER tool_calls_no_truncate
    BEFORE TRUNCATE ON gateway.tool_calls
    FOR EACH STATEMENT EXECUTE FUNCTION gateway.refuse_ledger_change();
