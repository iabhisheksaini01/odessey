-- An action job's checkpoint (doc 10, 12.3; ADR-070): what its attempts saved, such as a GEI
-- migration id, so a later attempt resumes the work instead of starting it again. Only the
-- attempt that holds the job may change it.
ALTER TABLE gateway.bulk_jobs ADD COLUMN progress jsonb NOT NULL DEFAULT '{}'::jsonb;
