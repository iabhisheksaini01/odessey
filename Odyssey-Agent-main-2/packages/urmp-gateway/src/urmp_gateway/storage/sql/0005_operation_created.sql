-- Whether a write made a new object (ADR-078), so a rollback undoes only what this run made.
ALTER TABLE gateway.operations ADD COLUMN created boolean NOT NULL DEFAULT false;
