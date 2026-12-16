-- Discovery's bulk reads are approved as a manifest of their own (doc 10, 7.1; ADR-044).
ALTER TABLE control.manifests DROP CONSTRAINT manifests_kind_check;
ALTER TABLE control.manifests ADD CONSTRAINT manifests_kind_check
    CHECK (kind IN ('foundation', 'snapshot'));
