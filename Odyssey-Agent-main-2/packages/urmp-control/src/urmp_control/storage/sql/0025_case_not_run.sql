-- A sandbox case that never tested the behaviour (a setup or tool error) is recorded as not_run:
-- it neither passes nor rejects the rule, which waits for another validation (doc 10, 11.4;
-- ADR-066).
ALTER TABLE control.rule_validations DROP CONSTRAINT rule_validations_result_check;
ALTER TABLE control.rule_validations ADD CONSTRAINT rule_validations_result_check
    CHECK (result IN ('passed', 'failed', 'not_run'));
