-- The reminder outbox (doc 10, 5.3; ADR-037). One row per open item per reminder, addressed to
-- the role that answers it. The Phase 15 portal and any mail sender read it and set sent_at.
CREATE TABLE control.notifications (
    tenant      text NOT NULL,
    run_id      text NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('plan', 'decision', 'rule', 'checklist')),
    item_key    text NOT NULL,
    role        text NOT NULL CHECK (role IN ('operator', 'approver', 'rule_approver')),
    reminder    integer NOT NULL CHECK (reminder > 0),
    created_at  timestamptz NOT NULL DEFAULT now(),
    sent_at     timestamptz,
    PRIMARY KEY (tenant, run_id, kind, item_key, reminder)
);
