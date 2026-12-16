-- Every model call the LLM gateway makes or refuses (doc 10, storage schema 4; ADR-029).
-- Budgets are summed from these rows, so they are append-only like the audit ledger.
CREATE TABLE control.llm_calls (
    id                 text PRIMARY KEY,
    at                 timestamptz NOT NULL,
    tenant             text NOT NULL,
    run_id             text NOT NULL,
    agent              text NOT NULL,
    invocation_id      text NOT NULL,
    prompt_version     text NOT NULL,
    model_alias        text NOT NULL,
    provider           text NOT NULL,
    model_id           text NOT NULL,
    input_tokens       integer NOT NULL CHECK (input_tokens >= 0),
    output_tokens      integer NOT NULL CHECK (output_tokens >= 0),
    cache_read_tokens  integer NOT NULL CHECK (cache_read_tokens >= 0),
    cache_write_tokens integer NOT NULL CHECK (cache_write_tokens >= 0),
    cost_usd           numeric NOT NULL CHECK (cost_usd >= 0),
    latency_ms         integer NOT NULL CHECK (latency_ms >= 0),
    attempts           integer NOT NULL CHECK (attempts >= 0),
    stop_reason        text,
    output_sha256      text,
    guardrail_action   text NOT NULL CHECK (guardrail_action IN ('NONE', 'INTERVENED')),
    outcome            text NOT NULL CHECK (outcome = 'ok' OR outcome LIKE 'error:%')
);

CREATE INDEX llm_calls_run ON control.llm_calls (tenant, run_id, agent);
CREATE INDEX llm_calls_invocation ON control.llm_calls (tenant, run_id, invocation_id);

CREATE FUNCTION control.refuse_llm_call_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'control.llm_calls is append-only';
END
$$;

CREATE TRIGGER llm_calls_append_only
    BEFORE UPDATE OR DELETE ON control.llm_calls
    FOR EACH ROW EXECUTE FUNCTION control.refuse_llm_call_change();

CREATE TRIGGER llm_calls_no_truncate
    BEFORE TRUNCATE ON control.llm_calls
    FOR EACH STATEMENT EXECUTE FUNCTION control.refuse_llm_call_change();
