from typing import Any

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from pydantic import JsonValue
from repo_layout import SKILLS_DIR
from urmp_contracts.canonical.entity import Lowering
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.rule_scenarios import ScenarioDraft, ScenarioTask, load_scenarios
from urmp_contracts.rules import RuleRef
from urmp_contracts.settings import AgentLimits
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.scenario_writer import (
    RULE_ORIGIN,
    SCENARIO_WRITER,
    draft_problems,
    scenario_writer_spec,
)
from urmp_control.agents.template import AgentResult, AgentRun, build_agent_graph
from urmp_control.engines.sandbox import SandboxPlace
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The Scenario Agent (doc 10, 11.3; ADR-065), on a rule whose feature has no pack scenario.
SCENARIOS = load_scenarios(SKILLS_DIR)
PROMPT = get_prompt(PACK, SCENARIO_WRITER)
TASK = ScenarioTask(
    rule=RuleRef(rule_id="rule:ado.policy:x", version=1), github_feature="max_file_path_length",
    lowering=Lowering.NATIVE, form={"entity": "push_policy", "max_path_length": 120},
    github_lowering={"ruleset_rule": "max_file_path_length"},
    example=SCENARIOS["file_path_restriction"],
)  # fmt: skip


def lower(place: SandboxPlace) -> dict[str, JsonValue]:
    rule: JsonValue = {"type": "max_file_path_length", "parameters": {"max_file_path_length": 120}}
    return {"org": place.org, "scope": place.repo, "name": "urmp sandbox", "target": "push",
            "enforcement": "active", "rules": [rule]}  # fmt: skip


def lowers_to_nothing(place: SandboxPlace) -> dict[str, JsonValue]:
    return {**lower(place), "rules": []}


def draft(**changes: Any) -> JsonObject:
    scenario = SCENARIOS["max_file_path_length"].model_dump(mode="json")
    return {"scenario": {**scenario, **changes}, "reason": "the pack's form, for this rule"}


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the scenario agent holds no tools, yet called {name}")


async def run_agent(provider: Scripted) -> AgentResult:
    ctx = compile_summary_context(PROMPT, ScenarioDraft, run_id="run_0042", tenant="contoso-poc")
    call = CallContext(
        tenant="contoso-poc", run_id="run_0042", agent=SCENARIO_WRITER,
        invocation_id="rule:ado.policy:x@1", prompt_version=PROMPT.version,
    )  # fmt: skip
    run = AgentRun(ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=call,
                   limits=AgentLimits())  # fmt: skip
    graph = build_agent_graph(scenario_writer_spec(TASK, lower), InMemorySaver())
    return await graph.run(run, TASK.model_dump(mode="json"))


async def test_a_draft_that_renders_for_the_rule_is_kept() -> None:
    result = await run_agent(Scripted(said(submit(draft()))))
    assert result.source == "agent"
    assert isinstance(result.output, ScenarioDraft)
    assert result.output.scenario is not None


async def test_the_rule_reaches_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(draft())))
    await run_agent(provider)
    (first,) = provider.calls[0][1].messages
    _, data = first.blocks
    assert isinstance(data, Text)
    assert data.text.startswith(f'<untrusted_source origin="{RULE_ORIGIN}">')


def test_a_draft_for_another_feature_is_a_problem() -> None:
    other = ScenarioDraft.model_validate(draft(applies_to={"github_feature": "update"}))
    assert draft_problems(other, TASK, lower) == [
        "applies_to.github_feature must be max_file_path_length"
    ]


def test_a_draft_for_a_rule_that_lowers_to_nothing_is_a_problem() -> None:
    (problem,) = draft_problems(ScenarioDraft.model_validate(draft()), TASK, lowers_to_nothing)
    assert problem.startswith("the scenario does not render for the rule")
    assert "lowers to no max_file_path_length rule" in problem


def test_no_scenario_is_a_good_answer() -> None:
    assert draft_problems(ScenarioDraft(reason="needs a second person"), TASK, lower) == []


async def test_an_agent_that_cannot_answer_drafts_nothing() -> None:
    result = await run_agent(Scripted(LlmBlockedError("blocked")))
    assert isinstance(result.output, ScenarioDraft)
    assert (result.source, result.output.scenario) == ("fallback", None)
    assert "waits for one" in result.output.reason
