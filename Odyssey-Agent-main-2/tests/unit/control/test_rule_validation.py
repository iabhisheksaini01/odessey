from typing import Any, Literal

import pytest
from extraction_rig import PACK
from pydantic import JsonValue, ValidationError
from repo_layout import SKILLS_DIR
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.ids import make_operation_id
from urmp_contracts.rule_scenarios import SandboxStep
from urmp_contracts.rule_validation import ApproveRuleVersion
from urmp_contracts.rules import RuleVersion, SeedRule, load_seed_rules
from urmp_control.engines.desired import GitHubMaps
from urmp_control.engines.mapping.dsl import load_map_file
from urmp_control.engines.sandbox import SandboxPlace, ScenarioError
from urmp_control.rule_validation import (
    SANDBOX_VALIDATOR,
    claimed_feature_problem,
    run_steps,
    sandbox_record,
)

pytestmark = pytest.mark.unit

# Running a learned rule's scenario (doc 10, 11.3; ADR-065).
PLACE = SandboxPlace(org="contoso-sandbox", repo="urmp-sbx-0123456789")


def rule(form: dict[str, Any] | None) -> RuleVersion:
    return RuleVersion.model_validate({
        "rule_id": "rule:x", "version": 1, "kind": "mapping", "source_signature": "x",
        "provider_pair": "azure-devops->github", "scope": "tenant:contoso-poc",
        "emit": {"proposed_ir": form} if form is not None else {},
        "lowering": "native",
        "origin": {"agent": "a", "run_id": "run_1", "model": "m", "prompt_version": "p"},
        "evidence": "e",
    })  # fmt: skip


def test_the_rule_applies_to_the_sandbox_repository_blocking() -> None:
    record = sandbox_record(rule({"entity": "push_policy", "blocked_paths": ["*.exe"]}), PLACE)
    assert record["scope"] == {"kind": "repository", "project": "urmp-sandbox",
                               "repository": PLACE.repo}  # fmt: skip
    assert (record["enforcement"], record["blocked_paths"]) == ("blocking", ["*.exe"])


def test_a_branch_policy_without_a_ref_covers_the_default_branch() -> None:
    record = sandbox_record(rule({"entity": "policy", "rule": {"kind": "x"}}), PLACE)
    assert record["ref_pattern"] == "~default_branch"


def test_a_rule_without_a_form_cannot_be_applied() -> None:
    with pytest.raises(ScenarioError, match="no form"):
        sandbox_record(rule(None), PLACE)


class Tools:
    def __init__(self, sessions: "Sessions") -> None:
        self.sessions = sessions

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.sessions.calls.append(name)
        if name in self.sessions.failing:
            return {"status": "error", "error": {"code": "PROVIDER_REJECTED", "message": "no"},
                    "ledger_id": "1"}  # fmt: skip
        return {"status": "ok", "data": {"outcome": "accepted", "org": "x"}, "ledger_id": "1"}


class Sessions:
    def __init__(self, failing: set[str]) -> None:
        self.failing = failing
        self.calls: list[str] = []
        self.principals: set[str] = set()

    def session(self, caller: Any) -> Any:
        self.principals.add(caller.principal)
        sessions = self

        class _Open:
            async def __aenter__(self) -> Tools:
                return Tools(sessions)

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Open()


def step(
    tool: str, phase: Literal["setup", "case", "teardown"], case: str | None = None, n: int = 0
) -> SandboxStep:
    op = make_operation_id(run_id="run_1", target_entity=f"{tool}:{case}:{n}", action="step")
    return SandboxStep(operation_id=op, phase=phase, case=case, tool=tool, args={})


STEPS = (
    step("create", "setup"), step("apply", "setup"),
    step("push_a", "case", "a"), step("check_a", "case", "a", 1), step("push_b", "case", "b"),
    step("delete", "teardown"),
)  # fmt: skip


async def test_steps_run_in_order_as_the_sandbox_principal() -> None:
    sessions: Any = Sessions(set())
    outcomes = await run_steps(sessions, "contoso-poc", "run_1", "sha256:" + "a" * 64, STEPS)
    assert sessions.calls == ["create", "apply", "push_a", "check_a", "push_b", "delete"]
    assert sessions.principals == {SANDBOX_VALIDATOR}
    assert outcomes[2].observed == {"outcome": "accepted"}


