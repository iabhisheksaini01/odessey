from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.rules import RuleNeighbour, RuleVersion, StoredRule
from urmp_contracts.settings import RuleSearchSettings
from urmp_control.engines.rule_search import (
    EVIDENCE_MAX_CHARS,
    evidence_digest,
    grade,
    rule_evidence,
)

pytestmark = pytest.mark.unit

# search_existing_rule's deciding part (doc 10, 11.2; ADR-064).
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
SEARCH = RuleSearchSettings()


def stored(rule_id: str, scope: str = "tenant:contoso-poc") -> StoredRule:
    rule = RuleVersion.model_validate({
        "rule_id": rule_id, "version": 1, "kind": "mapping", "source_signature": "ado.policy.x",
        "provider_pair": "azure-devops->github", "scope": scope,
        "emit": {"proposed_ir": {"enforcement": "blocking"}}, "lowering": "native",
        "origin": {"agent": "mapping_agent", "run_id": "run_0001", "model": "fast",
                   "prompt_version": "mapping_agent@1"},
        "evidence": "entity: policy",
    })  # fmt: skip
    return StoredRule(
        rule=rule, status="approved", approved_by="user:approver", approved_at=AT,
        passed_validations=2, failed_validations=1,
    )  # fmt: skip


def near(rule_id: str, similarity: float) -> RuleNeighbour:
    return RuleNeighbour(rule=stored(rule_id), similarity=similarity)


class TestEvidence:
    def test_names_the_entity_signature_and_settings(self) -> None:
        item: dict[str, Any] = {"settings": {"minimumApproverCount": 2, "creatorVoteCounts": False}}
        assert rule_evidence("policy", "ado.policy.min", item) == (
            "entity: policy\n"
            "signature: ado.policy.min\n"
            "settings.creatorVoteCounts: false\n"
            "settings.minimumApproverCount: 2"
        )

    def test_free_text_keeps_only_its_place(self) -> None:
        item: dict[str, Any] = {
            "createdBy": {"displayName": "Person A", "uniqueName": "a@example.invalid"}
        }
        text = rule_evidence("policy", "sig", item)
        assert "Person A" not in text
        assert "example.invalid" not in text
        assert "createdBy.displayName: text" in text

    def test_list_elements_share_one_line_per_shape(self) -> None:
        item: dict[str, Any] = {
            "scope": [{"refName": "refs/heads/a", "matchKind": "exact"}, {"refName": "x"}]
        }
        assert rule_evidence("policy", "sig", item).splitlines()[2:] == [
            "scope[].matchKind: text",
            "scope[].refName: text",
        ]

    def test_empty_values_and_nulls_are_named(self) -> None:
        item: dict[str, Any] = {"a": [], "b": {}, "c": None, "d": 1.5}
        assert rule_evidence("policy", "sig", item).splitlines()[2:] == [
            "a[]: empty",
            "b: empty",
            "c: null",
            "d: 1.5",
        ]

    def test_same_item_gives_the_same_text_whatever_the_key_order(self) -> None:
        first = rule_evidence("policy", "sig", {"a": 1, "b": True})
        assert first == rule_evidence("policy", "sig", {"b": True, "a": 1})
        assert evidence_digest(first).startswith("sha256:")

    def test_long_items_stop_at_a_whole_line_within_the_limit(self) -> None:
        item = {f"setting_{n:04d}": n for n in range(1000)}
        text = rule_evidence("policy", "sig", item)
        assert len(text) <= EVIDENCE_MAX_CHARS
        assert text.splitlines()[-1].startswith("setting_")


class TestGrade:
    def test_an_exact_rule_is_found_before_any_similar_one(self) -> None:
        match = grade("e", [stored("rule:exact")], [near("rule:near", 0.99)], SEARCH)
        assert match.outcome == "found"
        assert match.hit is not None
        assert (str(match.hit.rule), match.hit.similarity, match.examples) == (
            "rule:exact@1",
            None,
            (),
        )
        assert (match.hit.passed_validations, match.hit.failed_validations) == (2, 1)

    def test_the_first_exact_rule_wins(self) -> None:
        match = grade("e", [stored("rule:mine"), stored("rule:shared", "global")], [], SEARCH)
        assert match.hit is not None
        assert match.hit.rule.rule_id == "rule:mine"

    def test_a_rule_at_the_candidate_line_is_a_candidate(self) -> None:
        match = grade("e", [], [near("rule:a", 0.80), near("rule:b", 0.85)], SEARCH)
        assert match.outcome == "candidate"
        assert match.hit is not None
        assert (match.hit.rule.rule_id, match.hit.similarity) == ("rule:b", 0.85)
        assert [h.rule.rule_id for h in match.examples] == ["rule:a"]

    def test_rules_between_the_lines_are_examples_closest_first(self) -> None:
        found = [near("rule:a", 0.71), near("rule:b", 0.84), near("rule:c", 0.69)]
        match = grade("e", [], found, SEARCH)
        assert (match.outcome, match.hit) == ("miss", None)
        assert [h.rule.rule_id for h in match.examples] == ["rule:b", "rule:a"]

    def test_examples_are_capped(self) -> None:
        found = [near(f"rule:{n}", 0.75) for n in range(5)]
        capped = SEARCH.model_copy(update={"max_examples": 2})
        assert len(grade("e", [], found, capped).examples) == 2

    def test_nothing_close_is_a_miss(self) -> None:
        match = grade("e", [], [near("rule:far", 0.2)], SEARCH)
        assert (match.outcome, match.examples) == ("miss", ())
        assert match.evidence_sha256 == evidence_digest("e")


@pytest.mark.parametrize(("example", "candidate"), [(0.85, 0.85), (0.9, 0.85)])
def test_example_line_must_be_below_the_candidate_line(example: float, candidate: float) -> None:
    with pytest.raises(ValidationError, match="must be below"):
        RuleSearchSettings(example=example, candidate=candidate)
