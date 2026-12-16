-- A set extracted from a bulk snapshot (doc 10, 7.1; ADR-044). Like the extractor's sets, it
-- has no prompt and no model.
ALTER TABLE control.entity_sets DROP CONSTRAINT entity_sets_source_check;
ALTER TABLE control.entity_sets ADD CONSTRAINT entity_sets_source_check
    CHECK (source IN ('agent', 'fallback', 'extractor', 'bulk'));
ALTER TABLE control.entity_sets DROP CONSTRAINT entity_sets_check1;
ALTER TABLE control.entity_sets ADD CONSTRAINT entity_sets_no_model_check
    CHECK ((source IN ('extractor', 'bulk')) = (prompt_version IS NULL AND model_alias IS NULL));
