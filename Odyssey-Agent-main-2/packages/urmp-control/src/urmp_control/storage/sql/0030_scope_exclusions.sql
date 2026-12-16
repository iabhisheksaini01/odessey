-- The objects a human left out of the migration before the plan (ADR-079), by target skill
-- entity and reconcile key, with who and why. A new choice replaces the run's set until the run
-- reads it to build the org DAG.
CREATE TABLE control.scope_exclusions (
    tenant      text NOT NULL,
    run_id      text NOT NULL,
    entity      text NOT NULL,
    target_key  text NOT NULL,
    excluded_by text NOT NULL,
    reason      text NOT NULL,
    excluded_at timestamptz NOT NULL,
    PRIMARY KEY (tenant, run_id, entity, target_key)
);
