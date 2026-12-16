from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from urmp_contracts.mapping_proposals import DecidedMapping, MappingProposal, ProposedMapping
from urmp_contracts.mapping_run import MappingIssue, UnmappedItem, unmapped_id
from urmp_contracts.rules import RuleVersion, StoredRule
from urmp_control.engines.rule_learning import (
    form_evidence,
    learned_rule,
    promoted_rule,
    rule_id_for,
    tenant_values,
    unlearnable,
    version_for,
)

pytestmark = pytest.mark.unit

# generate_rule (doc 10, 11.3; ADR-065): an approved pending rule becomes a rule version.
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
EMITTED: dict[str, Any] = {"scope": {"kind": "project", "project": "a"}, "enforcement": "blocking"}
ISSUE = MappingIssue(item_key="item_" + "a" * 24, kind="unmapped",
                     source_signature="ado.policy:db2b9b4c", item={"type_id": "t"},
                     emitted=EMITTED)  # fmt: skip
ITEM = UnmappedItem(id=unmapped_id("inv_0123456789abcdef01234567", ISSUE.item_key),
                    invocation_id="inv_0123456789abcdef01234567",
                    skill="azure-devops/code.push-policy@0.1.0", entity="push_policy",
                    issue=ISSUE)  # fmt: skip


def decided(
    status: Literal["rejected", "approved", "pending_rule"] = "pending_rule", **changes: Any
) -> DecidedMapping:
    proposal: dict[str, Any] = {
        "source_signature": ISSUE.source_signature,
        "proposed_ir": {**EMITTED, "blocked_paths": ["**/CON"]},
        "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                            "target": "repositories of project a"},
        "lowering": "emulated", "confidence": 0.78, "evidence": ["github/code.ruleset"],
        "reason": "Path restrictions emulate reserved names.",
    }  # fmt: skip
    proposed = ProposedMapping(item=ITEM.ref(),
                               proposal=MappingProposal.model_validate({**proposal, **changes}),
                               source="agent")  # fmt: skip
    return DecidedMapping(proposed=proposed, decision_id="dec:mapping:x", status=status)


def learn(mapping: DecidedMapping, version: int = 1) -> RuleVersion:
    return learned_rule(
        mapping, entity="push_policy", emitted=EMITTED, tenant="contoso-poc", run_id="run_0007",
        provider_pair="azure-devops->github", prompt_version="mapping_agent@1",
        model_alias="reasoning", evidence="entity: push_policy", version=version,
    )  # fmt: skip


def test_the_form_is_the_constructs_own_fields_with_its_type() -> None:
    rule = learn(decided())
    assert rule.emit["proposed_ir"] == {"entity": "push_policy", "blocked_paths": ["**/CON"]}
    assert rule.rule_id == "rule:ado.policy:db2b9b4c"
    assert (rule.scope, rule.lowering, rule.origin.prompt_version) == (
        "tenant:contoso-poc", "emulated", "mapping_agent@1",
    )  # fmt: skip


def test_only_an_approved_pending_rule_with_a_form_is_learned() -> None:
    assert unlearnable(decided()) is None
    assert "approved" in str(unlearnable(decided("approved")))
    gap = decided(proposed_ir=None, github_lowering=None, lowering="gap", evidence=[])
    assert "no form" in str(unlearnable(gap))


def test_the_same_meaning_reuses_its_version_whoever_learned_it() -> None:
    first = learn(decided())
    stored = [StoredRule(rule=first, status="pending_validation")]
    again = first.model_copy(update={"origin": first.origin.model_copy(update={"run_id": "run_9"})})
    assert version_for(again, stored) == first


def test_another_form_is_the_next_version() -> None:
    first = learn(decided())
    other = learn(decided(proposed_ir={**EMITTED, "blocked_paths": ["**/AUX"]}))
    assert version_for(other, [StoredRule(rule=first, status="rejected")]).version == 2


# A version validated again is stored as the next with the same meaning (ADR-066): the newest
# one stands for it, not the rejected one before it.
def test_the_newest_version_of_a_meaning_is_reused() -> None:
    first = learn(decided())
    second = first.model_copy(update={"version": 2})
    stored = [StoredRule(rule=first, status="rejected"),
              StoredRule(rule=second, status="pending_validation")]  # fmt: skip
    assert version_for(first, stored).version == 2


def test_rule_ids_keep_only_allowed_characters() -> None:
    assert rule_id_for("ado.policy:a b{c}") == "rule:ado.policy:a-b{c}"


# Promotion to global (doc 10, 11.4; ADR-066).
def test_a_rule_holding_a_tenant_name_anywhere_is_found_out() -> None:
    lowering = {"ruleset_rule": "file_path_restriction", "level": "organization",
                "target": "repositories of project Payments"}  # fmt: skip
    rule = learn(decided(github_lowering=lowering))
    assert tenant_values(rule, {"PAYMENTS", "Checkout", "ab"}) == ["PAYMENTS"]


def test_a_clean_rule_holds_no_tenant_names() -> None:
    assert tenant_values(learn(decided()), {"Payments", "Checkout"}) == []


def test_the_global_version_keeps_the_meaning_and_rebuilds_the_evidence() -> None:
    source = learn(decided()).model_copy(update={"evidence": "text the tenant wrote"})
    promoted = promoted_rule(source, 3)
    assert (promoted.scope, promoted.version, promoted.emit) == ("global", 3, source.emit)
    assert promoted.evidence == form_evidence(source.kind, source.source_signature, source.emit)
    assert "the tenant wrote" not in promoted.evidence
