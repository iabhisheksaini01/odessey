-- Idempotency records for write operations (doc 10, 2.6; ADR-016). Unlike tool_calls, a record
-- changes state, so every change is a compare-and-set on version.
CREATE TABLE gateway.operations (
    key           text PRIMARY KEY,
    operation_id  text NOT NULL,
    manifest_hash text NOT NULL,
    tool          text NOT NULL,
    args_sha256   text NOT NULL,
    status        text NOT NULL
        CHECK (status IN ('started', 'succeeded', 'failed', 'ambiguous', 'deferred')),
    version       integer NOT NULL CHECK (version > 0),
    updated_at    timestamptz NOT NULL,
    output        jsonb,
    error         jsonb,
    CHECK (status <> 'succeeded' OR output IS NOT NULL),
    CHECK (status <> 'failed' OR error IS NOT NULL)
);
