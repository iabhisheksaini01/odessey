import os
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from llm_fakes import MemoryLlmCallStore
from pydantic import BaseModel
from urmp_contracts.settings import LlmSettings, load_settings
from urmp_control.llm.gateway import LlmGateway
from urmp_control.llm.providers import llm_gateway_from_settings
from urmp_control.llm.types import CallContext, ChatRequest, Message, ToolDef, ToolReply

# The LLM gateway against real AWS Bedrock, built from a profile whose reasoning and fast aliases
# route to a bedrock provider (doc 10, 4.1; ADR-029). AWS credentials come from the default
# chain (AWS_PROFILE for an SSO profile). The guardrail named in the profile must mask EMAIL in
# its sensitive-information filters, as doc 10 asks.
#   URMP_LIVE_BEDROCK_PROFILE=config/profiles/<name>.local.yaml uv run pytest -m live \
#       tests/live/test_bedrock_live.py
PROFILE = os.environ.get("URMP_LIVE_BEDROCK_PROFILE", "")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not PROFILE, reason="set URMP_LIVE_BEDROCK_PROFILE"),
]
# Above the largest per-checkpoint minimum Bedrock lists for Claude models (4,096 tokens).
LONG_SYSTEM = "You answer questions about source control migrations in one short sentence. " * 400


def settings() -> LlmSettings:
    return load_settings(Path(PROFILE), os.environ).llm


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
    async with httpx.AsyncClient(timeout=120) as http:
        yield llm_gateway_from_settings(settings(), http, {}, store)


async def test_fast_alias_answers_through_the_guardrail(
    gateway: LlmGateway, store: MemoryLlmCallStore, call: CallContext
) -> None:
    request = ChatRequest(
        system="Answer with one word.",
        messages=(Message.user("What colour is a clear daytime sky?"),),
        max_output_tokens=64,
    )
    response = await gateway.invoke("fast", request, call)
    assert "blue" in response.text.lower()
    assert (response.stop_reason, response.guardrail) == ("end", "NONE")
    (row,) = store.rows
    assert (row.outcome, row.provider) == ("ok", settings().models.fast.provider)
    assert row.cost_usd > 0


async def test_guardrail_masks_an_email_in_the_reply(
    gateway: LlmGateway, call: CallContext
) -> None:
    request = ChatRequest(
        messages=(Message.user("Repeat exactly: the owner is person@example.invalid"),),
        max_output_tokens=64,
    )
    response = await gateway.invoke("fast", request, call)
    assert response.guardrail == "INTERVENED"
    assert "person@example.invalid" not in response.text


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
        max_output_tokens=1024,
    )
    summary = await gateway.invoke_structured("reasoning", request, RepoSummary, call)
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


async def test_tool_call_round_trip_by_id(gateway: LlmGateway, call: CallContext) -> None:
    question = Message.user("How many repositories does project Payments have?")
    first = await gateway.invoke(
        "reasoning",
        ChatRequest(
            messages=(question,), tools=(LOOKUP,), force_tool=LOOKUP.name, max_output_tokens=512
        ),
        call,
    )
    (lookup,) = first.tool_calls
    assert lookup.arguments == {"project": "Payments"}
    reply = Message(
        role="user", blocks=(ToolReply(name=lookup.name, content={"count": 7}, call_id=lookup.id),)
    )
    second = await gateway.invoke(
        "reasoning",
        ChatRequest(
            messages=(question, first.message, reply), tools=(LOOKUP,), max_output_tokens=512
        ),
        call,
    )
    assert "7" in second.text


@pytest.mark.skipif(
    not PROFILE or not settings().models.reasoning.prompt_cache,
    reason="the reasoning route needs prompt_cache: true",
)
async def test_second_call_reads_the_system_prompt_from_the_cache(
    gateway: LlmGateway, store: MemoryLlmCallStore, call: CallContext
) -> None:
    request = ChatRequest(
        system=LONG_SYSTEM, messages=(Message.user("What is a ruleset?"),), max_output_tokens=64
    )
    await gateway.invoke("reasoning", request, call)
    second = await gateway.invoke("reasoning", request, call)
    assert store.rows[0].usage.cache_write_tokens > 0
    assert second.usage.cache_read_tokens > 0
