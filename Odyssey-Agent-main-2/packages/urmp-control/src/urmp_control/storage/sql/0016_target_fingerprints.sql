-- The target snapshot's fingerprints (doc 10, 9.1; ADR-055): one row per object found in the
-- target organization, keyed by the target skill's identity fields, with the line of the
-- snapshot artifact that holds the object. The reconciler (9.2) looks one up without reading
-- the whole artifact.
CREATE TABLE control.target_fingerprints (
    tenant       text NOT NULL,
    run_id       text NOT NULL,
    entity       text NOT NULL,
    target_key   text NOT NULL,
    fingerprint  text NOT NULL,
    line         integer NOT NULL CHECK (line >= 0),
    PRIMARY KEY (tenant, run_id, entity, target_key)
);
