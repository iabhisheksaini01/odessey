import os
from collections.abc import AsyncIterator

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import MemoryLlmCallStore
from repo_layout import REPO_ROOT, SKILLS_DIR
from topology_fixtures import SOURCE_ORG, org_reads
from urmp_contracts.settings import AgentLimits, load_settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_contracts.topology import TopologyProposal
from urmp_control.agents.context import compile_summary_context
from urmp_control.agents.prompts import get_prompt
from urmp_control.agents.template import AgentRun, build_agent_graph, checkpoint_serializer
from urmp_control.agents.topology import TOPOLOGY_AGENT, proposal_problems, topology_agent_spec
from urmp_control.engines.topology import summarize
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext, JsonObject
from urmp_secrets.env import EnvSecretBackend

# The Topology Agent (doc 10, 6.2; ADR-041) on the real Gemini model the example profile names
# for the reasoning alias, given the evidence summary of the seeded org's recorded reads. The
# model's answer is not fixed; the test holds it to the rules the agent's validators check.
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="set GEMINI_API_KEY"),
]

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"
TENANT, RUN = "contoso-poc", "run_livetopology"


class NoTools:
    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        raise AssertionError(f"the topology agent holds no tools, yet called {name}")


@pytest.fixture
def store() -> MemoryLlmCallStore:
    return MemoryLlmCallStore()


@pytest.fixture
async def gateway(store: MemoryLlmCallStore) -> AsyncIterator[LlmGateway]:
    settings = load_settings(EXAMPLE, {}).llm
    backends = {"env": EnvSecretBackend(os.environ)}
    async with httpx.AsyncClient(timeout=120) as http:
        yield llm_gateway_from_settings(settings, http, backends, store)


async def test_the_model_proposes_a_topology_that_passes_the_validators(
    gateway: LlmGateway, store: MemoryLlmCallStore
) -> None:
    listed, reads = await org_reads()
    evidence = summarize(TENANT, RUN, listed, reads, source_org=SOURCE_ORG)
    pack = load_skill_pack(SKILLS_DIR)
    prompt = get_prompt(pack, TOPOLOGY_AGENT)
    ctx = compile_summary_context(prompt, TopologyProposal, run_id=RUN, tenant=TENANT)
    call = CallContext(
        tenant=TENANT,
        run_id=RUN,
        agent=TOPOLOGY_AGENT,
        invocation_id="topology",
        prompt_version=prompt.version,
    )
    run = AgentRun(ctx=ctx, llm=gateway, tools=NoTools(), call=call, limits=AgentLimits())
    graph = build_agent_graph(
        topology_agent_spec(evidence), InMemorySaver(serde=checkpoint_serializer())
    )
    result = await graph.run(run, evidence.model_dump(mode="json"))
    assert result.source == "agent", result.fallback_reason
    assert isinstance(result.output, TopologyProposal)
    assert proposal_problems(result.output, evidence) == []
    assert result.output.status == "needs_human_decision"
    assert result.output.evidence
    assert {row.outcome for row in store.rows} == {"ok"}
    assert all(row.model_id == "gemini-4-hydrogen" for row in store.rows)
