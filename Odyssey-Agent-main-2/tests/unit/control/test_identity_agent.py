import json
from typing import Any

import pytest
from extraction_rig import PACK
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from urmp_contracts.canonical.identity import IdentityKind
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.identity_map import IdentityFacts, IdentityProposal
from urmp_contracts.settings import AgentLimits
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.identity import FACTS_ORIGIN, IDENTITY_AGENT, identity_agent_spec
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import AgentResult, AgentRun, build_agent_graph
from urmp_control.llm.types import CallContext, JsonObject, Text

pytestmark = pytest.mark.unit

# The Identity Agent (doc 10, 8.3; ADR-053) on a login two identities claim.
TENANT, RUN = "contoso-poc", "run_0001"
PROMPT = get_prompt(PACK, IDENTITY_AGENT)
FACTS = IdentityFacts(
    identity_id="ent:contoso-poc:azure-devops:aad:identity:lead", kind=IdentityKind.MEMBER,
    display_name="Payments Lead", address_local="payments-lead",
    address_domain="example.invalid", candidate_logins=("lead-gh",), reasons=("shared_login",),
)  # fmt: skip
CALL = CallContext(tenant=TENANT, run_id=RUN, agent=IDENTITY_AGENT, invocation_id="i-1",
                   prompt_version=PROMPT.version)  # fmt: skip


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the identity agent holds no tools, yet called {name}")


def answer(**changes: Any) -> JsonObject:
    base: JsonObject = {"decision": "link", "github_login": "lead-gh", "confidence": 0.9,
                        "reason": "The display name matches the login."}  # fmt: skip
    return {**base, **changes}


async def run_agent(provider: Scripted) -> AgentResult:
    ctx = compile_summary_context(PROMPT, IdentityProposal, run_id=RUN, tenant=TENANT)
    run = AgentRun(ctx=ctx, llm=llm_gateway(provider), tools=NoTools(), call=CALL,
                   limits=AgentLimits())  # fmt: skip
    graph = build_agent_graph(identity_agent_spec(FACTS), InMemorySaver())
    return await graph.run(run, FACTS.model_dump(mode="json"))


async def test_the_agent_proposes_a_fate_on_the_fast_model() -> None:
    result = await run_agent(Scripted(said(submit(answer()))))
    assert result.source == "agent"
    assert result.output == IdentityProposal.model_validate(answer())
    assert (result.prompt_version, result.model_alias) == ("identity_agent@1", "fast")


async def test_the_facts_reach_the_model_as_quoted_data() -> None:
    provider = Scripted(said(submit(answer())))
    await run_agent(provider)
    (first,) = provider.calls[0][1].messages
    _, data = first.blocks
    assert isinstance(data, Text)
    opening = f'<untrusted_source origin="{FACTS_ORIGIN}">\n'
    assert data.text.startswith(opening)
    quoted = data.text.removeprefix(opening).removesuffix("\n</untrusted_source>")
    assert json.loads(quoted) == FACTS.model_dump(mode="json")


async def test_a_login_that_is_not_a_candidate_is_sent_back_once() -> None:
    other = answer(github_login="someone-else")
    provider = Scripted(said(submit(other)), said(submit(answer(), call_id="c2")))
    result = await run_agent(provider)
    assert result.source == "agent"
    assert "is not a candidate login" in str(provider.calls[1][1].messages[-1].blocks)


async def test_an_agent_that_cannot_answer_leaves_it_to_a_human() -> None:
    result = await run_agent(Scripted(LlmBlockedError("no model")))
    assert result.source == "fallback"
    assert isinstance(result.output, IdentityProposal)
    assert "a human decides" in result.output.reason
