-- A rollback is a manifest of its own, approved by the approver who asks for it (doc 10, 12.4;
-- ADR-078).
ALTER TABLE control.manifests DROP CONSTRAINT manifests_kind_check;
ALTER TABLE control.manifests ADD CONSTRAINT manifests_kind_check
    CHECK (kind IN ('foundation', 'snapshot', 'plan', 'sandbox', 'rollback'));
