from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.rule_scenarios import ScenarioDraft, ScenarioTask

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.engines.sandbox import Lower, SandboxPlace, ScenarioError, sandbox_steps
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Scenario Agent (doc 10, 11.3; ADR-065): drafts a behavioural scenario for a learned rule
# whose GitHub feature has none in the pack. It holds no tools. Its draft meets the same bar as a
# pack scenario and must render for the rule; a rule approver approves it before it runs. Its
# fallback drafts nothing, and the rule waits for a scenario.
SCENARIO_WRITER = "scenario_writer"
RULE_ORIGIN = "urmp:learned-rule"
NO_SCENARIO = "the Scenario Agent did not draft a scenario; the rule waits for one"
# A draft is rendered with the rule's real lowering, for a stand-in sandbox repository.
_PROBE = SandboxPlace(org="sandbox", repo="urmp-sbx-draft")


def _task(raw: JsonObject) -> ScenarioTask:
    try:
        return ScenarioTask.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"scenario task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    task = _task(raw)
    text = (
        f"Draft a behavioural scenario for learned rule {task.rule}, which GitHub carries as "
        f"{task.github_feature} ({task.lowering}). The rule and, when there is one, an example "
        f"scenario of the pack follow as JSON. Then call {SUBMIT_TOOL} once."
    )
    data = canonical_json(task.model_dump(mode="json")).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(RULE_ORIGIN, data)))


def draft_problems(draft: ScenarioDraft, task: ScenarioTask, lower: Lower) -> list[str]:
    scenario = draft.scenario
    if scenario is None:
        return []
    if scenario.applies_to.github_feature != task.github_feature:
        return [f"applies_to.github_feature must be {task.github_feature}"]
    if scenario.needs:
        return ["the sandbox has no actor but the app; a scenario needs none"]
    try:
        sandbox_steps(scenario, task.form, _PROBE, "run_draft", lower)
    except ScenarioError as error:
        return [f"the scenario does not render for the rule: {error}"]
    return []


def scenario_writer_spec(task: ScenarioTask, lower: Lower) -> AgentSpec:
    def valid(result: BaseModel) -> Sequence[str]:
        if not isinstance(result, ScenarioDraft):
            return [f"expected a ScenarioDraft, got {type(result).__name__}"]
        return draft_problems(result, task, lower)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        return ScenarioDraft(reason=f"{NO_SCENARIO} ({reason})"[:500])

    return AgentSpec(
        agent=SCENARIO_WRITER,
        model_alias=catalog_entry(SCENARIO_WRITER).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(valid,),
    )
