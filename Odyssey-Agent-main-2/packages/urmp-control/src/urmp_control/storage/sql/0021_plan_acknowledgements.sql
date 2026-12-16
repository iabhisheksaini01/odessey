-- The plan review's high findings each approver acknowledged (doc 10, 10.5; ADR-061).
ALTER TABLE control.manifest_approvals ADD COLUMN acknowledged text[] NOT NULL DEFAULT '{}';
