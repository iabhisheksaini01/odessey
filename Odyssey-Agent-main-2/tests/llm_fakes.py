from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from itertools import count

from urmp_contracts.settings import Budgets, LlmGuards, LlmRetry, TokenPrice
from urmp_control.llm.gateway import (
    SUBMIT_TOOL,
    ChatProvider,
    EmbedProvider,
    EmbedRoute,
    LlmGateway,
    Route,
    Runtime,
)
from urmp_control.llm.records import LlmCall, LlmCallStore, Spend
from urmp_control.llm.types import (
    CallContext,
    ChatAlias,
    ChatRequest,
    ChatResponse,
    Embedded,
    JsonObject,
    Message,
    StopReason,
    Text,
    ToolCall,
    Usage,
)

# Test doubles for the LLM gateway: a scripted model and an in-memory llm_calls store. The
# store's spend rules are checked against the Postgres store in
# tests/integration/test_postgres_llm_calls.py.

NOW = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)
PRICE = TokenPrice(
    input=Decimal("1.00"),
    output=Decimal("10.00"),
    cache_read=Decimal("0.10"),
    cache_write=Decimal("1.25"),
)
BUDGETS = Budgets(per_run_usd=Decimal(5), per_agent_call_tokens=10_000, per_agent_type_calls=50)
# The profiles' limit: an agent with a skill's tools and instructions needs more than 10,000.
GUARDS = LlmGuards(max_input_chars=200_000)
RETRY = LlmRetry(max_retries=4, base_seconds=1.0, max_seconds=20.0)


class Scripted:
    def __init__(self, *replies: ChatResponse | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, ChatRequest]] = []

    async def chat(self, model: str, request: ChatRequest) -> ChatResponse:
        self.calls.append((model, request))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@dataclass
class MemoryLlmCallStore:
    rows: list[LlmCall] = field(default_factory=list)
    spend_error: Exception | None = None
    record_error: Exception | None = None

    async def spend(self, call: CallContext) -> Spend:
        if self.spend_error is not None:
            raise self.spend_error
        run = [r for r in self.rows if (r.tenant, r.run_id) == (call.tenant, call.run_id)]
        return Spend(
            run_usd=sum((r.cost_usd for r in run), Decimal(0)),
            agent_calls=sum(1 for r in run if r.agent == call.agent and r.attempts > 0),
            invocation_tokens=sum(
                r.usage.total for r in run if r.invocation_id == call.invocation_id
            ),
        )

    async def record(self, row: LlmCall) -> None:
        if self.record_error is not None:
            raise self.record_error
        self.rows.append(row)


@dataclass
class FakeRuntime:
    sleeps: list[float] = field(default_factory=list)
    jitter_value: float = 0.5
    ticks: Iterator[int] = field(default_factory=lambda: count(0, 250))

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def runtime(self) -> Runtime:
        ids = count(1)
        return Runtime(
            sleep=self.sleep,
            jitter=lambda: self.jitter_value,
            now=lambda: NOW,
            monotonic=lambda: next(self.ticks) / 1000,
            new_id=lambda: f"llm_{next(ids)}",
        )


def routes(
    provider: ChatProvider, *, prompt_cache: bool = False, price: TokenPrice = PRICE
) -> Mapping[ChatAlias, Route]:
    def route(model: str) -> Route:
        return Route(provider, "prov", model, price, prompt_cache)

    return {"reasoning": route("model-r"), "fast": route("model-f")}


def gateway(
    provider: ChatProvider,
    store: LlmCallStore | None = None,
    *,
    budgets: Budgets = BUDGETS,
    guards: LlmGuards = GUARDS,
    retry: LlmRetry = RETRY,
    runtime: FakeRuntime | None = None,
    prompt_cache: bool = False,
    embed: EmbedProvider | None = None,
) -> LlmGateway:
    return LlmGateway(
        routes(provider, prompt_cache=prompt_cache),
        store if store is not None else MemoryLlmCallStore(),
        budgets=budgets,
        guards=guards,
        retry=retry,
        runtime=(runtime or FakeRuntime()).runtime(),
        embed=EmbedRoute(embed, "prov", "embed-model", PRICE) if embed is not None else None,
    )


def said(*blocks: Text | ToolCall, usage: Usage | None = None) -> ChatResponse:
    stop: StopReason = "tool_use" if any(isinstance(b, ToolCall) for b in blocks) else "end"
    return ChatResponse(
        message=Message(role="assistant", blocks=blocks),
        stop_reason=stop,
        usage=usage or Usage(input_tokens=1, output_tokens=1),
        model="m",
    )


def submit(arguments: JsonObject, call_id: str | None = "c1") -> ToolCall:
    return ToolCall(name=SUBMIT_TOOL, arguments=arguments, id=call_id)


# A scripted embed model: the same vector for every text, or the next of several.
class Embedder:
    def __init__(self, *vectors: tuple[float, ...]) -> None:
        self.vectors = list(vectors)
        self.calls: list[tuple[str, ...]] = []

    async def embed(self, model: str, texts: Sequence[str], dimensions: int) -> Embedded:
        self.calls.append(tuple(texts))
        vector = self.vectors.pop(0) if len(self.vectors) > 1 else self.vectors[0]
        return Embedded(vectors=tuple(vector for _ in texts), input_tokens=10 * len(texts))
