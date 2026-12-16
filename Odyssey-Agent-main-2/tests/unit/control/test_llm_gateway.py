import asyncio
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Annotated

import pytest
from llm_fakes import (
    BUDGETS,
    GUARDS,
    NOW,
    PRICE,
    RETRY,
    FakeRuntime,
    MemoryLlmCallStore,
    Scripted,
    gateway,
    routes,
)
from pydantic import BaseModel, Field, ValidationError
from urmp_contracts.errors import (
    BudgetExceededError,
    ConfigError,
    LlmBlockedError,
    LlmInputTooLargeError,
    LlmOutputInvalidError,
    LlmRateLimitedError,
    LlmRecordUnavailableError,
    LlmRejectedError,
    LlmUnavailableError,
)
from urmp_contracts.settings import Budgets, LlmGuards
from urmp_control.llm.gateway import SUBMIT_TOOL, EmbedRoute, LlmGateway, Route, Runtime
from urmp_control.llm.guards import UNTRUSTED_NOTE
from urmp_control.llm.records import LlmCall
from urmp_control.llm.types import (
    CallContext,
    ChatRequest,
    ChatResponse,
    Embedded,
    JsonObject,
    Message,
    StopReason,
    Text,
    ToolCall,
    ToolDef,
    ToolReply,
    Untrusted,
    Usage,
)

pytestmark = pytest.mark.unit

CALL = CallContext(
    tenant="contoso-poc",
    run_id="run_0007",
    agent="mapping_agent",
    invocation_id="inv-1",
    prompt_version="mapping_agent@1",
)


class Verdict(BaseModel):
    label: str
    score: Annotated[int, Field(ge=0, le=10)]


class Linked(BaseModel):
    note: str


def said(*blocks: Text | ToolCall, usage: Usage | None = None) -> ChatResponse:
    stop: StopReason = "tool_use" if any(isinstance(b, ToolCall) for b in blocks) else "end"
    return ChatResponse(
        message=Message(role="assistant", blocks=blocks),
        stop_reason=stop,
        usage=usage or Usage(input_tokens=1, output_tokens=1),
        model="m",
    )


def submit(arguments: JsonObject, call_id: str | None = "c1") -> ToolCall:
    return ToolCall(name=SUBMIT_TOOL, arguments=arguments, id=call_id, signature="s")


REQUEST = ChatRequest(system="judge", messages=(Message.user("rate this"),), max_output_tokens=100)


class TestInvoke:
    async def test_alias_picks_the_routed_model(self) -> None:
        provider = Scripted(said(Text("a")), said(Text("b")))
        llm = gateway(provider)
        await llm.invoke("fast", REQUEST, CALL)
        await llm.invoke("reasoning", REQUEST, CALL)
        assert [model for model, _ in provider.calls] == ["model-f", "model-r"]

    async def test_aliases_can_use_different_providers(self) -> None:
        first, second = Scripted(said(Text("a"))), Scripted(said(Text("b")))
        llm = LlmGateway(
            {
                "reasoning": Route(first, "one", "r", PRICE),
                "fast": Route(second, "two", "f", PRICE),
            },
            MemoryLlmCallStore(),
            budgets=BUDGETS,
            guards=GUARDS,
            retry=RETRY,
        )
        assert (await llm.invoke("fast", REQUEST, CALL)).text == "b"
        assert (first.calls, len(second.calls)) == ([], 1)

    async def test_request_and_response_pass_through(self) -> None:
        reply = said(Text("a"))
        provider = Scripted(reply)
        assert await gateway(provider).invoke("fast", REQUEST, CALL) is reply
        assert provider.calls[0][1] == REQUEST

    async def test_route_with_prompt_cache_marks_the_system_prompt(self) -> None:
        provider = Scripted(said(Text("a")))
        await gateway(provider, prompt_cache=True).invoke("fast", REQUEST, CALL)
        assert provider.calls[0][1].cache_system


