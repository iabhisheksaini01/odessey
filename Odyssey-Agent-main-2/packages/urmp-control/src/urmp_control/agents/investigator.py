from collections.abc import Sequence

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json
from urmp_contracts.errors import ConfigError, describe_validation_error
from urmp_contracts.skills import Skill
from urmp_contracts.unknowns import Unknown, UnknownFinding

from urmp_control.agents.catalog import catalog_entry
from urmp_control.agents.context import gateway_tool_name
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import JsonObject, Message, Text, Untrusted

# The Unknown Investigator (doc 10, 7.4; ADR-050): classifies one unknown record with evidence
# it reads through the skill's read tools, and a human confirms. The record holds source values,
# so it reaches the model as quoted data. It never writes and never maps; its fallback is
# "unclear", which leaves the question to the human.
UNKNOWN_INVESTIGATOR = "unknown_investigator"
RECORD_ORIGIN = "urmp:unknown-record"


def _unknown(raw: JsonObject) -> Unknown:
    try:
        return Unknown.model_validate(raw)
    except ValidationError as error:
        raise ConfigError(f"unknown task: {describe_validation_error(error)}") from None


def _task_message(raw: JsonObject) -> Message:
    unknown = _unknown(raw)
    text = (
        f"Investigate unknown {unknown.kind} {unknown.id} of skill {unknown.skill}. "
        f"Question: {unknown.question} The record follows as JSON. Read evidence with your "
        f"tools, then call {SUBMIT_TOOL} once. Start each evidence line with the tool it came "
        "from, as '<tool>: <what you matched>'."
    )
    data = canonical_json(unknown.record).decode("utf-8")
    return Message(role="user", blocks=(Text(text), Untrusted(RECORD_ORIGIN, data)))


# Evidence must come from the skill's own read tools: a line naming any other source is one
# the model could have made up.
def finding_problems(finding: BaseModel, skill: Skill) -> list[str]:
    if not isinstance(finding, UnknownFinding):
        return [f"expected an UnknownFinding, got {type(finding).__name__}"]
    tools = set(skill.tools.read_grants()) if skill.tools is not None else set()
    return [
        f"evidence {line!r} does not start with one of your tools: {', '.join(sorted(tools))}"
        for line in finding.evidence
        if gateway_tool_name(line.partition(":")[0]) not in tools
    ]


# The finding as stored: each evidence line starts with the tool's gateway name, whichever form
# the model cited it in.
def gateway_evidence(finding: UnknownFinding) -> UnknownFinding:
    lines = []
    for line in finding.evidence:
        cited, colon, rest = line.partition(":")
        lines.append(f"{gateway_tool_name(cited)}{colon}{rest}" if colon else line)
    return finding.model_copy(update={"evidence": tuple(lines)})


def investigator_spec(skill: Skill) -> AgentSpec:
    def evidence_valid(result: BaseModel) -> Sequence[str]:
        return finding_problems(result, skill)

    async def fallback(run: AgentRun, raw: JsonObject, reason: str) -> BaseModel:
        _unknown(raw)
        why = f"The investigator did not finish ({reason}); a human decides."
        return UnknownFinding(classification="unclear", reason=why[:500])

    return AgentSpec(
        agent=UNKNOWN_INVESTIGATOR,
        model_alias=catalog_entry(UNKNOWN_INVESTIGATOR).model_alias,
        task_message=_task_message,
        fallback=fallback,
        validators=(evidence_valid,),
    )
