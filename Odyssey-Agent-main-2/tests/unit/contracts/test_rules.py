from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from repo_layout import SKILLS_DIR
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    TRANSITIONS,
    RuleEmbedding,
    RuleHit,
    RuleMatch,
    RuleRef,
    RuleVersion,
    StoredRule,
    load_seed_rules,
)

pytestmark = pytest.mark.unit

AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def rule(**changes: Any) -> RuleVersion:
    raw: dict[str, Any] = {
        "rule_id": "rule:ado.policy.min-reviewers->github.ruleset",
        "version": 1,
        "kind": "mapping",
        "source_signature": "ado.policy:fa4e907d-c16b-4a4c-9dfa-4906e5d171dd",
        "provider_pair": "azure-devops->github",
        "scope": "tenant:contoso-poc",
        "emit": {"rule": "pull_request", "required_approving_review_count": "{count}"},
        "lowering": "native",
        "origin": {
            "agent": "mapping_agent",
            "run_id": "run_0007",
            "model": "fast",
            "prompt_version": "mapping_agent@3",
        },
        "evidence": "branch policy requiring a minimum number of reviewers",
    }
    raw.update(changes)
    return RuleVersion.model_validate(raw)


def test_ref_prints_as_id_at_version() -> None:
    assert str(RuleRef(rule_id="rule:x", version=2)) == "rule:x@2"


@pytest.mark.parametrize("scope", ["global", "tenant:contoso-poc"])
def test_scope_is_global_or_one_tenant(scope: str) -> None:
    assert rule(scope=scope).scope == scope


@pytest.mark.parametrize("scope", ["tenant:", "tenant:Contoso", "everyone", "tenant:a--b"])
def test_other_scopes_are_refused(scope: str) -> None:
    with pytest.raises(ValidationError):
        rule(scope=scope)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rule_id", "ado.policy"),
        ("version", 0),
        ("provider_pair", "azure-devops"),
        ("kind", "magic"),
        ("evidence", "x" * 4001),
    ],
)
def test_malformed_rule_is_refused(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        rule(**{field: value})


def test_approval_fields_are_set_exactly_when_approved() -> None:
    with pytest.raises(ValidationError, match="approved_by"):
        StoredRule(rule=rule(), status="approved")
    with pytest.raises(ValidationError, match="approved_by"):
        StoredRule(rule=rule(), status="pending_approval", approved_by="user:a", approved_at=AT)
    assert StoredRule(rule=rule(), status="approved", approved_by="user:a", approved_at=AT)


def test_deprecated_names_its_successor() -> None:
    with pytest.raises(ValidationError, match="deprecated_by"):
        StoredRule(rule=rule(), status="deprecated", approved_by="user:a", approved_at=AT)
    successor = RuleRef(rule_id=rule().rule_id, version=2)
    stored = StoredRule(
        rule=rule(), status="deprecated", approved_by="user:a", approved_at=AT,
        deprecated_by=successor,
    )  # fmt: skip
    assert stored.deprecated_by == successor


def test_status_only_moves_forward() -> None:
    assert TRANSITIONS["pending_validation"] == {"pending_approval", "rejected"}
    assert TRANSITIONS["approved"] == {"deprecated"}
    assert not TRANSITIONS["rejected"]
    assert not TRANSITIONS["deprecated"]


@pytest.mark.parametrize("size", [EMBED_DIMENSIONS - 1, EMBED_DIMENSIONS + 1])
def test_embedding_has_exactly_the_index_dimension(size: int) -> None:
    with pytest.raises(ValidationError):
        RuleEmbedding(
            rule_id="rule:x", version=1, model="embed", vector=(0.0,) * size,
            text_sha256="sha256:" + "a" * 64,
        )  # fmt: skip


def hit(**changes: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "rule": {"rule_id": "rule:x", "version": 1}, "lowering": "native", "emit": {"a": 1},
        "evidence": "entity: policy", "approved_by": "user:a", "passed_validations": 1,
        "failed_validations": 0,
    }  # fmt: skip
    return {**raw, **changes}


def test_hit_needs_an_approved_rule() -> None:
    with pytest.raises(ValueError, match="not approved"):
        RuleHit.of(StoredRule(rule=rule(), status="pending_approval"))


def test_what_the_model_sees_of_a_hit_has_no_approver() -> None:
    shown = RuleHit.model_validate(hit(similarity=0.8)).for_model()
    assert set(shown) == {"rule", "lowering", "emit", "evidence", "similarity"}


@pytest.mark.parametrize(
    ("outcome", "with_hit"),
    [("found", None), ("candidate", None), ("miss", {"similarity": 0.9})],
)
def test_a_match_has_a_hit_exactly_when_found_or_candidate(
    outcome: str, with_hit: dict[str, Any] | None
) -> None:
    raw: dict[str, Any] = {"outcome": outcome, "evidence_sha256": "sha256:" + "a" * 64}
    if with_hit is not None:
        raw["hit"] = hit(**with_hit)
    with pytest.raises(ValidationError, match="has a hit"):
        RuleMatch.model_validate(raw)


@pytest.mark.parametrize(("outcome", "similarity"), [("found", 0.9), ("candidate", None)])
def test_only_a_similar_match_has_a_similarity(outcome: str, similarity: float | None) -> None:
    with pytest.raises(ValidationError, match="similarity"):
        RuleMatch.model_validate({
            "outcome": outcome, "evidence_sha256": "sha256:" + "a" * 64,
            "hit": hit(similarity=similarity),
        })  # fmt: skip


def test_every_pack_seed_rule_loads_tenant_free_and_once() -> None:
    seeds = load_seed_rules(SKILLS_DIR)
    assert len({s.rule_id for s in seeds}) == len(seeds) >= 7
    assert all(s.rule_id.startswith("rule:seed.") for s in seeds)
    assert {s.kind for s in seeds} == {"mapping", "dag"}
