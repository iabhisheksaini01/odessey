-- What the Mapping Agent needs from a queued item (doc 10, 8.2; ADR-052): the arguments of the
-- call that returned it, what the matching rules built, and the record a map's unmapped form
-- made of it. A queued item moves to proposed once the agent's proposal is saved.
ALTER TABLE control.mapping_queue ADD COLUMN call jsonb NOT NULL DEFAULT '{}';
ALTER TABLE control.mapping_queue ADD COLUMN emitted jsonb NOT NULL DEFAULT '{}';
ALTER TABLE control.mapping_queue ADD COLUMN record_id text;
ALTER TABLE control.mapping_queue DROP CONSTRAINT mapping_queue_status_check;
ALTER TABLE control.mapping_queue ADD CONSTRAINT mapping_queue_status_check
    CHECK (status IN ('queued', 'proposed'));
