import json
from typing import Any

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.settings import AgentLimits
from urmp_contracts.unknowns import Unknown, UnknownFinding, unknown_id
from urmp_control.agents.context import ListedTool, compile_agent_context, model_tool_name
from urmp_control.agents.investigator import (
    RECORD_ORIGIN,
    UNKNOWN_INVESTIGATOR,
    finding_problems,
    gateway_evidence,
    investigator_spec,
)
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import AgentResult, AgentRun, build_agent_graph
from urmp_control.llm.types import CallContext, JsonObject, Text, ToolCall

pytestmark = pytest.mark.unit

# The Unknown Investigator (doc 10, 7.4; ADR-050) on the pack's code.repo-policy skill: it reads
# with the skill's tools, cites them, and answers unclear when it cannot finish.
TENANT, RUN = "contoso-poc", "run_0001"
SKILL = next(s for s in PACK.skills.values() if s.front_matter.entity == "code.repo-policy")
PROMPT = get_prompt(PACK, UNKNOWN_INVESTIGATOR)
RECORD_ID = "ent:contoso-poc:azure-devops:project-a:policy:7"
RECORD: JsonObject = {
    "id": RECORD_ID,
    "rule": {"kind": "external_status", "genre": "genre-a", "name": "status-a"},
}
UNKNOWN = Unknown(
    id=unknown_id(RECORD_ID, "status-producer"),
    skill=SKILL.ref,
    kind="status-producer",
    record_id=RECORD_ID,
    record=RECORD,
    question="Which service posts this status?",
)
CALL = CallContext(
    tenant=TENANT, run_id=RUN, agent=UNKNOWN_INVESTIGATOR, invocation_id=UNKNOWN.id,
    prompt_version=PROMPT.version,
)  # fmt: skip
EXTENSIONS = "ado.extensions.list_installed"


class Tools:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append(name)
        return {"items": [{"publisher_id": "genre-a", "extension_id": "scanner"}]}


def listed() -> tuple[ListedTool, ...]:
    assert SKILL.tools is not None
    return tuple(
        ListedTool(name=name, description=name, input_schema={"type": "object"}, read_only=True)
        for name in SKILL.tools.read_grants()
    )


def answer(**changes: Any) -> JsonObject:
    base: JsonObject = {
        "classification": "extension",
        "producer": "genre-a.scanner",
        "evidence": [f"{EXTENSIONS}: genre-a.scanner is installed"],
        "reason": "The status genre is the installed extension's publisher.",
    }
    return {**base, **changes}


async def run_agent(provider: Scripted, tools: Tools | None = None) -> AgentResult:
    ctx = compile_agent_context(
        PROMPT, SKILL, listed(), run_id=RUN, tenant=TENANT, output=UnknownFinding
    )
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=tools or Tools(), call=CALL,
        limits=AgentLimits(),
    )  # fmt: skip
    graph = build_agent_graph(investigator_spec(SKILL), InMemorySaver())
    return await graph.run(run, UNKNOWN.model_dump(mode="json"))


async def test_the_investigator_reads_evidence_then_classifies() -> None:
    tools = Tools()
    read = ToolCall(name="ado-extensions-list_installed", arguments={}, id="t1")
    result = await run_agent(Scripted(said(read), said(submit(answer()))), tools)
    assert tools.calls == [EXTENSIONS]
    assert result.source == "agent"
    assert result.output == UnknownFinding.model_validate(answer())
    assert (result.prompt_version, result.model_alias) == ("unknown_investigator@1", "fast")


async def test_the_record_reaches_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(answer())))
    await run_agent(provider)
    (first,) = provider.calls[0][1].messages
    _, data = first.blocks
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{RECORD_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == RECORD


async def test_evidence_from_outside_the_skills_tools_is_sent_back_once() -> None:
    made_up = answer(evidence=["a web search: genre-a is a scanner"])
    provider = Scripted(said(submit(made_up)), said(submit(answer(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "does not start with one of your tools" in str(provider.calls[1][1].messages[-1].blocks)


async def test_an_investigator_that_cannot_answer_leaves_it_unclear() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert result.source == "fallback"
    assert isinstance(result.output, UnknownFinding)
    assert (result.output.classification, result.output.producer) == ("unclear", None)
    assert "a human decides" in result.output.reason


def test_evidence_naming_a_granted_tool_has_no_problem() -> None:
    assert finding_problems(UnknownFinding.model_validate(answer()), SKILL) == []


# The model sees tool names with dashes for dots (Bedrock forbids dots), and cites them that way
# or half-converted. A gateway tool name never holds a dash, so the cited name maps back.
@pytest.mark.parametrize("cited", [model_tool_name(EXTENSIONS), "ado.extensions-list_installed"])
def test_evidence_citing_the_models_name_for_a_granted_tool_has_no_problem(cited: str) -> None:
    finding = UnknownFinding.model_validate(answer(evidence=[f"{cited}: genre-a is installed"]))
    assert finding_problems(finding, SKILL) == []


def test_cited_tool_names_are_stored_as_the_gateway_names_them() -> None:
    cited = f"{model_tool_name(EXTENSIONS)}: genre-a is installed"
    finding = UnknownFinding.model_validate(answer(evidence=[cited]))
    assert gateway_evidence(finding).evidence == (f"{EXTENSIONS}: genre-a is installed",)


def test_a_dashed_name_of_a_tool_not_granted_is_still_refused() -> None:
    finding = UnknownFinding.model_validate(answer(evidence=["github-teams-list: a team"]))
    assert len(finding_problems(finding, SKILL)) == 1
