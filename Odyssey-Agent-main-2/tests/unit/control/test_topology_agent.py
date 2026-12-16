import json
from typing import Any

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from pack_builder import make_prompt
from topology_fixtures import SOURCE_ORG, org_reads
from urmp_contracts.errors import ConfigError, LlmBlockedError
from urmp_contracts.settings import AgentLimits
from urmp_contracts.topology import TopologyEvidence, TopologyProposal
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.prompts import check_prompts, get_prompt
from urmp_control.agents.template import (
    AgentResult,
    AgentRun,
    build_agent_graph,
    checkpoint_serializer,
)
from urmp_control.agents.topology import (
    EVIDENCE_ORIGIN,
    TOPOLOGY_AGENT,
    proposal_problems,
    topology_agent_spec,
)
from urmp_control.engines.topology import fallback_proposal, summarize
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

TENANT, RUN = "contoso-poc", "run_0001"
PROMPT = get_prompt(PACK, TOPOLOGY_AGENT)
CALL = CallContext(
    tenant=TENANT,
    run_id=RUN,
    agent=TOPOLOGY_AGENT,
    invocation_id="topology",
    prompt_version=PROMPT.version,
)


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the topology agent holds no tools, yet called {name}")


async def evidence() -> TopologyEvidence:
    listed, reads = await org_reads()
    return summarize(TENANT, RUN, listed, reads, source_org=SOURCE_ORG)


def proposal(found: TopologyEvidence, **changes: Any) -> JsonObject:
    template = next(link for link in found.links if link.kind == "pipeline_template")
    raw: JsonObject = {
        "recommended": "A",
        "reason": "Payments and Checkout pipelines use Platform templates.",
        "evidence": list(template.evidence),
        "exceptions": [{"project": "test1", "suggest": "exclude", "reason": "nothing in it"}],
        "status": "needs_human_decision",
    }
    return {**raw, **changes}


async def run_agent(provider: Scripted, found: TopologyEvidence) -> AgentResult:
    ctx = compile_summary_context(PROMPT, TopologyProposal, run_id=RUN, tenant=TENANT)
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL, limits=AgentLimits()
    )
    graph = build_agent_graph(
        topology_agent_spec(found), InMemorySaver(serde=checkpoint_serializer())
    )
    return await graph.run(run, found.model_dump(mode="json"))


async def test_the_agent_proposes_from_the_evidence_alone() -> None:
    found = await evidence()
    provider = Scripted(said(submit(proposal(found))))
    result = await run_agent(provider, found)
    assert (result.source, result.tool_calls) == ("agent", 0)
    assert result.output == TopologyProposal.model_validate(proposal(found))
    assert (result.prompt_version, result.model_alias) == ("topology_agent@1", "reasoning")


async def test_the_evidence_reaches_the_model_as_quoted_data() -> None:
    found = await evidence()
    provider = Scripted(said(submit(proposal(found))))
    await run_agent(provider, found)
    request = provider.calls[0][1]
    (first,) = request.messages
    text, data = first.blocks
    assert isinstance(text, Text)
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{EVIDENCE_ORIGIN}">\n'
    assert data.text.startswith(opening)
    assert data.text.endswith("\n</untrusted_source>")
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == found.model_dump(mode="json")
    assert [tool.name for tool in request.tools] == [SUBMIT_TOOL]


async def test_a_ref_the_evidence_lacks_is_sent_back_once_and_then_corrected() -> None:
    found = await evidence()
    provider = Scripted(
        said(submit(proposal(found, evidence=["ledger:tc_999"]))),
        said(submit(proposal(found), call_id="c2")),
    )
    result = await run_agent(provider, found)
    assert result.source == "agent"
    feedback = str(provider.calls[1][1].messages[-1].blocks)
    assert "ledger:tc_999" in feedback


async def test_an_agent_that_keeps_breaking_the_rules_gets_the_fallback() -> None:
    found = await evidence()
    bad = proposal(found, exceptions=[{"project": "Data", "suggest": "exclude", "reason": "x"}])
    provider = Scripted(said(submit(bad)), said(submit(bad, call_id="c2")))
    result = await run_agent(provider, found)
    assert result.source == "fallback"
    assert result.fallback_reason is not None
    assert "Data" in result.fallback_reason
    assert result.output == fallback_proposal(found, result.fallback_reason)


async def test_a_model_that_cannot_be_reached_gets_the_fallback() -> None:
    found = await evidence()
    result = await run_agent(Scripted(LlmBlockedError("no model")), found)
    assert result.source == "fallback"
    assert isinstance(result.output, TopologyProposal)
    assert (result.output.recommended, [e.project for e in result.output.exceptions]) == (
        "A",
        ["test1"],
    )


async def test_own_org_goes_only_with_a_hybrid_recommendation() -> None:
    found = await evidence()
    own = [{"project": "Platform", "suggest": "own_org", "reason": "isolated"}]
    assert proposal_problems(
        TopologyProposal.model_validate(proposal(found, exceptions=own)), found
    ) == ["Platform: own_org goes only with a C recommendation"]
    hybrid = TopologyProposal.model_validate(proposal(found, recommended="C", exceptions=own))
    assert proposal_problems(hybrid, found) == []


async def test_project_names_match_without_regard_to_case() -> None:
    found = await evidence()
    upper = [{"project": "TEST1", "suggest": "exclude", "reason": "nothing in it"}]
    assert (
        proposal_problems(TopologyProposal.model_validate(proposal(found, exceptions=upper)), found)
        == []
    )


def test_the_summary_context_holds_only_the_submission_and_no_skill() -> None:
    ctx = compile_summary_context(PROMPT, TopologyProposal, run_id=RUN, tenant=TENANT)
    assert ctx.skill is None
    assert [t.name for t in ctx.tools] == [SUBMIT_TOOL]
    assert dict(ctx.gateway_tools) == {}
    assert (ctx.caller, ctx.tenant, ctx.run_id) == (None, TENANT, RUN)
    assert "TopologyProposal" in ctx.system


def test_a_prompt_for_another_contract_is_refused() -> None:
    other = make_prompt(TOPOLOGY_AGENT, output_schema="DomainPlan")
    with pytest.raises(ConfigError, match="DomainPlan"):
        compile_summary_context(other, TopologyProposal, run_id=RUN, tenant=TENANT)


def test_the_pack_holds_a_prompt_for_every_built_agent() -> None:
    assert check_prompts(PACK) == []
