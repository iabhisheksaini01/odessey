from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.mapping_proposals import (
    DecidedMapping,
    MappingProposal,
    ProposedMapping,
    proposal_problems,
    rule_proposal,
)
from urmp_contracts.mapping_run import MappingIssue, UnmappedItem, unmapped_id
from urmp_contracts.rules import RuleMatch

pytestmark = pytest.mark.unit

# Doc 10, 8.2 (ADR-052): the doc's reserved-names example on a push policy.
SIGNATURE = "ado.policy.push"
INVOCATION = "inv_0123456789abcdef01234567"
ISSUE = MappingIssue(
    item_key="item_" + "a" * 24, kind="unmapped", source_signature=SIGNATURE,
    item={"type_id": "t"}, call={"project": "project-a"},
    emitted={"scope": {"kind": "project", "project": "project-a"}, "enforcement": "blocking"},
)  # fmt: skip
ITEM = UnmappedItem(
    id=unmapped_id(INVOCATION, ISSUE.item_key), invocation_id=INVOCATION,
    skill="azure-devops/code.push-policy@0.1.0", entity="push_policy", issue=ISSUE,
)  # fmt: skip
PATTERNS = ["**/CON", "**/PRN", "**/AUX", "**/NUL"]


def proposal(**changes: Any) -> MappingProposal:
    base: dict[str, Any] = {
        "source_signature": SIGNATURE,
        "proposed_ir": {**ISSUE.emitted, "blocked_paths": PATTERNS},
        "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                            "target": "repositories of project-a"},
        "lowering": "emulated",
        "caveats": ["glob coverage is approximate"],
        "confidence": 0.78,
        "evidence": ["github/code.ruleset: push rules"],
        "reason": "Reserved names become a file path restriction.",
    }  # fmt: skip
    return MappingProposal.model_validate({**base, **changes})


def problems(**changes: Any) -> list[str]:
    return proposal_problems(
        proposal(**changes), ITEM, tenant="contoso-poc", provider="azure-devops"
    )


def test_the_doc_example_is_a_valid_push_policy() -> None:
    assert problems() == []


def test_a_form_the_canonical_model_refuses_is_a_problem() -> None:
    (problem,) = problems(proposed_ir={"blocked_paths": PATTERNS})
    assert problem.startswith("proposed_ir is not a valid push_policy")


def test_a_form_of_another_type_is_a_problem() -> None:
    assert problems(proposed_ir={"entity": "policy"}) == ["proposed_ir must be a push_policy"]


def test_the_signature_must_be_the_items() -> None:
    assert problems(source_signature="other") == [f"source_signature must be {SIGNATURE}"]


def test_a_carried_lowering_needs_a_form_and_a_github_lowering() -> None:
    with pytest.raises(ValidationError, match="proposed_ir and github_lowering"):
        proposal(github_lowering=None)


def test_a_gap_has_no_github_lowering() -> None:
    with pytest.raises(ValidationError, match="gap"):
        proposal(lowering="gap")


def test_a_proposed_form_cites_evidence() -> None:
    with pytest.raises(ValidationError, match="evidence"):
        proposal(evidence=[])


@pytest.mark.parametrize(
    ("confidence", "lowering", "sandbox"),
    [(0.78, "emulated", True), (0.9, "emulated", True), (0.8, "native", True),
     (0.85, "native", False)],
)  # fmt: skip
def test_low_confidence_or_emulated_needs_the_sandbox(
    confidence: float, lowering: str, sandbox: bool
) -> None:
    assert proposal(confidence=confidence, lowering=lowering).needs_sandbox() is sandbox


def test_an_approved_proposal_that_needs_the_sandbox_is_a_pending_rule() -> None:
    proposed = ProposedMapping(item=ITEM.ref(), proposal=proposal(), source="agent")
    assert DecidedMapping.of(proposed, "dec:mapping:x", approved=True).status == "pending_rule"
    sure = ProposedMapping(
        item=ITEM.ref(), proposal=proposal(confidence=0.9, lowering="native"), source="agent"
    )
    assert DecidedMapping.of(sure, "dec:mapping:x", approved=True).status == "approved"
    assert DecidedMapping.of(sure, "dec:mapping:x", approved=False).status == "rejected"


def test_an_unmapped_item_must_be_unmapped() -> None:
    failed = ISSUE.model_copy(update={"kind": "mapping_failed"})
    with pytest.raises(ValidationError, match="only an unmapped item"):
        UnmappedItem(id=ITEM.id, invocation_id=INVOCATION, skill=ITEM.skill, entity="push_policy",
                     issue=failed)  # fmt: skip


