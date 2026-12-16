-- Records an engine derives from other records, such as effective access and compiled grants
-- (doc 10, 8.4; ADR-054). Like the extractor's sets, they have no prompt and no model.
ALTER TABLE control.entity_sets DROP CONSTRAINT entity_sets_source_check;
ALTER TABLE control.entity_sets ADD CONSTRAINT entity_sets_source_check
    CHECK (source IN ('agent', 'fallback', 'extractor', 'bulk', 'derived'));
ALTER TABLE control.entity_sets DROP CONSTRAINT entity_sets_no_model_check;
ALTER TABLE control.entity_sets ADD CONSTRAINT entity_sets_no_model_check
    CHECK ((source IN ('extractor', 'bulk', 'derived')) = (prompt_version IS NULL AND model_alias IS NULL));