async def test_a_failed_setup_skips_the_cases_but_still_tears_down() -> None:
    sessions: Any = Sessions({"apply"})
    outcomes = await run_steps(sessions, "contoso-poc", "run_1", "sha256:" + "a" * 64, STEPS)
    assert sessions.calls == ["create", "apply", "delete"]
    assert outcomes[1].error == "PROVIDER_REJECTED: no"


async def test_a_failed_case_step_skips_only_the_rest_of_its_case() -> None:
    sessions: Any = Sessions({"push_a"})
    await run_steps(sessions, "contoso-poc", "run_1", "sha256:" + "a" * 64, STEPS)
    assert sessions.calls == ["create", "apply", "push_a", "push_b", "delete"]


# The proposal check against the pack's own GitHub maps (ADR-065): the live Mapping Agent once
# proposed block_reserved_names alone, which the maps cannot lower; it is sent back.
def pack_maps() -> GitHubMaps:
    folder = {p.name: p for p in PACK.map_files if p.parent.name == "canonical__github"}
    return GitHubMaps(
        repository=load_map_file(folder["repository.map.yaml"]),
        group=load_map_file(folder["group.map.yaml"]),
        policy=load_map_file(folder["policy.map.yaml"]),
        issue_type=load_map_file(folder["issue-type.map.yaml"]),
    )


MAPS = pack_maps()


def test_a_form_that_gives_no_ruleset_is_sent_back_with_the_maps_reason() -> None:
    form: JsonValue = {"entity": "push_policy", "block_reserved_names": True}
    problem = claimed_feature_problem(
        form, Lowering.EMULATED, "file_path_restriction", MAPS, PACK.version
    )
    assert problem is not None
    assert "gives no file_path_restriction rule" in problem
    assert "reserved names need a file path restriction pattern set" in problem
    assert problem.endswith("GitHub's file_path_restriction comes from blocked_paths")
    assert "sandbox:repo" not in problem


def test_a_form_with_the_paths_gives_its_rule() -> None:
    form: JsonValue = {"entity": "push_policy", "blocked_paths": ["**/CON"]}
    assert (
        claimed_feature_problem(
            form, Lowering.EMULATED, "file_path_restriction", MAPS, PACK.version
        )
        is None
    )


def test_a_form_that_gives_another_rule_is_named() -> None:
    form: JsonValue = {"entity": "push_policy", "max_path_length": 120}
    problem = claimed_feature_problem(
        form, Lowering.NATIVE, "file_path_restriction", MAPS, PACK.version
    )
    assert problem == (
        "proposed_ir gives max_file_path_length on GitHub, not file_path_restriction; "
        "GitHub's file_path_restriction comes from blocked_paths"
    )


def test_a_feature_that_is_no_ruleset_rule_is_not_checked() -> None:
    assert claimed_feature_problem({"entity": "push_policy"}, Lowering.NATIVE, "codeowners", MAPS,
                                   PACK.version) is None  # fmt: skip


# The live agent's corrected answer kept the flag beside its patterns; the patterns carry it.
def test_reserved_names_with_their_patterns_give_the_path_restriction() -> None:
    form: JsonValue = {
        "entity": "push_policy", "block_reserved_names": True,
        "blocked_paths": ["**/[cC][oO][nN]", "**/[cC][oO][mM][1-9]"],
    }  # fmt: skip
    assert (
        claimed_feature_problem(
            form, Lowering.EMULATED, "file_path_restriction", MAPS, PACK.version
        )
        is None
    )


# Doc 10, 11.4 seed rules against the pack's own maps: each mapping seed gives the rule it
# claims, except work-item linking, which needs the target's check name (not configured yet).
@pytest.mark.parametrize("seed", [s for s in load_seed_rules(SKILLS_DIR) if s.kind == "mapping"],
                         ids=lambda s: s.rule_id)  # fmt: skip
def test_each_mapping_seed_gives_the_rule_it_claims(seed: SeedRule) -> None:
    lowering = seed.emit["github_lowering"]
    assert isinstance(lowering, dict)
    feature = str(lowering["ruleset_rule"])
    problem = claimed_feature_problem(
        seed.emit["proposed_ir"], seed.lowering, feature, MAPS, PACK.version
    )
    if seed.rule_id == "rule:seed.work-item-linking":
        assert problem is not None
        assert "work_item_check" in problem
    else:
        assert problem is None


def test_rejecting_a_rule_says_why() -> None:
    with pytest.raises(ValidationError, match="needs a reason"):
        ApproveRuleVersion(rule_id="rule:x", version=1, choice="reject", by="user:a")
