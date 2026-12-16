-- Plan approvals (doc 10, 10.4; ADR-060): each approver's answer to a plan manifest. A plan may
-- need more than one approver; the manifest is marked approved, which is what the gateway reads,
-- only once enough distinct approvers have approved and nobody sent it back.
CREATE TABLE control.manifest_approvals (
    manifest_hash  text NOT NULL REFERENCES control.manifests (manifest_hash),
    approver       text NOT NULL,
    choice         text NOT NULL CHECK (choice IN ('approve', 'send_back')),
    reason         text,
    answered_at    timestamptz NOT NULL,
    PRIMARY KEY (manifest_hash, approver),
    CHECK (choice = 'approve' OR reason IS NOT NULL)
);