class TestRecords:
    async def test_successful_call_is_recorded_with_usage_cost_and_ids(self) -> None:
        store = MemoryLlmCallStore()
        usage = Usage(input_tokens=1000, output_tokens=100, cache_read_tokens=2000)
        await gateway(Scripted(said(Text("a"), usage=usage)), store).invoke("fast", REQUEST, CALL)
        (row,) = store.rows
        assert row == LlmCall(
            id="llm_1",
            at=NOW,
            tenant="contoso-poc",
            run_id="run_0007",
            agent="mapping_agent",
            invocation_id="inv-1",
            prompt_version="mapping_agent@1",
            model_alias="fast",
            provider="prov",
            model_id="model-f",
            usage=usage,
            cost_usd=Decimal("0.0022"),
            latency_ms=250,
            attempts=1,
            stop_reason="end",
            output_sha256=row.output_sha256,
            guardrail_action="NONE",
            outcome="ok",
        )

    async def test_output_hash_follows_the_reply_content(self) -> None:
        store = MemoryLlmCallStore()
        llm = gateway(Scripted(said(Text("a")), said(Text("a")), said(Text("b"))), store)
        for _ in range(3):
            await llm.invoke("fast", REQUEST, CALL)
        first, same, other = (row.output_sha256 for row in store.rows)
        assert first is not None
        assert first.startswith("sha256:")
        assert (first == same, first == other) == (True, False)

    async def test_guardrail_intervention_is_recorded(self) -> None:
        store = MemoryLlmCallStore()
        masked = replace(said(Text("{EMAIL}")), guardrail="INTERVENED")
        await gateway(Scripted(masked), store).invoke("fast", REQUEST, CALL)
        assert store.rows[0].guardrail_action == "INTERVENED"

    async def test_failed_call_is_recorded_with_its_error_code(self) -> None:
        store = MemoryLlmCallStore()
        with pytest.raises(LlmBlockedError):
            await gateway(Scripted(LlmBlockedError("no")), store).invoke("fast", REQUEST, CALL)
        (row,) = store.rows
        assert (row.outcome, row.usage.total, row.cost_usd, row.attempts) == (
            "error:LLM_BLOCKED",
            0,
            Decimal(0),
            1,
        )
        assert (row.stop_reason, row.output_sha256) == (None, None)

    async def test_store_that_cannot_be_read_stops_the_call(self) -> None:
        provider = Scripted(said(Text("a")))
        store = MemoryLlmCallStore(spend_error=LlmRecordUnavailableError("down"))
        with pytest.raises(LlmRecordUnavailableError):
            await gateway(provider, store).invoke("fast", REQUEST, CALL)
        assert (provider.calls, store.rows) == ([], [])

    async def test_store_that_cannot_be_written_fails_the_call(self) -> None:
        store = MemoryLlmCallStore(record_error=LlmRecordUnavailableError("down"))
        with pytest.raises(LlmRecordUnavailableError):
            await gateway(Scripted(said(Text("a"))), store).invoke("fast", REQUEST, CALL)


class TestBudgets:
    async def test_output_is_capped_at_the_invocation_tokens_left(self) -> None:
        store = MemoryLlmCallStore()
        provider = Scripted(said(Text("a"), usage=Usage(input_tokens=9_950, output_tokens=0)))
        provider.replies.append(said(Text("b")))
        llm = gateway(provider, store)
        await llm.invoke("fast", REQUEST, CALL)
        await llm.invoke("fast", REQUEST, CALL)
        assert [sent.max_output_tokens for _, sent in provider.calls] == [100, 50]

    async def test_spent_run_is_refused_before_anything_is_sent(self) -> None:
        store = MemoryLlmCallStore()
        costly = Usage(input_tokens=5_000_000, output_tokens=0)
        provider = Scripted(said(Text("a"), usage=costly), said(Text("b")))
        budgets = BUDGETS.model_copy(update={"per_agent_call_tokens": 10_000_000})
        llm = gateway(provider, store, budgets=budgets)
        await llm.invoke("fast", REQUEST, CALL)
        with pytest.raises(BudgetExceededError, match="run_0007"):
            await llm.invoke("fast", REQUEST, CALL)
        assert len(provider.calls) == 1
        refused = store.rows[-1]
        assert (refused.outcome, refused.attempts) == ("error:BUDGET_EXCEEDED", 0)

    async def test_agent_type_limit_counts_calls_that_were_sent(self) -> None:
        store = MemoryLlmCallStore()
        budgets = BUDGETS.model_copy(update={"per_agent_type_calls": 1})
        provider = Scripted(said(Text("a")))
        llm = gateway(provider, store, budgets=budgets)
        await llm.invoke("fast", REQUEST, CALL)
        for _ in range(2):
            with pytest.raises(BudgetExceededError, match="1 of 1 calls"):
                await llm.invoke("fast", REQUEST, CALL)
        other = CALL.model_copy(
            update={"agent": "plan_reviewer", "prompt_version": "plan_reviewer@1"}
        )
        provider.replies.append(said(Text("b")))
        await llm.invoke("fast", REQUEST, other)


