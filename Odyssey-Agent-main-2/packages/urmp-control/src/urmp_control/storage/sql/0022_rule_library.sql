-- The rule library (doc 10, 11.1; ADR-063): rules agents proposed and humans approved after a
-- sandbox run, so the next migration needs less AI. A version's content never changes; status
-- only moves forward; approval needs a passed validation of that version; validations are
-- append-only. The database enforces all of it, not only the code.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE control.rules (
    rule_id            text NOT NULL,
    version            integer NOT NULL CHECK (version >= 1),
    kind               text NOT NULL
                       CHECK (kind IN ('mapping', 'permission', 'process', 'pipeline', 'dag')),
    source_signature   text NOT NULL,
    provider_pair      text NOT NULL CHECK (provider_pair ~ '^[a-z0-9-]+->[a-z0-9-]+$'),
    scope              text NOT NULL
                       CHECK (scope ~ '^(global|tenant:[a-z0-9]+(-[a-z0-9]+)*)$'),
    emit               jsonb NOT NULL,
    lowering           text NOT NULL CHECK (lowering IN ('native', 'emulated', 'kept', 'gap')),
    origin             jsonb NOT NULL,
    evidence           text NOT NULL,
    status             text NOT NULL DEFAULT 'pending_validation'
                       CHECK (status IN ('pending_validation', 'pending_approval', 'approved',
                                         'rejected', 'deprecated')),
    approved_by        text,
    approved_at        timestamptz,
    deprecated_by_id   text,
    deprecated_by_ver  integer,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (rule_id, version),
    FOREIGN KEY (deprecated_by_id, deprecated_by_ver) REFERENCES control.rules (rule_id, version),
    CHECK ((status IN ('approved', 'deprecated')) = (approved_by IS NOT NULL)),
    CHECK ((approved_by IS NULL) = (approved_at IS NULL)),
    CHECK ((status = 'deprecated') = (deprecated_by_id IS NOT NULL)),
    CHECK ((deprecated_by_id IS NULL) = (deprecated_by_ver IS NULL))
);
-- Exact search: by signature and provider pair, then scope.
CREATE INDEX rules_by_signature ON control.rules (source_signature, provider_pair, scope);

CREATE TABLE control.rule_validations (
    rule_id         text NOT NULL,
    version         integer NOT NULL,
    sandbox_run_id  text NOT NULL,
    scenario        text NOT NULL,
    result          text NOT NULL CHECK (result IN ('passed', 'failed')),
    evidence_ref    text,
    validated_at    timestamptz NOT NULL,
    PRIMARY KEY (rule_id, version, sandbox_run_id, scenario),
    FOREIGN KEY (rule_id, version) REFERENCES control.rules (rule_id, version)
);

-- A rule version with how many sandbox scenarios it passed: what the store reads.
CREATE VIEW control.rule_versions AS
SELECT r.rule_id, r.version, r.kind, r.source_signature, r.provider_pair, r.scope, r.emit,
       r.lowering, r.origin, r.evidence, r.status, r.approved_by, r.approved_at,
       r.deprecated_by_id, r.deprecated_by_ver,
       (SELECT count(*) FROM control.rule_validations v
        WHERE v.rule_id = r.rule_id AND v.version = r.version AND v.result = 'passed')
           AS passed_validations
FROM control.rules r;

-- One vector per rule version and embed model: a model change re-embeds without losing history.
CREATE TABLE control.rule_embeddings (
    rule_id     text NOT NULL,
    version     integer NOT NULL,
    model       text NOT NULL,
    embedding   vector(1024) NOT NULL,
    text_hash   text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (rule_id, version, model),
    FOREIGN KEY (rule_id, version) REFERENCES control.rules (rule_id, version)
);
CREATE INDEX rule_embeddings_hnsw ON control.rule_embeddings
    USING hnsw (embedding vector_cosine_ops);

-- A version's content is fixed; only status, approval and deprecation change, and status only
-- along pending_validation -> pending_approval -> approved -> deprecated (or -> rejected).
CREATE FUNCTION control.rules_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'rule versions are never deleted; deprecate them' USING ERRCODE = 'P0001';
    END IF;
    IF (NEW.rule_id, NEW.version, NEW.kind, NEW.source_signature, NEW.provider_pair, NEW.scope,
        NEW.emit, NEW.lowering, NEW.origin, NEW.evidence, NEW.created_at)
       IS DISTINCT FROM
       (OLD.rule_id, OLD.version, OLD.kind, OLD.source_signature, OLD.provider_pair, OLD.scope,
        OLD.emit, OLD.lowering, OLD.origin, OLD.evidence, OLD.created_at) THEN
        RAISE EXCEPTION 'rule % version % is immutable; store a new version', OLD.rule_id,
            OLD.version USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'pending_validation' AND NEW.status IN ('pending_approval', 'rejected'))
        OR (OLD.status = 'pending_approval' AND NEW.status IN ('approved', 'rejected'))
        OR (OLD.status = 'approved' AND NEW.status = 'deprecated')) THEN
        RAISE EXCEPTION 'rule % version % cannot go from % to %', OLD.rule_id, OLD.version,
            OLD.status, NEW.status USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status = 'approved' AND OLD.status <> 'approved' AND NOT EXISTS (
        SELECT 1 FROM control.rule_validations v
        WHERE v.rule_id = NEW.rule_id AND v.version = NEW.version AND v.result = 'passed') THEN
        RAISE EXCEPTION 'rule % version % has no passed validation', NEW.rule_id, NEW.version
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER rules_guard BEFORE UPDATE OR DELETE ON control.rules
    FOR EACH ROW EXECUTE FUNCTION control.rules_guard();

CREATE FUNCTION control.rule_validations_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'rule validations are append-only' USING ERRCODE = 'P0001';
END;
$$;
CREATE TRIGGER rule_validations_append_only BEFORE UPDATE OR DELETE ON control.rule_validations
    FOR EACH ROW EXECUTE FUNCTION control.rule_validations_append_only();
