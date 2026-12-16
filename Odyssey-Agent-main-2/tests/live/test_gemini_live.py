import math
import os
from collections.abc import AsyncIterator

import httpx
import pytest
from gateway_fakes import gateway as fake_gateway
from gateway_fakes import token
from llm_fakes import MemoryLlmCallStore
from mcp_helpers import BASE, http
from pydantic import BaseModel
from repo_layout import REPO_ROOT, SKILLS_DIR
from urmp_contracts.rules import EMBED_DIMENSIONS
from urmp_contracts.settings import load_settings
from urmp_contracts.skill_pack import load_skill_pack
from urmp_control.agents.context import (
    agent_caller,
    compile_agent_context,
    model_tool_name,
)
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.prompts import get_prompt
from urmp_control.gateway_client import list_gateway_tools
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext, ChatRequest, Message, ToolDef, ToolReply
from urmp_gateway.app import skill_tools_from_pack
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.toolboxes import GATEWAY_TOOLS
from urmp_secrets.env import EnvSecretBackend

# The LLM gateway built from the example profile, as production builds it, calling the real
# Gemini API with the models the profile names. Nothing is replayed.
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="set GEMINI_API_KEY"),
]

EXAMPLE = REPO_ROOT / "config" / "profiles" / "example.yaml"


@pytest.fixture
def store() -> MemoryLlmCallStore:
    return MemoryLlmCallStore()


@pytest.fixture
def call(request: pytest.FixtureRequest) -> CallContext:
    return CallContext(
        tenant="contoso-poc",
        run_id="run_0001",
        agent="live_test",
        invocation_id=request.node.name,
        prompt_version="live_test@1",
    )


@pytest.fixture
async def gateway(store: MemoryLlmCallStore) -> AsyncIterator[LlmGateway]:
    settings = load_settings(EXAMPLE, {}).llm
    backends = {"env": EnvSecretBackend(os.environ)}
    async with httpx.AsyncClient(timeout=120) as http:
        yield llm_gateway_from_settings(settings, http, backends, store)


async def test_fast_alias_answers_a_prompt_and_is_recorded(
    gateway: LlmGateway, store: MemoryLlmCallStore, call: CallContext
) -> None:
    request = ChatRequest(
        system="Answer with one word.",
        messages=(Message.user("What colour is a clear daytime sky?"),),
        max_output_tokens=512,
    )
    response = await gateway.invoke("fast", request, call)
    assert "blue" in response.text.lower()
    assert response.stop_reason == "end"
    assert response.usage.input_tokens > 0
    assert response.usage.output_tokens > 0
    (row,) = store.rows
    assert (row.outcome, row.model_id, row.usage) == ("ok", "gemini-3.6-flash", response.usage)
    assert row.cost_usd > 0


class Branch(BaseModel):
    name: str
    protected: bool


class RepoSummary(BaseModel):
    repository: str
    default_branch: Branch
    branches: list[Branch]


async def test_structured_output_with_nested_models(gateway: LlmGateway, call: CallContext) -> None:
    text = (
        "Repository payments-api has branches main (protected), develop (protected) and "
        "feature/x (not protected). Its default branch is develop."
    )
    request = ChatRequest(
        system="Extract the repository facts from the user's text.",
        messages=(Message.user(text),),
        max_output_tokens=2048,
    )
    summary = await gateway.invoke_structured("reasoning", request, RepoSummary, call)
    assert summary.repository == "payments-api"
    assert summary.default_branch == Branch(name="develop", protected=True)
    assert {b.name for b in summary.branches} == {"main", "develop", "feature/x"}


LOOKUP = ToolDef(
    name="count_repositories",
    description="Count the repositories in an Azure DevOps project.",
    parameters={
        "type": "object",
        "properties": {"project": {"type": "string"}},
        "required": ["project"],
    },
)


async def test_tool_call_round_trip_keeps_ids_and_signatures(
    gateway: LlmGateway, call: CallContext
) -> None:
    question = Message.user("How many repositories does project Payments have?")
    first = await gateway.invoke(
        "reasoning",
        ChatRequest(
            messages=(question,), tools=(LOOKUP,), force_tool=LOOKUP.name, max_output_tokens=2048
        ),
        call,
    )
    (lookup,) = first.tool_calls
    assert (lookup.name, lookup.arguments) == (LOOKUP.name, {"project": "Payments"})
    reply = Message(
        role="user", blocks=(ToolReply(name=lookup.name, content={"count": 7}, call_id=lookup.id),)
    )
    second = await gateway.invoke(
        "reasoning",
        ChatRequest(
            messages=(question, first.message, reply), tools=(LOOKUP,), max_output_tokens=2048
        ),
        call,
    )
    assert "7" in second.text


# Doc 10, 3.4 against the real model: Gemini accepts the compiled tools (model names, gateway
# input schemas, the skill's submit_result schema) and calls a gateway tool by its model name.
async def test_compiled_agent_context_works_with_the_model(
    gateway: LlmGateway, call: CallContext
) -> None:
    pack = load_skill_pack(SKILLS_DIR)
    registry = ToolRegistry.from_specs(GATEWAY_TOOLS)
    grants = skill_tools_from_pack(pack, registry)
    prompt = get_prompt(pack, ENTITY_AGENT)
    skill = next(s for s in pack.skills.values() if s.front_matter.canonical and s.fixtures)
    case = skill.fixtures[0]
    caller = agent_caller(prompt, skill, run_id="run_0007", tenant="contoso-poc")
    async with http(
        fake_gateway(specs=GATEWAY_TOOLS, skill_tools=grants),
        {"Authorization": f"Bearer {token(caller)}"},
    ) as client:
        listed = await list_gateway_tools(client, f"{BASE}/mcp")
    ctx = compile_agent_context(prompt, skill, listed, run_id="run_0007", tenant="contoso-poc")
    ask = Message.user(f"Call {model_tool_name(case.tool)} with these arguments: {case.args}")
    first = await gateway.invoke(
        "reasoning",
        ChatRequest(system=ctx.system, messages=(ask,), tools=ctx.tools, max_output_tokens=2048),
        call,
    )
    (tool_call,) = first.tool_calls
    assert ctx.gateway_tool(tool_call.name) == case.tool
    assert tool_call.arguments == case.args
    submitted = await gateway.invoke_structured(
        "reasoning",
        ChatRequest(
            system=ctx.system,
            messages=(Message.user("This is a schema check: submit an empty records list."),),
            tools=ctx.tools[:-1],
            max_output_tokens=2048,
        ),
        ctx.output,
        call,
    )
    assert submitted.model_dump() == {"records": ()}


# The rule library's vectors (ADR-063): the profile's embed model at the index's dimension, with
# related texts closer than unrelated ones.
async def test_embed_returns_index_sized_vectors_that_rank_by_meaning(
    gateway: LlmGateway, call: CallContext, store: MemoryLlmCallStore
) -> None:
    texts = [
        "branch policy requiring two reviewers before merge",
        "pull requests need at least two approving reviews",
        "nightly backup of the build artifact storage",
    ]
    policy, reviews, backup = await gateway.embed(texts, call, EMBED_DIMENSIONS)
    assert {len(v) for v in (policy, reviews, backup)} == {EMBED_DIMENSIONS}

    def cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        return dot / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))

    assert cosine(policy, reviews) > cosine(policy, backup)
    (row,) = store.rows
    assert (row.model_alias, row.outcome) == ("embed", "ok")
