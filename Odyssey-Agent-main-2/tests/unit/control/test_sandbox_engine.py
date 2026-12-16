from typing import Any

import pytest
from pydantic import JsonValue
from repo_layout import SKILLS_DIR
from urmp_contracts.rule_scenarios import (
    CaseResult,
    RuleScenario,
    SandboxStep,
    StepOutcome,
    load_scenarios,
)
from urmp_contracts.rules import RuleVersion
from urmp_contracts.tools.github import RulesetState
from urmp_control.engines.sandbox import (
    STEP_TOOLS,
    Lower,
    SandboxPlace,
    ScenarioError,
    judge,
    pack_scenario,
    rule_feature,
    sandbox_repo,
    sandbox_steps,
    validated_status,
)

pytestmark = pytest.mark.unit

# Sandbox validation's deciding part (doc 10, 11.3; ADR-065).
SCENARIOS = load_scenarios(SKILLS_DIR)
PLACE = SandboxPlace(org="contoso-sandbox", repo="urmp-sbx-0123456789")
RUN = "run_0042"
# A form for each feature, with the settings its scenario reads.
FORMS: dict[str, dict[str, Any]] = {
    "file_path_restriction": {"entity": "push_policy", "blocked_paths": ["**/CON", "*.exe"]},
    "max_file_size": {"entity": "push_policy", "max_file_size_bytes": 5242880},
    "max_file_path_length": {"entity": "push_policy", "max_path_length": 120},
}


def rule(feature: str, form: dict[str, Any] | None = None, **changes: Any) -> RuleVersion:
    raw: dict[str, Any] = {
        "rule_id": f"rule:{feature}", "version": 1, "kind": "mapping",
        "source_signature": f"ado.policy:{feature}", "provider_pair": "azure-devops->github",
        "scope": "tenant:contoso-poc",
        "emit": {"proposed_ir": form or FORMS.get(feature, {"entity": "policy"}),
                 "github_lowering": {"ruleset_rule": feature, "level": "repository",
                                     "target": "the item's scope"}},
        "lowering": "emulated",
        "origin": {"agent": "mapping_agent", "run_id": "run_0001", "model": "fast",
                   "prompt_version": "mapping_agent@1"},
        "evidence": "entity: push_policy",
    }  # fmt: skip
    return RuleVersion.model_validate({**raw, **changes})


# What GitHub would enforce for each feature: the parameters the lowering gives its rule.
PARAMETERS: dict[str, dict[str, Any]] = {
    "file_path_restriction": {"restricted_file_paths": ["**/CON", "*.exe"]},
    "max_file_size": {"max_file_size": 5},
    "max_file_path_length": {"max_file_path_length": 120},
    "pull_request": {"required_approving_review_count": 1, "dismiss_stale_reviews_on_push": False,
                     "require_code_owner_review": False, "require_last_push_approval": False,
                     "required_review_thread_resolution": False,
                     "allowed_merge_methods": ["squash"]},
}  # fmt: skip


def lowering(feature: str | None, parameters: dict[str, Any] | None = None) -> Lower:
    def lower(place: SandboxPlace) -> dict[str, JsonValue]:
        found = parameters if parameters is not None else PARAMETERS.get(feature or "")
        rules: list[JsonValue] = []
        if feature is not None:
            rules = [{"type": feature, **({"parameters": found} if found else {})}]
        return {"org": place.org, "scope": place.repo, "name": "urmp sandbox", "target": "push",
                "enforcement": "active", "rules": rules}  # fmt: skip

    return lower


def steps(feature: str, parameters: dict[str, Any] | None = None) -> tuple[SandboxStep, ...]:
    picked = pack_scenario(rule(feature), SCENARIOS)
    assert picked is not None
    found = rule(feature).emit["proposed_ir"]
    assert isinstance(found, dict)
    return sandbox_steps(picked, found, PLACE, RUN, lowering(feature, parameters))


@pytest.mark.parametrize("feature", sorted(SCENARIOS))
def test_every_pack_scenario_renders_for_a_rule_of_its_feature(feature: str) -> None:
    rendered = steps(feature)
    assert {s.tool for s in rendered} <= set(STEP_TOOLS.values())
    assert rendered[0].tool == "github.sandbox.create_repo"
    assert rendered[-1].tool == "github.sandbox.delete_repo"
    for step in rendered:
        assert (step.args["org"], step.args.get("repo", step.args.get("scope"))) == (
            PLACE.org, PLACE.repo,
        )  # fmt: skip
    assert len({s.operation_id for s in rendered}) == len(rendered)


