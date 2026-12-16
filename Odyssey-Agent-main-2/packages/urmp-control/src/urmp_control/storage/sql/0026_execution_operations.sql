-- The operations of an approved plan as execution runs them (doc 10, 12.1; ADR-067). Seal stores
-- each operation's arguments once, under its manifest; what was approved is what runs. Only the
-- status and what an operation ended with change, and the status only moves forward. The
-- database enforces it, not only the code.
CREATE TABLE control.execution_operations (
    tenant         text NOT NULL,
    run_id         text NOT NULL,
    manifest_hash  text NOT NULL REFERENCES control.manifests (manifest_hash),
    operation_id   text NOT NULL,
    level          integer NOT NULL CHECK (level BETWEEN 0 AND 11),
    tool           text NOT NULL,
    args           jsonb NOT NULL,
    args_sha256    text NOT NULL,
    body_sha256    text,
    depends_on     jsonb NOT NULL,
    compensation   jsonb,
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'ambiguous',
                                     'skipped', 'escalated')),
    output         jsonb,
    ledger_id      text,
    error          text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (manifest_hash, operation_id),
    FOREIGN KEY (tenant, run_id) REFERENCES control.runs (tenant, run_id),
    CHECK (status <> 'succeeded' OR output IS NOT NULL),
    CHECK (status <> 'failed' OR error IS NOT NULL)
);
CREATE INDEX execution_operations_by_run ON control.execution_operations (tenant, run_id);

CREATE FUNCTION control.execution_operations_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'execution operations are never deleted' USING ERRCODE = 'P0001';
    END IF;
    IF (NEW.tenant, NEW.run_id, NEW.manifest_hash, NEW.operation_id, NEW.level, NEW.tool,
        NEW.args, NEW.args_sha256, NEW.body_sha256, NEW.depends_on, NEW.compensation,
        NEW.created_at)
       IS DISTINCT FROM
       (OLD.tenant, OLD.run_id, OLD.manifest_hash, OLD.operation_id, OLD.level, OLD.tool,
        OLD.args, OLD.args_sha256, OLD.body_sha256, OLD.depends_on, OLD.compensation,
        OLD.created_at) THEN
        RAISE EXCEPTION 'operation % is approved as it is; seal a new plan to change it',
            OLD.operation_id USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'pending' AND NEW.status IN ('running', 'skipped', 'escalated'))
        OR (OLD.status = 'running' AND NEW.status IN ('succeeded', 'failed', 'ambiguous'))
        OR (OLD.status = 'ambiguous' AND NEW.status IN ('succeeded', 'failed'))
        OR (OLD.status = 'failed' AND NEW.status IN ('running', 'escalated'))) THEN
        RAISE EXCEPTION 'operation % cannot go from % to %', OLD.operation_id, OLD.status,
            NEW.status USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER execution_operations_guard BEFORE UPDATE OR DELETE
    ON control.execution_operations
    FOR EACH ROW EXECUTE FUNCTION control.execution_operations_guard();
