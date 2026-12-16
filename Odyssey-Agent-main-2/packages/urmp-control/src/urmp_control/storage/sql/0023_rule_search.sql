-- search_existing_rule (doc 10, 11.2; ADR-064). Each rule reports its validation history:
-- failed sandbox runs as well as passed ones. A view may only gain columns at its end.
CREATE OR REPLACE VIEW control.rule_versions AS
SELECT r.rule_id, r.version, r.kind, r.source_signature, r.provider_pair, r.scope, r.emit,
       r.lowering, r.origin, r.evidence, r.status, r.approved_by, r.approved_at,
       r.deprecated_by_id, r.deprecated_by_ver,
       (SELECT count(*) FROM control.rule_validations v
        WHERE v.rule_id = r.rule_id AND v.version = r.version AND v.result = 'passed')
           AS passed_validations,
       (SELECT count(*) FROM control.rule_validations v
        WHERE v.rule_id = r.rule_id AND v.version = r.version AND v.result = 'failed')
           AS failed_validations
FROM control.rules r;

-- A proposal from the rule library is saved where the Mapping Agent's are, so a retried activity
-- returns it again; its source is the rule, not an agent.
ALTER TABLE control.agent_outputs
    DROP CONSTRAINT agent_outputs_source_check,
    ADD CONSTRAINT agent_outputs_source_check CHECK (source IN ('agent', 'fallback', 'rule'));
