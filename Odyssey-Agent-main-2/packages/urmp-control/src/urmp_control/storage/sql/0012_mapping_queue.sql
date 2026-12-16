-- Mapping at run time (doc 10, 8.1; ADR-051). Each record keeps the map rules it came from, as
-- id@pack_version. Each set counts the items its maps did not record; every such item is a row
-- of the mapping queue with its source item: unmapped (for the Mapping Agent, 8.2) or
-- mapping_failed (a bug in the map). Nothing is dropped.
ALTER TABLE control.entities ADD COLUMN rules_applied text[] NOT NULL DEFAULT '{}';
ALTER TABLE control.entity_sets ADD COLUMN unmapped integer NOT NULL DEFAULT 0
    CHECK (unmapped >= 0);
ALTER TABLE control.entity_sets ADD COLUMN mapping_failed integer NOT NULL DEFAULT 0
    CHECK (mapping_failed >= 0);

CREATE TABLE control.mapping_queue (
    tenant           text NOT NULL,
    run_id           text NOT NULL,
    invocation_id    text NOT NULL,
    item_key         text NOT NULL,
    kind             text NOT NULL CHECK (kind IN ('unmapped', 'mapping_failed')),
    source_signature text NOT NULL,
    detail           text,
    item             jsonb NOT NULL,
    status           text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued')),
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, invocation_id, item_key),
    FOREIGN KEY (tenant, run_id, invocation_id)
        REFERENCES control.entity_sets (tenant, run_id, invocation_id)
);

-- The run facts a map rule's `when` reads: topology, target and answered decisions, saved once
-- before discovery.
ALTER TABLE control.runs ADD COLUMN mapping_context jsonb;
