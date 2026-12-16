-- The org plan's writes are a manifest too (doc 10, 10.3; ADR-059): sealed unapproved by the dry
-- run; 10.4's approval of its hash is what lets the gateway run any of them.
ALTER TABLE control.manifests DROP CONSTRAINT manifests_kind_check;
ALTER TABLE control.manifests ADD CONSTRAINT manifests_kind_check
    CHECK (kind IN ('foundation', 'snapshot', 'plan'));
