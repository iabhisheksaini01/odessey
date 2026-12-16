import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel, ValidationError
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.errors import (
    ConfigError,
    LlmOutputInvalidError,
    LlmRateLimitedError,
    LlmRecordUnavailableError,
    LlmRejectedError,
    LlmUnavailableError,
    UrmpError,
    describe_validation_error,
)
from urmp_contracts.settings import Budgets, LlmGuards, LlmRetry, TokenPrice

from urmp_control.llm.budgets import call_cost, check_run_spend, output_allowance
from urmp_control.llm.guards import check_input_size, render_untrusted, urls_outside
from urmp_control.llm.pacing import RequestPacer
from urmp_control.llm.records import LlmCall, LlmCallStore
from urmp_control.llm.types import (
    CallContext,
    ChatAlias,
    ChatRequest,
    ChatResponse,
    Embedded,
    Message,
    ToolCall,
    ToolDef,
    ToolReply,
    Usage,
)

SUBMIT_TOOL = "submit_result"
NO_USAGE = Usage(input_tokens=0, output_tokens=0)


# The one tool that ends a structured answer; its schema is the output model's (ADR-022).
def submit_tool(output: type[BaseModel]) -> ToolDef:
    return ToolDef(
        name=SUBMIT_TOOL,
        description="Submit the result. Call this exactly once.",
        parameters=output.model_json_schema(),
    )


class ChatProvider(Protocol):
    async def chat(self, model: str, request: ChatRequest) -> ChatResponse: ...


class EmbedProvider(Protocol):
    async def embed(self, model: str, texts: Sequence[str], dimensions: int) -> Embedded: ...


# A provider adapter serves both: chat for agents, embed for the rule library.
class ModelProvider(ChatProvider, EmbedProvider, Protocol):
    pass


@dataclass(frozen=True, slots=True)
class EmbedRoute:
    provider: EmbedProvider
    provider_name: str
    model: str
    price: TokenPrice | None = None
    rpm: int | None = None


@dataclass(frozen=True, slots=True)
class Route:
    provider: ChatProvider
    provider_name: str
    model: str
    price: TokenPrice
    prompt_cache: bool = False
    rpm: int | None = None


def _new_id() -> str:
    return f"llm_{uuid4().hex}"


def _now() -> datetime:
    return datetime.now(UTC)


# Clock, sleep, jitter and ids, passed in so tests can fix them. Jitter spreads retries; it
# guards nothing, so the plain generator is enough.
@dataclass(frozen=True, slots=True)
class Runtime:
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    jitter: Callable[[], float] = random.random
    now: Callable[[], datetime] = _now
    monotonic: Callable[[], float] = time.monotonic
    new_id: Callable[[], str] = _new_id


# A submission that failed a check: reason says why, reply answers the model's turn with it.
# Callers either retry once with the reply or give up (ADR-029, ADR-030).
class SubmissionRejectedError(Exception):
    def __init__(self, reason: str, reply: Message) -> None:
        super().__init__(reason)
        self.reason = reason
        self.reply = reply


def feedback_reply(message: Message, reason: str) -> Message:
    # Every call the model made needs a reply before the next turn.
    replies = tuple(
        ToolReply(name=block.name, content={"error": reason}, call_id=block.id)
        for block in message.blocks
        if isinstance(block, ToolCall)
    )
    return Message(role="user", blocks=replies) if replies else Message.user(reason)


def malformed_reason(error: LlmOutputInvalidError) -> str:
    return f"the last reply was not a valid {SUBMIT_TOOL} call ({error}). Call {SUBMIT_TOOL} once."


