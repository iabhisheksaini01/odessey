from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from repo_layout import SKILLS_DIR
from urmp_contracts.errors import ConfigError
from urmp_contracts.rule_scenarios import (
    SCENARIOS_DIR,
    RuleScenario,
    ScenarioStep,
    load_scenarios,
)

pytestmark = pytest.mark.unit

# Behavioural scenarios for learned rules (doc 10, 11.3; ADR-065).


def scenario(**changes: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "scenario:example", "version": 1, "title": "t",
        "applies_to": {"github_feature": "file_path_restriction"},
        "setup": [{"create_repo": {}}, {"apply_rule": {}}],
        "cases": [{"name": "refused", "proves": "p",
                   "steps": [{"put_file": {"path": "a"}, "expect": {"outcome": "refused"}}]}],
        "teardown": [{"delete_repo": {}}],
    }  # fmt: skip
    return {**raw, **changes}


def test_a_step_is_written_as_its_action() -> None:
    step = ScenarioStep.model_validate({"put_file": {"path": "a"}, "expect": {"outcome": "x"}})
    assert (step.action, step.args, step.expect, step.actor) == (
        "put_file", {"path": "a"}, {"outcome": "x"}, "app",
    )  # fmt: skip


def test_a_step_names_one_action() -> None:
    with pytest.raises(ValidationError, match="exactly one action"):
        ScenarioStep.model_validate({"put_file": {}, "open_pr": {}})


def test_an_unknown_action_is_refused() -> None:
    with pytest.raises(ValidationError):
        ScenarioStep.model_validate({"delete_org": {}})


def test_a_case_that_expects_nothing_proves_nothing() -> None:
    case = {"name": "idle", "proves": "p", "steps": [{"put_file": {}}]}
    with pytest.raises(ValidationError, match="proves nothing"):
        RuleScenario.model_validate(scenario(cases=[case]))


def test_setup_expects_nothing() -> None:
    setup = [{"create_repo": {}, "expect": {"outcome": "created"}}]
    with pytest.raises(ValidationError, match="setup and teardown"):
        RuleScenario.model_validate(scenario(setup=setup))


def test_an_actor_a_step_uses_must_be_needed() -> None:
    step = {"create_branch": {}, "actor": "member", "expect": {"outcome": "refused"}}
    cases = [{"name": "member", "proves": "p", "steps": [step]}]
    with pytest.raises(ValidationError, match="act as member"):
        RuleScenario.model_validate(scenario(cases=cases))
    assert RuleScenario.model_validate(scenario(cases=cases, needs=["member"])).needs == ("member",)


def test_case_names_are_unique() -> None:
    case = scenario()["cases"][0]
    with pytest.raises(ValidationError, match="unique"):
        RuleScenario.model_validate(scenario(cases=[case, case]))


def test_every_pack_scenario_loads_and_proves_a_refusal() -> None:
    found = load_scenarios(SKILLS_DIR)
    assert set(found) >= {"file_path_restriction", "pull_request", "required_status_checks"}
    for feature, loaded in found.items():
        assert loaded.applies_to.github_feature == feature
        expected = [s.expect for c in loaded.cases for s in c.steps if s.expect]
        assert any(e.get("outcome") in ("refused", "blocked") for e in expected), feature
        assert [s.action for s in loaded.teardown] == ["delete_repo"], feature


def test_two_scenarios_for_one_feature_are_refused(tmp_path: Path) -> None:
    folder = tmp_path / SCENARIOS_DIR
    folder.mkdir(parents=True)
    for name in ("a", "b"):
        raw = scenario(id=f"scenario:{name}")
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(raw), "utf-8")
    with pytest.raises(ConfigError, match="already has scenario:a"):
        load_scenarios(tmp_path)


# The bar pack scenarios and the Scenario Agent's drafts both meet (ADR-065).
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"setup": [{"apply_rule": {}}]}, "creates the repository first"),
        ({"setup": [{"create_repo": {}}]}, "applies the rule"),
        ({"teardown": []}, "deleting the repository"),
        (
            {
                "cases": [
                    {
                        "name": "ok",
                        "proves": "p",
                        "steps": [{"put_file": {"path": "a"}, "expect": {"outcome": "accepted"}}],
                    }
                ]
            },
            "refuses or blocks",
        ),
    ],
)
def test_a_scenario_must_set_up_tear_down_and_prove_a_refusal(
    change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        RuleScenario.model_validate(scenario(**change))
