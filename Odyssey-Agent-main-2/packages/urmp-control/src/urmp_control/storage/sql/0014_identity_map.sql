-- The identity map (doc 10, 8.3; ADR-053): each source identity's settled fate on the target, by
-- tenant, reused by the tenant's next run as its first resolution step. It holds logins, roles
-- and teams, never an address. A later run's settled link for the same identity replaces it.
CREATE TABLE control.identity_map (
    tenant       text NOT NULL,
    identity_id  text NOT NULL,
    run_id       text NOT NULL,
    link         jsonb NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, identity_id)
);
