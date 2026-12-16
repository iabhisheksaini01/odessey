-- Each project's topology evidence reads (doc 10, 6.2; ADR-041), saved once all of that
-- project's reads are made, so a retried gather goes on from the next project. The first record
-- saved for a project is kept.
CREATE TABLE control.topology_reads (
    tenant      text NOT NULL,
    run_id      text NOT NULL,
    project_id  uuid NOT NULL,
    reads       jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, run_id, project_id),
    FOREIGN KEY (tenant, run_id) REFERENCES control.runs (tenant, run_id)
);