class _RejectedError(Exception):
    def __init__(self, reason: str, feedback: tuple[Message, ...]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.feedback = feedback


@dataclass(slots=True)
class _Attempts:
    count: int = 0
    response: ChatResponse | None = field(default=None)


# Code names an alias; the profile decides which provider and model serve it (ADR-022). Every
# call passes the guards, the budgets and the retry policy here, and is recorded in llm_calls,
# whether it was sent, refused or failed (doc 10, 4.1; ADR-029).
class LlmGateway:
    def __init__(
        self,
        routes: Mapping[ChatAlias, Route],
        store: LlmCallStore,
        *,
        budgets: Budgets,
        guards: LlmGuards,
        retry: LlmRetry,
        runtime: Runtime | None = None,
        embed: EmbedRoute | None = None,
    ) -> None:
        self._routes = dict(routes)
        self._embed = embed
        self._store = store
        self._budgets = budgets
        self._guards = guards
        self._allowed_hosts = frozenset(guards.allowed_url_hosts)
        self._retry = retry
        self._runtime = runtime or Runtime()
        self._pacers = self._build_pacers()

    # One pacer per provider model, since a quota counts a model's requests whichever alias
    # sent them; two aliases on one model naming different rates get the lower.
    def _build_pacers(self) -> dict[tuple[str, str], RequestPacer]:
        rates: dict[tuple[str, str], int] = {}
        paced: list[Route | EmbedRoute] = [*self._routes.values()]
        if self._embed is not None:
            paced.append(self._embed)
        for route in paced:
            if route.rpm is not None:
                key = (route.provider_name, route.model)
                rates[key] = min(rates.get(key, route.rpm), route.rpm)
        clock, sleep = self._runtime.monotonic, self._runtime.sleep
        return {key: RequestPacer(rpm, clock, sleep) for key, rpm in rates.items()}

    def route(self, alias: ChatAlias) -> Route:
        return self._routes[alias]

    async def invoke(
        self, alias: ChatAlias, request: ChatRequest, call: CallContext
    ) -> ChatResponse:
        route = self._routes[alias]
        at, start = self._runtime.now(), self._runtime.monotonic()
        attempts = _Attempts()
        try:
            response = await self._send(route, request, call, attempts)
        except LlmRecordUnavailableError:
            raise
        except UrmpError as error:
            await self._record(alias, route, call, at, start, attempts, f"error:{error.code}")
            raise
        await self._record(alias, route, call, at, start, attempts, "ok")
        return response

    async def _send(
        self, route: Route, request: ChatRequest, call: CallContext, attempts: _Attempts
    ) -> ChatResponse:
        prepared = render_untrusted(request)
        check_input_size(prepared, self._guards.max_input_chars)
        allowance = output_allowance(self._budgets, await self._store.spend(call), call)
        sent = replace(
            prepared,
            max_output_tokens=min(prepared.max_output_tokens, allowance),
            cache_system=route.prompt_cache,
        )
        pacer = self._pacers.get((route.provider_name, route.model))
        while True:
            attempts.count += 1
            if pacer is not None:
                await pacer.wait_turn()
            try:
                attempts.response = await route.provider.chat(route.model, sent)
            except LlmUnavailableError as error:
                if attempts.count > self._retry.max_retries:
                    raise
                await self._runtime.sleep(self._wait(error, attempts.count))
                continue
            return attempts.response

    # A wait the provider named is taken as it is, up to max_rate_wait_seconds; a longer one
    # (a daily quota, say) is the caller's to handle (ADR-042).
    def _wait(self, error: LlmUnavailableError, attempt: int) -> float:
        if isinstance(error, LlmRateLimitedError) and error.retry_after_seconds is not None:
            if error.retry_after_seconds > self._retry.max_rate_wait_seconds:
                raise error
            return error.retry_after_seconds
        return self._delay(attempt)

    # Exponential backoff with full jitter: attempt n waits a random part of base * 2^(n-1),
    # capped at max_seconds.
    def _delay(self, attempt: int) -> float:
        ceiling = min(self._retry.max_seconds, self._retry.base_seconds * 2.0 ** (attempt - 1))
        return ceiling * self._runtime.jitter()

    async def _record(
        self,
        alias: ChatAlias,
        route: Route,
        call: CallContext,
        at: datetime,
        start: float,
        attempts: _Attempts,
        outcome: str,
    ) -> None:
        response = attempts.response if outcome == "ok" else None
        usage = response.usage if response is not None else NO_USAGE
        await self._store.record(
            LlmCall(
                id=self._runtime.new_id(),
                at=at,
                tenant=call.tenant,
                run_id=call.run_id,
                agent=call.agent,
                invocation_id=call.invocation_id,
                prompt_version=call.prompt_version,
                model_alias=alias,
                provider=route.provider_name,
                model_id=route.model,
                usage=usage,
                cost_usd=call_cost(usage, route.price) if response is not None else Decimal(0),
                latency_ms=round((self._runtime.monotonic() - start) * 1000),
                attempts=attempts.count,
                stop_reason=response.stop_reason if response is not None else None,
                output_sha256=(
                    sha256_digest(canonical_json(asdict(response.message)))
                    if response is not None
                    else None
                ),
                guardrail_action=response.guardrail if response is not None else "NONE",
                outcome=outcome,
            )
        )

    # Vectors of different models do not compare; the rule library keys them by this name.
    @property
    def embed_model(self) -> str | None:
        return self._embed.model if self._embed is not None else None

    # Embeddings for the rule library's similarity search (ADR-063), on the profile's embed route:
    # the same retries, pacing and llm_calls record as chat. Every vector must have exactly
    # dimensions values, or the call fails rather than store a vector the index cannot compare.
    async def embed(
        self, texts: Sequence[str], call: CallContext, dimensions: int
    ) -> tuple[tuple[float, ...], ...]:
        route = self._embed
        if route is None:
            raise ConfigError("the profile has no embed route")
        size = sum(len(t) for t in texts)
        if size > self._guards.max_input_chars:
            raise LlmRejectedError(f"embed input of {size} characters is over the limit")
        at, start = self._runtime.now(), self._runtime.monotonic()
        pacer = self._pacers.get((route.provider_name, route.model))
        attempts, outcome, found = 0, "ok", None
        try:
            check_run_spend(self._budgets, await self._store.spend(call), call)
            while True:
                attempts += 1
                if pacer is not None:
                    await pacer.wait_turn()
                try:
                    found = await route.provider.embed(route.model, texts, dimensions)
                    break
                except LlmUnavailableError as error:
                    if attempts > self._retry.max_retries:
                        raise
                    await self._runtime.sleep(self._wait(error, attempts))
            bad = [n for n, v in enumerate(found.vectors) if len(v) != dimensions]
            if len(found.vectors) != len(texts) or bad:
                raise LlmOutputInvalidError(
                    f"embed returned {len(found.vectors)} vectors for {len(texts)} texts, "
                    f"{len(bad)} not of {dimensions} values"
                )
        except UrmpError as error:
            outcome = f"error:{error.code}"
            raise
        finally:
            await self._record_embed(route, call, at, start, attempts, outcome, found)
        return found.vectors

    async def _record_embed(
        self,
        route: EmbedRoute,
        call: CallContext,
        at: datetime,
        start: float,
        attempts: int,
        outcome: str,
        found: Embedded | None,
    ) -> None:
        # A reply is billed even when its vectors are unusable.
        usage = Usage(input_tokens=found.input_tokens, output_tokens=0) if found else NO_USAGE
        price = route.price
        await self._store.record(
            LlmCall(
                id=self._runtime.new_id(),
                at=at,
                tenant=call.tenant,
                run_id=call.run_id,
                agent=call.agent,
                invocation_id=call.invocation_id,
                prompt_version=call.prompt_version,
                model_alias="embed",
                provider=route.provider_name,
                model_id=route.model,
                usage=usage,
                cost_usd=call_cost(usage, price) if found and price is not None else Decimal(0),
                latency_ms=round((self._runtime.monotonic() - start) * 1000),
                attempts=attempts,
                stop_reason=None,
                output_sha256=(
                    sha256_digest(canonical_json([list(v) for v in found.vectors]))
                    if found
                    else None
                ),
                guardrail_action="NONE",
                outcome=outcome,
            )
        )

    # Structured output is a forced tool call validated against the model, retried once with
    # the validation error, then a failure for a human decision (coding standards).
    async def invoke_structured[M: BaseModel](
        self, alias: ChatAlias, request: ChatRequest, output: type[M], call: CallContext
    ) -> M:
        first = replace(
            request, tools=(*request.tools, submit_tool(output)), force_tool=SUBMIT_TOOL
        )
        try:
            return await self._submitted(alias, first, output, call)
        except _RejectedError as rejected:
            retry = replace(first, messages=(*first.messages, *rejected.feedback))
        try:
            return await self._submitted(alias, retry, output, call)
        except _RejectedError as rejected:
            raise LlmOutputInvalidError(f"{alias}: {rejected.reason}") from None

    async def _submitted[M: BaseModel](
        self, alias: ChatAlias, request: ChatRequest, output: type[M], call: CallContext
    ) -> M:
        try:
            response = await self.invoke(alias, request, call)
        except LlmOutputInvalidError as error:
            reason = malformed_reason(error)
            raise _RejectedError(reason, (Message.user(reason),)) from None
        try:
            return self.accept_submission(response.message, output)
        except SubmissionRejectedError as rejected:
            raise _RejectedError(rejected.reason, (response.message, rejected.reply)) from None

    # The checks every structured answer passes: one submit call and nothing else, the output
    # schema, then the URL guard. Agents run them on each submission too (ADR-030).
    def accept_submission[M: BaseModel](self, message: Message, output: type[M]) -> M:
        calls = [b for b in message.blocks if isinstance(b, ToolCall)]
        if len(calls) != 1 or calls[0].name != SUBMIT_TOOL:
            reason = (
                f"expected one {SUBMIT_TOOL} call and no other call, got {len(calls)} call(s). "
                f"Call {SUBMIT_TOOL} once."
            )
            raise SubmissionRejectedError(reason, feedback_reply(message, reason))
        try:
            result = output.model_validate(calls[0].arguments)
        except ValidationError as error:
            reason = f"{SUBMIT_TOOL} arguments are invalid: {describe_validation_error(error)}"
            raise SubmissionRejectedError(reason, feedback_reply(message, reason)) from None
        # The URLs themselves stay out of the reason: it goes back to the model and into errors.
        outside = urls_outside(result.model_dump(mode="json"), self._allowed_hosts)
        if outside:
            reason = (
                f"{SUBMIT_TOOL} arguments hold {outside} URL(s) on hosts that are not allowed. "
                "Leave URLs out."
            )
            raise SubmissionRejectedError(reason, feedback_reply(message, reason))
        return result
