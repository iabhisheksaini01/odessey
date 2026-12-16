-- Manifests a human approves (doc 10, 10.3; ADR-043): the writes of a run, sealed by their hash.
-- Saved once, approved once; the gateway reads an approved manifest to admit execute calls. The
-- first kind is the 6.3 target foundation; the org plan (Phase 10) adds its own.
CREATE TABLE control.manifests (
    manifest_hash  text PRIMARY KEY,
    tenant         text NOT NULL,
    run_id         text NOT NULL,
    kind           text NOT NULL CHECK (kind IN ('foundation')),
    manifest       jsonb NOT NULL,
    approved_by    text,
    approved_at    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (tenant, run_id) REFERENCES control.runs (tenant, run_id),
    CHECK ((approved_by IS NULL) = (approved_at IS NULL))
);
