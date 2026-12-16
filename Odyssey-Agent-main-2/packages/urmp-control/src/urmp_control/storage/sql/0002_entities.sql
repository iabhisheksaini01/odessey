-- Extracted records of a run (doc 10, 5.4: state['inventory'] lives here with status
-- extracted; ADR-035). One entity_sets row per extraction invocation, written in the same
-- transaction as its records, so a retried activity finds its set and extracts nothing twice.
CREATE TABLE control.entity_sets (
    tenant          text NOT NULL,
    run_id          text NOT NULL,
    invocation_id   text NOT NULL,
    skill           text NOT NULL,
    scope           jsonb NOT NULL,
    entity          text NOT NULL,
    count           integer NOT NULL CHECK (count >= 0),
    digest          text NOT NULL,
    source          text NOT NULL CHECK (source IN ('agent', 'fallback', 'extractor')),
    fallback_reason text,
    prompt_version  text,
    model_alias     text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, invocation_id),
    CHECK ((source = 'fallback') = (fallback_reason IS NOT NULL)),
    CHECK ((source = 'extractor') = (prompt_version IS NULL AND model_alias IS NULL))
);

-- status moves on as later phases map and reconcile the entity (doc 10, 5.4).
CREATE TABLE control.entities (
    tenant        text NOT NULL,
    run_id        text NOT NULL,
    entity_id     text NOT NULL,
    entity        text NOT NULL,
    status        text NOT NULL CHECK (status IN ('extracted')),
    record        jsonb NOT NULL,
    record_sha256 text NOT NULL,
    invocation_id text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, entity_id),
    FOREIGN KEY (tenant, run_id, invocation_id)
        REFERENCES control.entity_sets (tenant, run_id, invocation_id)
);

CREATE INDEX entities_invocation ON control.entities (tenant, run_id, invocation_id);