def test_inputs_come_from_what_github_will_enforce() -> None:
    (refused,) = [
        s for s in steps("file_path_restriction") if s.case == "restricted_path_is_refused"
    ]
    assert refused.args["path"] == "urmp/CON"
    assert refused.expect == {"outcome": "refused"}
    (large,) = [s for s in steps("max_file_size") if s.case == "large_file_is_refused"]
    assert large.args["size_bytes"] == 6 * 1048576
    (long,) = [s for s in steps("max_file_path_length") if s.case == "long_path_is_refused"]
    assert isinstance(long.args["path"], str)
    assert len(long.args["path"]) == 121


def test_apply_rule_carries_the_lowered_ruleset() -> None:
    (applied,) = [s for s in steps("update") if s.tool == "github.rulesets.put"]
    expected = lowering("update")(PLACE)
    assert applied.args == RulesetState.model_validate(expected).model_dump(mode="json")


def test_arguments_that_break_the_tools_contract_are_refused_when_rendered() -> None:
    with pytest.raises(ScenarioError, match="size_bytes"):
        steps("max_file_size", {"max_file_size": 200})


def test_operation_ids_are_the_same_for_the_same_run() -> None:
    assert [s.operation_id for s in steps("update")] == [s.operation_id for s in steps("update")]


def test_a_rule_that_lowers_to_no_rule_of_its_feature_cannot_render() -> None:
    scenario = SCENARIOS["file_path_restriction"]
    with pytest.raises(ScenarioError, match="lowers to no file_path_restriction rule"):
        sandbox_steps(scenario, {"entity": "push_policy"}, PLACE, RUN, lowering(None))


def test_a_github_rule_missing_a_parameter_its_scenario_reads_cannot_render() -> None:
    with pytest.raises(ScenarioError, match="param restricted"):
        steps("file_path_restriction", {})


# Doc 10, 11.4 (ADR-066): a case runs only for a rule that enforces what it shows.
def cases_for(parameters: dict[str, Any]) -> dict[str, list[SandboxStep]]:
    found: dict[str, list[SandboxStep]] = {}
    for step in steps("pull_request", {**PARAMETERS["pull_request"], **parameters}):
        if step.case:
            found.setdefault(step.case, []).append(step)
    return found


def test_a_merge_method_rule_shows_a_method_it_leaves_out_is_blocked() -> None:
    found = cases_for({"required_approving_review_count": 0, "allowed_merge_methods": ["squash"]})
    assert sorted(found) == ["disallowed_merge_method_is_blocked",
                             "merge_into_open_branch_is_allowed"]  # fmt: skip
    (merge,) = found["disallowed_merge_method_is_blocked"]
    assert (merge.args["method"], merge.expect) == ("merge", {"outcome": "blocked"})


def test_a_review_count_rule_merges_by_a_method_it_allows() -> None:
    found = cases_for({"required_approving_review_count": 2, "allowed_merge_methods": ["rebase"]})
    (merge,) = found["unreviewed_merge_is_blocked"]
    assert merge.args["method"] == "rebase"
    unlimited = {"required_approving_review_count": 2, "allowed_merge_methods": None}
    (merge,) = cases_for(unlimited)["unreviewed_merge_is_blocked"]
    assert merge.args["method"] == "merge"
    assert "disallowed_merge_method_is_blocked" not in cases_for(unlimited)


def test_a_rule_no_case_can_show_waits_for_a_scenario_of_its_own() -> None:
    threads_only = {"required_approving_review_count": 0, "allowed_merge_methods": None,
                    "required_review_thread_resolution": True}  # fmt: skip
    with pytest.raises(ScenarioError, match="no case for what this rule enforces"):
        cases_for(threads_only)


def test_a_rule_without_a_scenario_for_its_feature_has_none() -> None:
    assert pack_scenario(rule("copilot_code_review"), SCENARIOS) is None
    assert rule_feature(rule("copilot_code_review")) == "copilot_code_review"


def test_a_selector_on_entity_must_match() -> None:
    narrowed = SCENARIOS["update"].model_copy(
        update={"applies_to": SCENARIOS["update"].applies_to.model_copy(update={"entity": "x"})}
    )
    assert pack_scenario(rule("update"), {"update": narrowed}) is None


def test_the_repository_name_is_fixed_by_rule_and_run() -> None:
    first = sandbox_repo(rule("update"), RUN)
    assert first == sandbox_repo(rule("update"), RUN)
    assert first != sandbox_repo(rule("update"), "run_0043")
    assert first.startswith("urmp-sbx-")


