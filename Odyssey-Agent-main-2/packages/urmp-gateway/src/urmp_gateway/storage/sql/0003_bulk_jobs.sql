-- Bulk jobs (doc 10, 7.1; ADR-044). One row per bulk tool call of a run: the same tool and
-- arguments in the same run are the same job. attempts counts claims; each later change names
-- the attempt it claimed, so a runner whose lease ran out changes nothing.
CREATE TABLE gateway.bulk_jobs (
    job_id        text PRIMARY KEY,
    tenant        text NOT NULL,
    run_id        text NOT NULL,
    tool          text NOT NULL,
    args          jsonb NOT NULL,
    args_sha256   text NOT NULL,
    manifest_hash text NOT NULL,
    operation_id  text NOT NULL,
    state         text NOT NULL CHECK (state IN ('queued', 'running', 'succeeded', 'failed')),
    attempts      integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_until   timestamptz,
    artifact      jsonb,
    error         jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant, run_id, tool, args_sha256),
    CHECK ((state = 'succeeded') = (artifact IS NOT NULL)),
    CHECK ((state = 'failed') = (error IS NOT NULL)),
    CHECK ((state = 'running') = (lease_until IS NOT NULL))
);

CREATE INDEX bulk_jobs_claimable ON gateway.bulk_jobs (tool, state, created_at)
    WHERE state IN ('queued', 'running');