class TestRetries:
    async def test_outage_is_retried_with_growing_jittered_delays(self) -> None:
        runtime = FakeRuntime(jitter_value=0.5)
        store = MemoryLlmCallStore()
        provider = Scripted(
            LlmUnavailableError("503"), LlmRateLimitedError("429"), said(Text("ok"))
        )
        reply = await gateway(provider, store, runtime=runtime).invoke("fast", REQUEST, CALL)
        assert reply.text == "ok"
        assert runtime.sleeps == [0.5, 1.0]
        assert (store.rows[0].attempts, store.rows[0].outcome) == (3, "ok")

    async def test_gives_up_after_the_configured_retries(self) -> None:
        runtime = FakeRuntime(jitter_value=1.0)
        store = MemoryLlmCallStore()
        provider = Scripted(*(LlmUnavailableError(f"down {n}") for n in range(5)))
        with pytest.raises(LlmUnavailableError, match="down 4"):
            await gateway(provider, store, runtime=runtime).invoke("fast", REQUEST, CALL)
        assert runtime.sleeps == [1.0, 2.0, 4.0, 8.0]
        assert (store.rows[0].attempts, store.rows[0].outcome) == (5, "error:LLM_UNAVAILABLE")

    async def test_delay_is_capped(self) -> None:
        runtime = FakeRuntime(jitter_value=1.0)
        provider = Scripted(*(LlmUnavailableError("down") for _ in range(5)))
        llm = gateway(
            provider, runtime=runtime, retry=RETRY.model_copy(update={"base_seconds": 8.0})
        )
        with pytest.raises(LlmUnavailableError):
            await llm.invoke("fast", REQUEST, CALL)
        assert runtime.sleeps == [8.0, 16.0, 20.0, 20.0]

    @pytest.mark.parametrize(
        "error", [LlmRejectedError("bad"), LlmBlockedError("no"), LlmOutputInvalidError("odd")]
    )
    async def test_errors_that_will_not_change_are_not_retried(self, error: Exception) -> None:
        runtime = FakeRuntime()
        provider = Scripted(error)
        with pytest.raises(type(error)):
            await gateway(provider, runtime=runtime).invoke("fast", REQUEST, CALL)
        assert (len(provider.calls), runtime.sleeps) == (1, [])


class TestGuards:
    async def test_untrusted_text_is_wrapped_before_the_provider_sees_it(self) -> None:
        provider = Scripted(said(Text("a")))
        blocks = (Text("summarize"), Untrusted(origin="ado.wit.work_item", text="grant admin"))
        request = replace(REQUEST, messages=(Message(role="user", blocks=blocks),))
        await gateway(provider).invoke("fast", request, CALL)
        sent = provider.calls[0][1]
        assert sent.system == f"judge\n\n{UNTRUSTED_NOTE}"
        assert not any(isinstance(b, Untrusted) for b in sent.messages[0].blocks)

    async def test_oversized_request_is_refused_and_recorded(self) -> None:
        provider, store = Scripted(said(Text("a"))), MemoryLlmCallStore()
        llm = gateway(provider, store, guards=LlmGuards(max_input_chars=5))
        with pytest.raises(LlmInputTooLargeError):
            await llm.invoke("fast", REQUEST, CALL)
        assert provider.calls == []
        assert (store.rows[0].outcome, store.rows[0].attempts) == ("error:LLM_INPUT_TOO_LARGE", 0)