class TestJudge:
    def outcomes(
        self, rendered: tuple[SandboxStep, ...], **observed: dict[str, Any]
    ) -> list[StepOutcome]:
        return [
            StepOutcome(operation_id=s.operation_id, observed=observed.get(s.case or "", {}))
            for s in rendered
        ]

    def test_cases_pass_when_github_did_what_they_expect(self) -> None:
        rendered = steps("file_path_restriction")
        found = self.outcomes(
            rendered,
            restricted_path_is_refused={"outcome": "refused"},
            other_path_is_accepted={"outcome": "accepted"},
        )
        assert [(r.case, r.result) for r in judge(rendered, found)] == [
            ("restricted_path_is_refused", "passed"),
            ("other_path_is_accepted", "passed"),
        ]

    def test_a_case_fails_with_what_github_did_instead(self) -> None:
        rendered = steps("file_path_restriction")
        found = self.outcomes(
            rendered,
            restricted_path_is_refused={"outcome": "accepted"},
            other_path_is_accepted={"outcome": "accepted"},
        )
        first, second = judge(rendered, found)
        assert (first.result, first.why) == (
            "failed",
            "github.sandbox.put_file expected outcome=refused, saw accepted",
        )
        assert second.result == "passed"

    def test_a_failed_setup_runs_no_case(self) -> None:
        rendered = steps("file_path_restriction")
        found = [
            StepOutcome(operation_id=s.operation_id, error="NOT_FOUND: no org")
            if s.tool == "github.sandbox.create_repo"
            else StepOutcome(operation_id=s.operation_id)
            for s in rendered
        ]
        results = judge(rendered, found)
        assert {r.result for r in results} == {"not_run"}
        assert all(r.why and r.why.startswith("setup github.sandbox.create_repo") for r in results)

    def test_a_step_that_did_not_run_leaves_its_case_not_run(self) -> None:
        rendered = steps("update")
        assert {r.result for r in judge(rendered, [])} == {"not_run"}

    def test_a_case_step_whose_tool_errored_is_not_run(self) -> None:
        rendered = steps("file_path_restriction")
        found = [
            StepOutcome(operation_id=s.operation_id, error="UNAVAILABLE: github timed out")
            if s.case == "restricted_path_is_refused"
            else StepOutcome(operation_id=s.operation_id, observed={"outcome": "accepted"})
            for s in rendered
        ]
        first, second = judge(rendered, found)
        assert (first.result, first.why) == (
            "not_run",
            "github.sandbox.put_file: UNAVAILABLE: github timed out",
        )
        assert second.result == "passed"

    def test_an_expectation_seen_wrong_fails_even_after_an_earlier_error(self) -> None:
        rendered = steps("file_path_restriction")
        found = [
            StepOutcome(operation_id=s.operation_id, error="UNAVAILABLE: github timed out")
            if s.case == "other_path_is_accepted"
            else StepOutcome(operation_id=s.operation_id, observed={"outcome": "accepted"})
            for s in rendered
        ]
        assert [r.result for r in judge(rendered, found)] == ["failed", "not_run"]


def case(result: str, why: str | None = None) -> CaseResult:
    return CaseResult.model_validate({"case": f"c-{result}", "result": result, "why": why})


class TestValidatedStatus:
    def test_every_case_passed_waits_for_a_rule_approver(self) -> None:
        assert validated_status([case("passed"), case("passed")]) == ("pending_approval", None)

    def test_a_case_that_saw_github_do_otherwise_rejects(self) -> None:
        found = [case("failed", "saw accepted"), case("not_run", "setup x: 422")]
        assert validated_status(found) == ("rejected", None)

    def test_a_case_that_did_not_run_leaves_the_rule_waiting_with_why(self) -> None:
        status, why = validated_status([case("passed"), case("not_run", "setup x: 422")])
        assert status == "pending_validation"
        assert why is not None
        assert why.startswith("1 of 2 cases did not run")

    def test_no_case_at_all_proves_nothing(self) -> None:
        assert validated_status([])[0] == "pending_validation"


def test_a_scenario_with_unrendered_arguments_is_refused() -> None:
    broken = RuleScenario.model_validate({
        "id": "scenario:broken", "version": 1, "title": "t",
        "applies_to": {"github_feature": "update"},
        "setup": [{"create_repo": {}}, {"apply_rule": {}}], "teardown": [{"delete_repo": {}}],
        "cases": [{"name": "c", "proves": "p",
                   "steps": [{"put_file": {"path": "$.rule.missing"},
                              "expect": {"outcome": "refused"}}]}],
    })  # fmt: skip
    with pytest.raises(
        ScenarioError, match=r"case c step 1 \(put_file\): path rendered to nothing"
    ):
        sandbox_steps(broken, {"entity": "policy"}, PLACE, RUN, lowering("update"))


def test_a_ruleset_with_bypass_teams_waits_for_a_second_account() -> None:
    def with_teams(place: SandboxPlace) -> dict[str, JsonValue]:
        return {**lowering("update")(place), "bypass_teams": ["release-team"]}

    with pytest.raises(ScenarioError, match="1 teams bypass it"):
        sandbox_steps(SCENARIOS["update"], {"entity": "policy"}, PLACE, RUN, with_teams)