# The workflow carries a reference; the source item stays in the store (ADR-052).
def test_a_reference_names_the_item_without_its_source_data() -> None:
    ref = ITEM.ref()
    assert (ref.id, ref.item_key, ref.entity, ref.source_signature) == (
        ITEM.id, ISSUE.item_key, "push_policy", SIGNATURE,
    )  # fmt: skip
    assert "item" not in ref.model_dump()


# Proposals from the rule library (doc 10, 11.2; ADR-064).
RULE_EMIT: dict[str, Any] = {
    "proposed_ir": {"blocked_paths": PATTERNS},
    "github_lowering": {"ruleset_rule": "file_path_restriction", "level": "organization",
                        "target": "repositories in the item's scope"},
}  # fmt: skip


def match(outcome: str, similarity: float | None = None, **changes: Any) -> RuleMatch:
    hit = {
        "rule": {"rule_id": "rule:push.reserved", "version": 2}, "lowering": "emulated",
        "emit": RULE_EMIT, "evidence": "entity: push_policy", "similarity": similarity,
        "approved_by": "user:approver", "passed_validations": 3, "failed_validations": 1,
    }  # fmt: skip
    return RuleMatch.model_validate(
        {"outcome": outcome, "evidence_sha256": "sha256:" + "a" * 64, "hit": hit, **changes}
    )


def by_rule(found: RuleMatch) -> ProposedMapping:
    return ProposedMapping(
        item=ITEM.ref(), proposal=rule_proposal(found, ITEM), source="rule", rule=found
    )


def test_a_found_rule_proposes_its_form_with_full_confidence() -> None:
    made = rule_proposal(match("found"), ITEM)
    assert (made.confidence, made.lowering, made.evidence) == (
        1.0, "emulated", ("rule:push.reserved@2",),
    )  # fmt: skip
    assert "3 sandbox validations" in made.reason
    assert proposal_problems(made, ITEM, tenant="contoso-poc", provider="azure-devops") == []


def test_a_candidate_proposes_with_its_similarity() -> None:
    made = rule_proposal(match("candidate", 0.91), ITEM)
    assert made.confidence == 0.91
    assert "needs one here" in made.reason


def test_an_emit_that_is_not_a_mapping_is_refused() -> None:
    broken = match("found").model_copy(deep=True)
    assert broken.hit is not None
    broken.hit.emit["github_lowering"] = {"ruleset_rule": "x"}
    with pytest.raises(ValidationError):
        rule_proposal(broken, ITEM)


def test_an_approved_found_rule_does_not_wait_for_the_sandbox() -> None:
    decided = DecidedMapping.of(by_rule(match("found")), "dec:mapping:a", approved=True)
    assert decided.status == "approved"


def test_an_approved_candidate_waits_for_its_sandbox_run() -> None:
    decided = DecidedMapping.of(by_rule(match("candidate", 0.99)), "dec:mapping:a", approved=True)
    assert decided.status == "pending_rule"


def test_source_is_rule_exactly_when_a_rule_proposed() -> None:
    with pytest.raises(ValidationError, match="source is rule"):
        ProposedMapping(item=ITEM.ref(), proposal=proposal(), source="rule")
    with pytest.raises(ValidationError, match="source is rule"):
        ProposedMapping(item=ITEM.ref(), proposal=proposal(), source="agent", rule=match("found"))
    aside = match("found", set_aside="its form does not fit")
    assert ProposedMapping(item=ITEM.ref(), proposal=proposal(), source="agent", rule=aside)


def test_a_rule_form_takes_the_items_own_scope() -> None:
    learned = match("found")
    assert learned.hit is not None
    learned.hit.emit["proposed_ir"] = {
        "blocked_paths": list(PATTERNS), "scope": {"kind": "project", "project": "elsewhere"},
    }  # fmt: skip
    made = rule_proposal(learned, ITEM)
    assert made.proposed_ir == {**ISSUE.emitted, "blocked_paths": PATTERNS}


# Doc 10, 11.4 (ADR-066): the plan pins the library rule an approved mapping used as is.
def test_an_approved_found_rule_is_pinned() -> None:
    approved = DecidedMapping.of(by_rule(match("found")), "dec:mapping:a", approved=True)
    assert str(approved.pinned_rule()) == "rule:push.reserved@2"


def test_a_candidate_or_an_agent_proposal_pins_nothing() -> None:
    candidate = DecidedMapping.of(by_rule(match("candidate", 0.9)), "dec:mapping:a", approved=True)
    agent = DecidedMapping.of(
        ProposedMapping(item=ITEM.ref(), proposal=proposal(), source="agent"), "dec:mapping:b",
        approved=True,
    )  # fmt: skip
    rejected = DecidedMapping.of(by_rule(match("found")), "dec:mapping:c", approved=False)
    assert (candidate.pinned_rule(), agent.pinned_rule(), rejected.pinned_rule()) == (
        None, None, None,
    )  # fmt: skip