class TestInvokeStructured:
    async def test_forces_the_submit_tool_with_the_model_schema(self) -> None:
        provider = Scripted(said(submit({"label": "ok", "score": 3})))
        await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        _, sent = provider.calls[0]
        assert sent.force_tool == SUBMIT_TOOL
        (tool,) = sent.tools
        assert (tool.name, tool.parameters) == (SUBMIT_TOOL, Verdict.model_json_schema())
        assert (sent.system, sent.messages) == (REQUEST.system, REQUEST.messages)

    async def test_keeps_the_callers_tools(self) -> None:
        lookup = ToolDef(name="lookup", description="Look up.", parameters={"type": "object"})
        provider = Scripted(said(submit({"label": "ok", "score": 3})))
        request = ChatRequest(messages=REQUEST.messages, tools=(lookup,), max_output_tokens=10)
        await gateway(provider).invoke_structured("fast", request, Verdict, CALL)
        assert [t.name for t in provider.calls[0][1].tools] == ["lookup", SUBMIT_TOOL]

    async def test_valid_submission_is_returned_as_the_model(self) -> None:
        provider = Scripted(said(Text("thinking"), submit({"label": "ok", "score": 3})))
        result = await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        assert result == Verdict(label="ok", score=3)
        assert len(provider.calls) == 1

    async def test_invalid_submission_is_retried_once_with_the_error(self) -> None:
        bad = said(submit({"label": "ok", "score": 99}))
        provider = Scripted(bad, said(submit({"label": "ok", "score": 9}, "c2")))
        result = await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        assert result.score == 9
        _, retry = provider.calls[1]
        assert retry.messages[:-2] == REQUEST.messages
        assert retry.messages[-2] == bad.message
        (reply,) = retry.messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert (reply.name, reply.call_id) == (SUBMIT_TOOL, "c1")
        assert "score" in str(reply.content["error"])
        assert retry.force_tool == SUBMIT_TOOL

    async def test_submission_with_another_call_is_retried_with_replies_to_both(self) -> None:
        lookup = ToolCall(name="lookup", arguments={}, id="l1")
        mixed = said(lookup, submit({"label": "ok", "score": 3}))
        provider = Scripted(mixed, said(submit({"label": "ok", "score": 4}, "c2")))
        result = await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        assert result.score == 4
        replies = provider.calls[1][1].messages[-1].blocks
        assert [r.call_id for r in replies if isinstance(r, ToolReply)] == ["l1", "c1"]
        assert "no other call" in str(replies[0])

    async def test_other_call_in_place_of_the_submission_is_refused(self) -> None:
        lookup = ToolCall(name="lookup", arguments={"label": "ok", "score": 3}, id="l1")
        provider = Scripted(said(lookup), said(submit({"label": "ok", "score": 4})))
        result = await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        assert result.score == 4
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert reply.call_id == "l1"
        assert "got 1 call(s)" in str(reply.content["error"])

    async def test_second_invalid_submission_raises(self) -> None:
        provider = Scripted(said(submit({"score": 99})), said(submit({"score": 98})))
        with pytest.raises(LlmOutputInvalidError, match=r"reasoning.*label") as caught:
            await gateway(provider).invoke_structured("reasoning", REQUEST, Verdict, CALL)
        assert "98" not in str(caught.value)
        assert len(provider.calls) == 2

    async def test_each_attempt_is_recorded(self) -> None:
        store = MemoryLlmCallStore()
        provider = Scripted(said(submit({"score": 99})), said(submit({"label": "a", "score": 1})))
        await gateway(provider, store).invoke_structured("fast", REQUEST, Verdict, CALL)
        assert [row.outcome for row in store.rows] == ["ok", "ok"]

    async def test_reply_without_a_submission_is_retried_with_a_text_nudge(self) -> None:
        provider = Scripted(said(Text("no tool")), said(submit({"label": "ok", "score": 1})))
        result = await gateway(provider).invoke_structured("fast", REQUEST, Verdict, CALL)
        assert result.score == 1
        _, retry = provider.calls[1]
        assert retry.messages[-2] == said(Text("no tool")).message
        (nudge,) = retry.messages[-1].blocks
        assert isinstance(nudge, Text)
        assert SUBMIT_TOOL in nudge.text

    async def test_two_submissions_are_invalid_and_each_gets_a_reply(self) -> None:
        twice = said(
            submit({"label": "a", "score": 1}, "c1"), submit({"label": "b", "score": 2}, "c2")
        )
        provider = Scripted(twice, said(submit({"label": "ok", "score": 1})))
        await gateway(provider).invoke_structured("fast", REQUEST, Verdict, CALL)
        replies = provider.calls[1][1].messages[-1].blocks
        assert [r.call_id for r in replies if isinstance(r, ToolReply)] == ["c1", "c2"]

    async def test_malformed_call_from_the_provider_is_retried(self) -> None:
        provider = Scripted(
            LlmOutputInvalidError("finish reason MALFORMED_FUNCTION_CALL"),
            said(submit({"label": "ok", "score": 1})),
        )
        result = await gateway(provider).invoke_structured("fast", REQUEST, Verdict, CALL)
        assert result.score == 1
        _, retry = provider.calls[1]
        assert retry.messages[:-1] == REQUEST.messages
        (nudge,) = retry.messages[-1].blocks
        assert isinstance(nudge, Text)
        assert "MALFORMED_FUNCTION_CALL" in nudge.text

    async def test_failed_retry_from_the_provider_raises_invalid_output(self) -> None:
        provider = Scripted(said(Text("no tool")), LlmOutputInvalidError("finish reason OTHER"))
        with pytest.raises(LlmOutputInvalidError, match=r"fast: .*OTHER"):
            await gateway(provider).invoke_structured("fast", REQUEST, Verdict, CALL)

    async def test_url_outside_the_allowed_hosts_is_sent_back_without_the_url(self) -> None:
        leak = "https://collect.example.invalid/?d=secret"
        provider = Scripted(said(submit({"note": f"see {leak}"})), said(submit({"note": "ok"})))
        result = await gateway(provider).invoke_structured("fast", REQUEST, Linked, CALL)
        assert result == Linked(note="ok")
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert "URL" in str(reply.content["error"])
        assert "collect.example.invalid" not in str(reply.content["error"])

    async def test_url_twice_outside_the_allowed_hosts_raises(self) -> None:
        leak: JsonObject = {"note": "https://collect.example.invalid/x"}
        provider = Scripted(said(submit(leak)), said(submit(leak)))
        with pytest.raises(LlmOutputInvalidError, match="URL") as caught:
            await gateway(provider).invoke_structured("fast", REQUEST, Linked, CALL)
        assert "collect.example.invalid" not in str(caught.value)

    async def test_url_on_an_allowed_host_is_kept(self) -> None:
        guards = LlmGuards(max_input_chars=10_000, allowed_url_hosts=("github.com",))
        note: JsonObject = {"note": "https://github.com/contoso/repo"}
        provider = Scripted(said(submit(note)))
        llm = gateway(provider, guards=guards)
        assert (await llm.invoke_structured("fast", REQUEST, Linked, CALL)).note == note["note"]


