-- Sandbox validation of learned rules (doc 10, 11.3; ADR-065). A validation is a run of its own,
-- so its writes have a run, a sealed manifest, a ledger and an audit trail like a migration's.
ALTER TABLE control.runs
    ADD COLUMN kind text NOT NULL DEFAULT 'migration'
        CHECK (kind IN ('migration', 'rule_validation'));
ALTER TABLE control.runs DROP CONSTRAINT runs_status_check;
ALTER TABLE control.runs ADD CONSTRAINT runs_status_check
    CHECK (status IN ('discovering', 'awaiting_decisions', 'validating', 'completed', 'aborted'));

ALTER TABLE control.manifests DROP CONSTRAINT manifests_kind_check;
ALTER TABLE control.manifests ADD CONSTRAINT manifests_kind_check
    CHECK (kind IN ('foundation', 'snapshot', 'plan', 'sandbox'));

-- Which rule version a validation run checks, with which scenario, who wrote the scenario
-- (the pack or the Scenario Agent) and which rule approver approved it before it ran.
CREATE TABLE control.rule_validation_runs (
    tenant           text NOT NULL,
    run_id           text NOT NULL,
    rule_id          text NOT NULL,
    version          integer NOT NULL,
    scenario         jsonb NOT NULL,
    scenario_sha256  text NOT NULL,
    origin           text NOT NULL CHECK (origin IN ('pack', 'agent')),
    approved_by      text,
    approved_at      timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id),
    FOREIGN KEY (tenant, run_id) REFERENCES control.runs (tenant, run_id),
    FOREIGN KEY (rule_id, version) REFERENCES control.rules (rule_id, version),
    CHECK ((approved_by IS NULL) = (approved_at IS NULL))
);
CREATE INDEX rule_validation_runs_by_rule ON control.rule_validation_runs (rule_id, version);
