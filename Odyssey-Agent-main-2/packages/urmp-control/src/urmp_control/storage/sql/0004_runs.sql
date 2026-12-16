-- Where a run and its agents' outputs live (doc 10, 5.4; ADR-038). A run row is written when
-- WF1 starts and pins its skill pack; its status follows the workflow. topology is set by the
-- topology decision (Phase 6).
CREATE TABLE control.runs (
    tenant       text NOT NULL,
    run_id       text NOT NULL,
    source       text NOT NULL,
    target       text NOT NULL,
    skill_pack   text NOT NULL,
    started_by   text NOT NULL,
    workflow_id  text NOT NULL,
    topology     text CHECK (topology IN ('A', 'B', 'C')),
    status       text NOT NULL
                 CHECK (status IN ('discovering', 'awaiting_decisions', 'completed', 'aborted')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id)
);

-- One output per agent and key in a run (state['domain_plan'] and the domain plans), saved
-- once: a retried activity or a later round finds it again.
CREATE TABLE control.agent_outputs (
    tenant         text NOT NULL,
    run_id         text NOT NULL,
    agent          text NOT NULL,
    output_key     text NOT NULL,
    source         text NOT NULL CHECK (source IN ('agent', 'fallback')),
    reason         text,
    output         jsonb NOT NULL,
    output_sha256  text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, agent, output_key),
    CHECK ((source = 'fallback') = (reason IS NOT NULL))
);