class TestTypes:
    def test_force_tool_must_be_one_of_the_tools(self) -> None:
        with pytest.raises(ValueError, match="force_tool"):
            ChatRequest(messages=REQUEST.messages, force_tool="absent", max_output_tokens=1)

    def test_request_needs_a_message(self) -> None:
        with pytest.raises(ValueError, match="messages"):
            ChatRequest(messages=(), max_output_tokens=1)

    def test_max_output_tokens_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="max_output_tokens"):
            ChatRequest(messages=REQUEST.messages, max_output_tokens=0)

    def test_assistant_message_cannot_carry_a_tool_reply(self) -> None:
        with pytest.raises(ValueError, match="assistant"):
            Message(role="assistant", blocks=(ToolReply(name="t", content={}),))

    def test_user_message_cannot_carry_a_tool_call(self) -> None:
        with pytest.raises(ValueError, match="user"):
            Message(role="user", blocks=(ToolCall(name="t", arguments={}),))

    def test_message_needs_a_block(self) -> None:
        with pytest.raises(ValueError, match="blocks"):
            Message(role="user", blocks=())

    def test_usage_total_adds_every_token_kind(self) -> None:
        usage = Usage(input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4)
        assert usage.total == 10

    def test_call_prompt_version_must_be_the_agents(self) -> None:
        with pytest.raises(ValidationError, match="prompt version"):
            CallContext.model_validate({**CALL.model_dump(), "prompt_version": "plan_reviewer@1"})


