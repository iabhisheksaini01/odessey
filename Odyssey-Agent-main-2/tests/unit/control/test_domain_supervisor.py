import json
from typing import Any

import pytest
from extraction_rig import PACK, REPO_SKILL
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import invocation_id
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.modes import ModeCandidate, ModeEvidence, ModeProposal
from urmp_contracts.settings import AgentLimits
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.domain_supervisor import (
    DOMAIN_SUPERVISOR,
    EVIDENCE_ORIGIN,
    domain_supervisor_spec,
    proposal_problems,
)
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import (
    AgentResult,
    AgentRun,
    build_agent_graph,
    checkpoint_serializer,
)
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The domain supervisor (doc 10, 7.1; ADR-044): one pick per candidate from the modes its skill
# supports, sent back once when it breaks that, and the declared modes when it cannot answer.
TENANT, RUN = "contoso-poc", "run_0001"
PROMPT = get_prompt(PACK, DOMAIN_SUPERVISOR)
ALPHA = invocation_id(REPO_SKILL.ref, {"project": "alpha"})
BETA = invocation_id(REPO_SKILL.ref, {"project": "beta"})
CALL = CallContext(
    tenant=TENANT,
    run_id=RUN,
    agent=DOMAIN_SUPERVISOR,
    invocation_id="domain:code",
    prompt_version=PROMPT.version,
)


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the domain supervisor holds no tools, yet called {name}")


def candidate(invocation: str, volume: int | None, **changes: Any) -> ModeCandidate:
    base: dict[str, Any] = {
        "invocation_id": invocation,
        "skill": REPO_SKILL.ref,
        "declared": "deterministic",
        "supported": ("bulk", "deterministic", "agentic"),
        "volume": volume,
        "agentic_max": 25,
        "inline_max": 80,
    }
    return ModeCandidate.model_validate({**base, **changes})


EVIDENCE = ModeEvidence(
    tenant=TENANT,
    run_id=RUN,
    domain=Domain.CODE,
    candidates=(candidate(ALPHA, 4), candidate(BETA, 60)),
)


def pick_list(alpha: str = "agentic", beta: str = "deterministic") -> list[JsonValue]:
    return [
        {"invocation_id": ALPHA, "mode": alpha, "reason": "4 repositories, under 25"},
        {"invocation_id": BETA, "mode": beta, "reason": "60 repositories, under 80"},
    ]


def picks(alpha: str = "agentic", beta: str = "deterministic") -> JsonObject:
    return {"picks": list(pick_list(alpha, beta))}


async def run_agent(provider: Scripted, evidence: ModeEvidence = EVIDENCE) -> AgentResult:
    ctx = compile_summary_context(PROMPT, ModeProposal, run_id=RUN, tenant=TENANT)
    run = AgentRun(
        ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL, limits=AgentLimits()
    )
    graph = build_agent_graph(
        domain_supervisor_spec(evidence), InMemorySaver(serde=checkpoint_serializer())
    )
    return await graph.run(run, evidence.model_dump(mode="json"))


async def test_the_supervisor_picks_a_mode_per_candidate_on_the_fast_model() -> None:
    result = await run_agent(Scripted(said(submit(picks()))))
    assert result.source == "agent"
    assert result.output == ModeProposal.model_validate(picks())
    assert (result.prompt_version, result.model_alias) == ("domain_supervisor@1", "fast")


async def test_the_candidates_reach_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(picks())))
    await run_agent(provider)
    request = provider.calls[0][1]
    (first,) = request.messages
    _, data = first.blocks
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{EVIDENCE_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == EVIDENCE.model_dump(mode="json")
    assert [tool.name for tool in request.tools] == [SUBMIT_TOOL]


async def test_a_pick_for_an_unknown_invocation_is_sent_back_once() -> None:
    unknown: JsonObject = {"invocation_id": "inv_" + "c" * 24, "mode": "bulk", "reason": "x"}
    stray: JsonObject = {"picks": [*pick_list(), unknown]}
    provider = Scripted(said(submit(stray)), said(submit(picks(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "inv_" + "c" * 24 in str(provider.calls[1][1].messages[-1].blocks)


async def test_a_supervisor_that_keeps_missing_a_candidate_gets_the_fallback() -> None:
    partial: JsonObject = {"picks": pick_list()[:1]}
    provider = Scripted(said(submit(partial)), said(submit(partial, call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "fallback"
    assert result.fallback_reason is not None
    assert BETA in result.fallback_reason
    assert result.output == ModeProposal(picks=())


async def test_a_model_that_cannot_be_reached_gets_the_fallback() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert (result.source, result.output) == ("fallback", ModeProposal(picks=()))


def test_a_mode_the_skill_does_not_support_is_a_problem() -> None:
    narrow = ModeEvidence(
        tenant=TENANT,
        run_id=RUN,
        domain=Domain.CODE,
        candidates=(candidate(ALPHA, 4, supported=("deterministic",)), candidate(BETA, 60)),
    )
    proposal = ModeProposal.model_validate(picks(alpha="bulk"))
    assert proposal_problems(proposal, narrow) == [f"{ALPHA}: its skill does not support bulk"]


def test_a_pick_the_volume_rule_will_override_is_not_a_problem() -> None:
    proposal = ModeProposal.model_validate(picks(beta="agentic"))
    assert proposal_problems(proposal, EVIDENCE) == []
