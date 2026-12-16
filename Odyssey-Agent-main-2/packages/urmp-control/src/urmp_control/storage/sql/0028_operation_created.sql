-- Whether a succeeded write made its object, as the gateway reported it (ADR-078): a rollback
-- undoes only those. Where an operation stands, not what it was approved as, so the guard lets
-- it change.
ALTER TABLE control.execution_operations ADD COLUMN created boolean NOT NULL DEFAULT false;