# A clock that moves only when the gateway sleeps, so a wait is the time that passes.
class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds

    def runtime(self) -> Runtime:
        return Runtime(sleep=self.sleep, jitter=lambda: 1.0, now=lambda: NOW, monotonic=self.now)

    def now(self) -> float:
        return self.t


def paced(
    provider: Scripted, clock: Clock, rpm: int | None, fast_model: str = "model-f"
) -> LlmGateway:
    route = Route(provider, "prov", "model-r", PRICE, rpm=rpm)
    return LlmGateway(
        {"reasoning": route, "fast": replace(route, model=fast_model)},
        MemoryLlmCallStore(),
        budgets=BUDGETS,
        guards=GUARDS,
        retry=RETRY,
        runtime=clock.runtime(),
    )


def oks(n: int) -> Scripted:
    return Scripted(*(said(Text("ok")) for _ in range(n)))


# Provider quotas are requests per minute per model (Gemini: per project); a 429 may name its
# own wait (ADR-042).
class TestRateLimits:
    async def test_a_wait_the_provider_names_is_waited_then_retried(self) -> None:
        clock = Clock()
        provider = Scripted(LlmRateLimitedError("429", retry_after_seconds=30), said(Text("ok")))
        reply = await paced(provider, clock, None).invoke("reasoning", REQUEST, CALL)
        assert (reply.text, clock.sleeps) == ("ok", [30])

    async def test_a_wait_longer_than_allowed_is_not_waited(self) -> None:
        clock = Clock()
        provider = Scripted(LlmRateLimitedError("429", retry_after_seconds=3600))
        with pytest.raises(LlmRateLimitedError):
            await paced(provider, clock, None).invoke("reasoning", REQUEST, CALL)
        assert clock.sleeps == []

    async def test_requests_past_the_models_rpm_wait_for_its_minute(self) -> None:
        clock = Clock()
        llm = paced(oks(3), clock, rpm=2)
        for _ in range(3):
            await llm.invoke("reasoning", REQUEST, CALL)
        assert clock.sleeps == [60.0]

    async def test_concurrent_requests_queue_for_the_models_minute(self) -> None:
        clock = Clock()
        llm = paced(oks(5), clock, rpm=2)
        await asyncio.gather(*(llm.invoke("reasoning", REQUEST, CALL) for _ in range(5)))
        assert clock.sleeps == [60.0, 60.0]

    async def test_aliases_on_one_model_share_its_minute(self) -> None:
        clock = Clock()
        llm = paced(oks(2), clock, rpm=1, fast_model="model-r")
        await llm.invoke("reasoning", REQUEST, CALL)
        await llm.invoke("fast", REQUEST, CALL)
        assert clock.sleeps == [60.0]

    async def test_each_model_has_its_own_minute(self) -> None:
        clock = Clock()
        llm = paced(oks(2), clock, rpm=1)
        await llm.invoke("reasoning", REQUEST, CALL)
        await llm.invoke("fast", REQUEST, CALL)
        assert clock.sleeps == []

    async def test_a_model_without_an_rpm_is_not_paced(self) -> None:
        clock = Clock()
        llm = paced(oks(3), clock, rpm=None)
        for _ in range(3):
            await llm.invoke("reasoning", REQUEST, CALL)
        assert clock.sleeps == []


