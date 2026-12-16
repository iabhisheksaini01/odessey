-- A failed operation may also be skipped, as a human decides during execution (doc 10, 12.2;
-- ADR-068). The rest of the guard is as 0026 made it.
CREATE OR REPLACE FUNCTION control.execution_operations_guard() RETURNS trigger LANGUAGE plpgsql AS $$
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
        OR (OLD.status = 'failed' AND NEW.status IN ('running', 'skipped', 'escalated'))) THEN
        RAISE EXCEPTION 'operation % cannot go from % to %', OLD.operation_id, OLD.status,
            NEW.status USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;
