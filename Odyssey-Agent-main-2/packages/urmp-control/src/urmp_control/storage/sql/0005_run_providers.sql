-- What a run talks to (doc 10, 6.1; ADR-040): the provider resolution, saved once when WF1
-- resolves its providers, before any agent runs. A retry or a restart of the run reads it back.
ALTER TABLE control.runs ADD COLUMN providers jsonb;