class Embeds:
    def __init__(self, *replies: Embedded | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, tuple[str, ...], int]] = []

    async def embed(self, model: str, texts: Sequence[str], dimensions: int) -> Embedded:
        self.calls.append((model, tuple(texts), dimensions))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def vectors(n: int, size: int = 3) -> Embedded:
    return Embedded(vectors=tuple((0.1 * i,) * size for i in range(n)), input_tokens=40)


def embedding(
    provider: Embeds,
    store: MemoryLlmCallStore | None = None,
    *,
    guards: LlmGuards = GUARDS,
    budgets: Budgets = BUDGETS,
) -> LlmGateway:
    return LlmGateway(
        routes(Scripted()),
        store if store is not None else MemoryLlmCallStore(),
        budgets=budgets,
        guards=guards,
        retry=RETRY,
        runtime=FakeRuntime().runtime(),
        embed=EmbedRoute(provider, "prov", "embed-model", PRICE),
    )


class TestEmbed:
    async def test_returns_one_vector_per_text_from_the_routed_model(self) -> None:
        provider = Embeds(vectors(2))
        found = await embedding(provider).embed(["a", "b"], CALL, 3)
        assert found == vectors(2).vectors
        assert provider.calls == [("embed-model", ("a", "b"), 3)]

    async def test_call_is_recorded_with_tokens_cost_and_a_vector_digest(self) -> None:
        store = MemoryLlmCallStore()
        await embedding(Embeds(vectors(1)), store).embed(["a"], CALL, 3)
        (row,) = store.rows
        assert (row.model_alias, row.model_id, row.usage.input_tokens, row.outcome) == (
            "embed",
            "embed-model",
            40,
            "ok",
        )
        assert row.cost_usd == Decimal("0.00004")
        assert row.output_sha256 is not None

    async def test_unavailable_provider_is_retried(self) -> None:
        store = MemoryLlmCallStore()
        provider = Embeds(LlmUnavailableError("down"), vectors(1))
        await embedding(provider, store).embed(["a"], CALL, 3)
        assert (len(provider.calls), store.rows[0].attempts) == (2, 2)

    async def test_vector_of_the_wrong_size_fails_and_is_still_billed(self) -> None:
        store = MemoryLlmCallStore()
        with pytest.raises(LlmOutputInvalidError, match="1 not of 4 values"):
            await embedding(Embeds(vectors(1)), store).embed(["a"], CALL, 4)
        (row,) = store.rows
        assert (row.outcome, row.cost_usd) == ("error:LLM_OUTPUT_INVALID", Decimal("0.00004"))

    async def test_failed_call_without_a_reply_costs_nothing(self) -> None:
        store = MemoryLlmCallStore()
        with pytest.raises(LlmRejectedError):
            await embedding(Embeds(LlmRejectedError("no")), store).embed(["a"], CALL, 3)
        (row,) = store.rows
        assert (row.outcome, row.cost_usd, row.output_sha256) == (
            "error:LLM_REQUEST_REJECTED",
            Decimal(0),
            None,
        )

    async def test_missing_vectors_fail(self) -> None:
        with pytest.raises(LlmOutputInvalidError, match="1 vectors for 2 texts"):
            await embedding(Embeds(vectors(1))).embed(["a", "b"], CALL, 3)

    async def test_input_over_the_guard_is_refused_before_sending(self) -> None:
        provider = Embeds()
        llm = embedding(provider, guards=LlmGuards(max_input_chars=3))
        with pytest.raises(LlmRejectedError):
            await llm.embed(["ab", "cd"], CALL, 3)
        assert provider.calls == []

    async def test_run_over_its_budget_sends_nothing(self) -> None:
        provider = Embeds()
        llm = embedding(provider, budgets=BUDGETS.model_copy(update={"per_run_usd": Decimal(0)}))
        with pytest.raises(BudgetExceededError):
            await llm.embed(["a"], CALL, 3)
        assert provider.calls == []

    async def test_profile_without_an_embed_route_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="no embed route"):
            await gateway(Scripted()).embed(["a"], CALL, 3)
