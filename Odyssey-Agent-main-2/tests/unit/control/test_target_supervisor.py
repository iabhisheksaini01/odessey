import json

import pytest
from extraction_rig import PACK, target_ref
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.settings import AgentLimits
from urmp_contracts.target_snapshot import TargetEvidence, TargetReadPlan, read_everything
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.target_supervisor import (
    EVIDENCE_ORIGIN,
    TARGET_SUPERVISOR,
    target_supervisor_spec,
)
from urmp_control.agents.template import (
    AgentResult,
    AgentRun,
    build_agent_graph,
    checkpoint_serializer,
)
from urmp_control.engines.snapshot import target_candidates
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The Target Supervisor (doc 10, 9.1; ADR-055): read or skip each target skill, never a required
# one; sent back once when it breaks that, and every candidate read when it cannot answer.
TENANT, RUN = "contoso-poc", "run_0007"
PROMPT = get_prompt(PACK, TARGET_SUPERVISOR)
TEAM, REPO = target_ref("identity.team"), target_ref("code.repo")
CALL = CallContext(
    tenant=TENANT,
    run_id=RUN,
    agent=TARGET_SUPERVISOR,
    invocation_id="target:snapshot",
    prompt_version=PROMPT.version,
)
EVIDENCE = TargetEvidence(
    tenant=TENANT,
    run_id=RUN,
    candidates=tuple(target_candidates(PACK.skills.values(), {"repository": 3}, "github")),
)


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the target supervisor holds no tools, yet called {name}")


def plan(skip: str | None = None) -> JsonObject:
    return {
        "picks": [
            {"skill": c.skill, "read": c.skill != skip, "reason": "repositories planned"}
            for c in EVIDENCE.candidates
        ],
        "summary": "Read what the planned repositories could meet.",
    }


async def run_agent(provider: Scripted) -> AgentResult:
    ctx = compile_summary_context(PROMPT, TargetReadPlan, run_id=RUN, tenant=TENANT)
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL, limits=AgentLimits()
    )
    graph = build_agent_graph(
        target_supervisor_spec(EVIDENCE), InMemorySaver(serde=checkpoint_serializer())
    )
    return await graph.run(run, EVIDENCE.model_dump(mode="json"))


async def test_the_supervisor_may_skip_an_optional_skill_on_the_fast_model() -> None:
    result = await run_agent(Scripted(said(submit(plan(skip=TEAM)))))
    assert result.source == "agent"
    assert result.output == TargetReadPlan.model_validate(plan(skip=TEAM))
    assert (result.prompt_version, result.model_alias) == ("target_supervisor@1", "fast")


async def test_the_candidates_reach_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(plan())))
    await run_agent(provider)
    request = provider.calls[0][1]
    (first,) = request.messages
    _, data = first.blocks
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{EVIDENCE_ORIGIN}">\n'
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == EVIDENCE.model_dump(mode="json")
    assert [tool.name for tool in request.tools] == [SUBMIT_TOOL]


async def test_skipping_a_required_skill_is_sent_back_once() -> None:
    provider = Scripted(said(submit(plan(skip=REPO))), said(submit(plan(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "must be read" in str(provider.calls[1][1].messages[-1].blocks)


async def test_a_supervisor_that_keeps_skipping_a_required_skill_gets_the_fallback() -> None:
    skipping = plan(skip=REPO)
    provider = Scripted(said(submit(skipping)), said(submit(skipping, call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "fallback"
    assert result.output == read_everything(EVIDENCE)


async def test_a_model_that_cannot_be_reached_gets_the_fallback() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert (result.source, result.output) == ("fallback", read_everything(EVIDENCE))
