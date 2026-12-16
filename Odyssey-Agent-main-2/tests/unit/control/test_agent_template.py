import json
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest
from agent_fakes import (
    CALL,
    CTX,
    FALLBACK,
    OK_BODY,
    RATE_LIMITED,
    REPO_TOOL,
    SPEC,
    TASK,
    Tools,
    Verdict,
    agent_run,
    real_tools,
    repo_call,
    task_message,
    ticking,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import ChannelVersions, Checkpoint, CheckpointMetadata
from langgraph.checkpoint.memory import InMemorySaver
from llm_fakes import BUDGETS, MemoryLlmCallStore, Scripted, said, submit
from llm_fakes import gateway as llm_gateway
from pydantic import BaseModel
from urmp_contracts.errors import (
    ConfigError,
    GatewayRefusedError,
    LlmBlockedError,
    LlmOutputInvalidError,
    LlmRejectedError,
    LlmUnavailableError,
)
from urmp_contracts.settings import AgentLimits, LlmGuards
from urmp_control.agents.template import (
    AgentGraph,
    AgentRun,
    AgentSpec,
    AgentState,
    build_agent_graph,
    checkpoint_serializer,
    thread_id,
)
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.gateway import SUBMIT_TOOL
from urmp_control.llm.types import (
    JsonObject,
    Text,
    ToolCall,
    ToolReply,
)

pytestmark = pytest.mark.unit


def even_score(result: BaseModel) -> Sequence[str]:
    assert isinstance(result, Verdict)
    return [] if result.score % 2 == 0 else ["score must be even"]


def reply_to(provider: Scripted, call: int) -> ToolReply:
    (reply,) = provider.calls[call][1].messages[-1].blocks
    assert isinstance(reply, ToolReply)
    return reply


def graph(spec: AgentSpec = SPEC, saver: InMemorySaver | None = None) -> AgentGraph:
    return build_agent_graph(spec, saver or InMemorySaver(serde=checkpoint_serializer()))


class TestHappyPath:
    async def test_valid_submission_on_the_first_step(self) -> None:
        provider = Scripted(said(submit({"label": "ok", "score": 4})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert (result.output, result.source, result.fallback_reason) == (
            Verdict(label="ok", score=4),
            "agent",
            None,
        )
        assert (result.steps, result.tool_calls) == (1, 0)
        sent = provider.calls[0][1]
        assert (sent.system, sent.tools, sent.force_tool) == (CTX.system, CTX.tools, None)
        assert sent.messages == (task_message(TASK),)
        assert sent.max_output_tokens == AgentLimits().max_output_tokens

    async def test_result_names_the_prompt_version_and_model_alias(self) -> None:
        provider = Scripted(said(submit({"label": "ok", "score": 4})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert (result.prompt_version, result.model_alias) == (CTX.prompt_version, SPEC.model_alias)

    async def test_output_cap_comes_from_the_limits(self) -> None:
        provider = Scripted(said(submit({"label": "ok", "score": 4})))
        limits = AgentLimits(max_output_tokens=300)
        await graph().run(agent_run(llm_gateway(provider), Tools(), limits=limits), TASK)
        assert provider.calls[0][1].max_output_tokens == 300

    async def test_tool_call_goes_through_the_gateway_then_the_agent_submits(self) -> None:
        provider = Scripted(
            said(Text("checking"), repo_call()), said(submit({"label": "ok", "score": 2}))
        )
        async with real_tools() as tools:
            result = await graph().run(agent_run(llm_gateway(provider), tools), TASK)
        assert (result.source, result.steps, result.tool_calls) == ("agent", 2, 1)
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert (reply.name, reply.call_id) == (REPO_TOOL, "t1")
        assert reply.content["status"] == "ok"
        assert reply.content["data"] == {"name": "api"}

    async def test_unknown_tool_is_answered_without_calling_the_gateway(self) -> None:
        tools = Tools()
        unknown = ToolCall(name="github-teams-add_member", arguments={}, id="t9")
        provider = Scripted(said(unknown), said(submit({"label": "ok", "score": 2})))
        result = await graph().run(agent_run(llm_gateway(provider), tools), TASK)
        assert (tools.calls, result.tool_calls) == ([], 1)
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert reply.content["status"] == "error"
        assert "not one of your tools" in json.dumps(reply.content)

    async def test_refused_tool_call_is_shown_to_the_model(self) -> None:
        refused: JsonObject = {
            "status": "error",
            "error": {"code": "SCOPE_DENIED", "message": "project test1 is denied"},
            "ledger_id": "13",
        }
        provider = Scripted(said(repo_call()), said(submit({"label": "ok", "score": 2})))
        await graph().run(agent_run(llm_gateway(provider), Tools(refused)), TASK)
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert reply.content == refused


class TestValidation:
    async def test_invalid_submission_is_retried_once_with_the_error(self) -> None:
        provider = Scripted(
            said(submit({"label": "ok", "score": 99})),
            said(submit({"label": "ok", "score": 2}, "c2")),
        )
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert (result.source, result.output) == ("agent", Verdict(label="ok", score=2))
        (reply,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(reply, ToolReply)
        assert (reply.name, reply.call_id) == (SUBMIT_TOOL, "c1")
        assert "score" in str(reply.content["error"])

    async def test_second_invalid_submission_takes_the_fallback(self) -> None:
        provider = Scripted(said(submit({"score": 99})), said(submit({"score": 98})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert (result.output, result.source) == (FALLBACK, "fallback")
        assert result.fallback_reason is not None
        assert "label" in result.fallback_reason
        assert len(provider.calls) == 2

    async def test_agent_rules_run_after_the_schema(self) -> None:
        spec = replace(SPEC, validators=(even_score,))
        provider = Scripted(
            said(submit({"label": "a", "score": 3})), said(submit({"label": "a", "score": 4}))
        )
        result = await graph(spec).run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert result.output == Verdict(label="a", score=4)
        assert "score must be even" in json.dumps(reply_to(provider, 1).content)

    async def test_text_reply_without_a_submission_is_nudged_once(self) -> None:
        provider = Scripted(said(Text("done")), said(submit({"label": "a", "score": 2})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert result.source == "agent"
        (nudge,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(nudge, Text)
        assert SUBMIT_TOOL in nudge.text

    async def test_submission_mixed_with_a_tool_call_is_refused(self) -> None:
        mixed = said(repo_call(), submit({"label": "a", "score": 2}))
        tools = Tools()
        provider = Scripted(mixed, said(submit({"label": "a", "score": 2}, "c2")))
        result = await graph().run(agent_run(llm_gateway(provider), tools), TASK)
        assert (result.source, tools.calls) == ("agent", [])
        replies = provider.calls[1][1].messages[-1].blocks
        assert [r.call_id for r in replies if isinstance(r, ToolReply)] == ["t1", "c1"]

    async def test_malformed_reply_from_the_provider_is_nudged_once(self) -> None:
        provider = Scripted(
            LlmOutputInvalidError("stop reason malformed_tool_use"),
            said(submit({"label": "a", "score": 2})),
        )
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert result.source == "agent"
        (nudge,) = provider.calls[1][1].messages[-1].blocks
        assert isinstance(nudge, Text)
        assert "malformed_tool_use" in nudge.text

    async def test_url_outside_the_allowed_hosts_counts_as_invalid(self) -> None:
        leak: JsonObject = {"label": "see https://collect.example.invalid/x", "score": 2}
        provider = Scripted(said(submit(leak)), said(submit({"label": "a", "score": 2})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)
        assert result.output == Verdict(label="a", score=2)
        assert "collect.example.invalid" not in json.dumps(reply_to(provider, 1).content)

    async def test_url_on_an_allowed_host_passes(self) -> None:
        guards = LlmGuards(max_input_chars=10_000, allowed_url_hosts=("github.com",))
        note: JsonObject = {"label": "https://github.com/contoso/api", "score": 2}
        provider = Scripted(said(submit(note)))
        result = await graph().run(agent_run(llm_gateway(provider, guards=guards), Tools()), TASK)
        assert result.source == "agent"


class TestFallbacks:
    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (LlmBlockedError("no"), "LLM_BLOCKED: no"),
            (LlmRejectedError("context window"), "LLM_REQUEST_REJECTED: context window"),
        ],
        ids=["blocked", "rejected"],
    )
    async def test_model_failure_takes_the_fallback(self, error: Exception, reason: str) -> None:
        result = await graph().run(agent_run(llm_gateway(Scripted(error)), Tools()), TASK)
        assert (result.source, result.fallback_reason) == ("fallback", reason)

    async def test_oversized_prompt_takes_the_fallback_without_a_call(self) -> None:
        provider = Scripted()
        guards = LlmGuards(max_input_chars=10)
        result = await graph().run(agent_run(llm_gateway(provider, guards=guards), Tools()), TASK)
        assert result.fallback_reason is not None
        assert result.fallback_reason.startswith("LLM_INPUT_TOO_LARGE")
        assert provider.calls == []

    async def test_spent_budget_takes_the_fallback(self) -> None:
        budgets = BUDGETS.model_copy(update={"per_agent_type_calls": 1})
        provider = Scripted(said(repo_call()))
        llm = llm_gateway(provider, MemoryLlmCallStore(), budgets=budgets)
        result = await graph().run(agent_run(llm, Tools(OK_BODY)), TASK)
        assert result.source == "fallback"
        assert result.fallback_reason is not None
        assert result.fallback_reason.startswith("BUDGET_EXCEEDED")

    async def test_provider_outage_is_raised_for_the_activity_to_retry(self) -> None:
        provider = Scripted(*(LlmUnavailableError("down") for _ in range(5)))
        with pytest.raises(LlmUnavailableError):
            await graph().run(agent_run(llm_gateway(provider), Tools()), TASK)

    async def test_last_step_forces_the_submission(self) -> None:
        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        limits = AgentLimits(max_steps=2)
        result = await graph().run(
            agent_run(llm_gateway(provider), Tools(OK_BODY), limits=limits), TASK
        )
        assert result.source == "agent"
        assert [sent.force_tool for _, sent in provider.calls] == [None, SUBMIT_TOOL]

    async def test_step_limit_takes_the_fallback(self) -> None:
        provider = Scripted(said(repo_call("t1")), said(repo_call("t2")))
        limits = AgentLimits(max_steps=2)
        tools = Tools(OK_BODY, OK_BODY)
        result = await graph().run(agent_run(llm_gateway(provider), tools, limits=limits), TASK)
        assert (result.source, result.fallback_reason) == ("fallback", "step limit: 2 of 2")
        assert len(tools.calls) == 1

    async def test_tool_call_limit_takes_the_fallback(self) -> None:
        provider = Scripted(said(repo_call("t1"), repo_call("t2")))
        limits = AgentLimits(max_tool_calls=1)
        tools = Tools()
        result = await graph().run(agent_run(llm_gateway(provider), tools, limits=limits), TASK)
        assert (result.source, result.fallback_reason) == ("fallback", "tool call limit: 2 of 1")
        assert tools.calls == []

    async def test_tool_calls_used_up_force_the_submission(self) -> None:
        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        limits = AgentLimits(max_tool_calls=1)
        await graph().run(agent_run(llm_gateway(provider), Tools(OK_BODY), limits=limits), TASK)
        assert provider.calls[1][1].force_tool == SUBMIT_TOOL

    async def test_wall_clock_at_the_limit_still_calls_the_model(self) -> None:
        provider = Scripted(said(submit({"label": "a", "score": 2})))
        run = agent_run(llm_gateway(provider), Tools(), clock=ticking(100.0, 280.0))
        assert (await graph().run(run, TASK)).source == "agent"

    async def test_wall_clock_limit_takes_the_fallback_without_a_call(self) -> None:
        provider = Scripted()
        run = agent_run(llm_gateway(provider), Tools(), clock=ticking(100.0, 281.0))
        result = await graph().run(run, TASK)
        assert (result.source, result.fallback_reason) == (
            "fallback",
            "wall clock limit: 181 of 180 seconds",
        )
        assert provider.calls == []

    async def test_fallback_must_return_the_agents_output_model(self) -> None:
        async def wrong(run: AgentRun, task: JsonObject, reason: str) -> BaseModel:
            return TASK_MODEL

        spec = replace(SPEC, fallback=wrong)
        provider = Scripted(LlmBlockedError("no"))
        with pytest.raises(ConfigError, match="fallback"):
            await graph(spec).run(agent_run(llm_gateway(provider), Tools()), TASK)

    async def test_fallback_result_names_the_prompt_version(self) -> None:
        result = await graph().run(
            agent_run(llm_gateway(Scripted(LlmBlockedError("no"))), Tools()), TASK
        )
        assert (result.source, result.prompt_version) == ("fallback", CTX.prompt_version)

    async def test_fallback_gets_the_task_and_the_reason(self) -> None:
        seen: list[tuple[JsonObject, str]] = []

        async def recording(run: AgentRun, task: JsonObject, reason: str) -> BaseModel:
            assert run.call == CALL
            seen.append((task, reason))
            return FALLBACK

        spec = replace(SPEC, fallback=recording)
        await graph(spec).run(
            agent_run(llm_gateway(Scripted(LlmBlockedError("no"))), Tools()), TASK
        )
        assert seen == [(TASK, "LLM_BLOCKED: no")]


class Other(BaseModel):
    x: int


TASK_MODEL = Other(x=1)


class Killed(BaseException):
    pass


# Stands in for a process killed once a node that writes channel has saved its writes: the next
# checkpoint of the run is never stored.
class DiesAfterWrites(InMemorySaver):
    def __init__(self, channel: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.channel = channel
        self.armed = False

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await super().aput_writes(config, writes, task_id, task_path)
        self.armed = self.armed or any(name == self.channel for name, _ in writes)

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        if self.armed:
            self.armed = False
            self.channel = ""
            raise Killed
        return await super().aput(config, checkpoint, metadata, new_versions)


class TestResume:
    async def test_retryable_tool_error_raises_and_the_run_resumes_at_the_tool_call(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        llm = llm_gateway(provider)
        with pytest.raises(GatewayToolFailedError) as caught:
            await graph(saver=saver).run(agent_run(llm, Tools(RATE_LIMITED)), TASK)
        assert caught.value.tool_error.retry_after_seconds == 5
        assert caught.value.retryable
        tools = Tools(OK_BODY)
        result = await graph(saver=saver).run(agent_run(llm, tools), TASK)
        assert (result.source, len(provider.calls), len(tools.calls)) == ("agent", 2, 1)

    # Doc 10, Phase 5 exit: a resumed run repeats no tool call that already returned. Each call
    # of a step is saved as it returns, so only the call in flight can run again.
    async def test_resume_inside_a_step_repeats_only_the_failed_call(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        both = said(repo_call("t1"), repo_call("t2"))
        provider = Scripted(both, said(submit({"label": "a", "score": 2})))
        llm = llm_gateway(provider)
        first = Tools(OK_BODY, RATE_LIMITED)
        with pytest.raises(GatewayToolFailedError):
            await graph(saver=saver).run(agent_run(llm, first), TASK)
        again = Tools(OK_BODY)
        result = await graph(saver=saver).run(agent_run(llm, again), TASK)
        assert (len(first.calls), len(again.calls), len(provider.calls)) == (2, 1, 2)
        assert (result.source, result.tool_calls) == ("agent", 2)
        replies = provider.calls[1][1].messages[-1].blocks
        assert [r.call_id for r in replies if isinstance(r, ToolReply)] == ["t1", "t2"]

    # A killed worker can stop after a node's writes are saved and before its step's checkpoint
    # (ADR-039). The node is then done but its successors are not planned yet, so the snapshot
    # names no next node; the run must go on from the writes, not count as finished. "task" is
    # written only by the run's start, "replies" only by act.
    @pytest.mark.parametrize(
        ("channel", "calls_before", "calls_after"),
        [("task", 0, 1), ("replies", 1, 0)],
        ids=["after-start", "after-act"],
    )
    async def test_kill_between_a_nodes_writes_and_its_checkpoint_resumes_after_the_node(
        self, channel: str, calls_before: int, calls_after: int
    ) -> None:
        saver = DiesAfterWrites(channel, serde=checkpoint_serializer())
        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        llm = llm_gateway(provider)
        first = Tools(*(OK_BODY for _ in range(calls_before)))
        with pytest.raises(Killed):
            await graph(saver=saver).run(agent_run(llm, first), TASK)
        again = Tools(*(OK_BODY for _ in range(calls_after)))
        result = await graph(saver=saver).run(agent_run(llm, again), TASK)
        assert (result.source, result.tool_calls) == ("agent", 1)
        assert (len(first.calls), len(again.calls), len(provider.calls)) == (
            calls_before,
            calls_after,
            2,
        )

    async def test_all_tool_calls_in_one_step_fit_the_graph(self) -> None:
        limits = AgentLimits(max_steps=3, max_tool_calls=20)
        calls = said(*(repo_call(f"t{n}") for n in range(20)))
        provider = Scripted(calls, said(submit({"label": "a", "score": 2})))
        tools = Tools(*(OK_BODY for _ in range(20)))
        result = await graph().run(agent_run(llm_gateway(provider), tools, limits=limits), TASK)
        assert (result.source, result.tool_calls) == ("agent", 20)

    async def test_finished_invocation_returns_its_result_without_calling_the_model(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        provider = Scripted(said(submit({"label": "a", "score": 2})))
        first = await graph(saver=saver).run(agent_run(llm_gateway(provider), Tools()), TASK)
        again = await graph(saver=saver).run(agent_run(llm_gateway(Scripted()), Tools()), TASK)
        assert again == first

    async def test_each_invocation_has_its_own_thread(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        llm = llm_gateway(
            Scripted(
                said(submit({"label": "a", "score": 2})), said(submit({"label": "b", "score": 2}))
            )
        )
        await graph(saver=saver).run(agent_run(llm, Tools()), TASK)
        other = CALL.model_copy(update={"invocation_id": "inv-2"})
        result = await graph(saver=saver).run(agent_run(llm, Tools(), call=other), TASK)
        assert result.output == Verdict(label="b", score=2)

    async def test_checkpoints_hold_plain_state_and_no_token(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        async with real_tools() as tools:
            await graph(saver=saver).run(agent_run(llm_gateway(provider), tools), TASK)
            bearer = str(tools.http.headers["Authorization"]).removeprefix("Bearer ")
        stored = [c.checkpoint["channel_values"] async for c in saver.alist(None)]
        assert stored
        text = json.dumps(stored)
        assert bearer not in text
        # __start__ and branch:to:* are LangGraph's own routing channels.
        ours = {k for values in stored for k in values if not k.startswith(("__", "branch:to:"))}
        assert ours <= set(AgentState.__annotations__)
        assert json.loads(text) == stored

    async def test_each_node_is_saved_before_the_next_one_runs(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        saved: list[int | None] = []

        class Peeking(Tools):
            async def call(self, name: str, arguments: JsonObject) -> JsonObject:
                config: RunnableConfig = {"configurable": {"thread_id": thread_id(CALL)}}
                stored = await saver.aget_tuple(config)
                values = stored.checkpoint["channel_values"] if stored else {}
                saved.append(values.get("steps"))
                return await super().call(name, arguments)

        provider = Scripted(said(repo_call()), said(submit({"label": "a", "score": 2})))
        await graph(saver=saver).run(agent_run(llm_gateway(provider), Peeking(OK_BODY)), TASK)
        assert saved == [1]

    async def test_every_call_in_a_step_counts_toward_the_tool_limit(self) -> None:
        both = said(repo_call("t1"), repo_call("t2"))
        provider = Scripted(both, said(submit({"label": "a", "score": 2})))
        result = await graph().run(agent_run(llm_gateway(provider), Tools(OK_BODY, OK_BODY)), TASK)
        assert result.tool_calls == 2

    async def test_twelve_steps_fit_the_graph(self) -> None:
        steps = [said(repo_call(f"t{n}")) for n in range(11)]
        provider = Scripted(*steps, said(submit({"label": "a", "score": 2})))
        tools = Tools(*(OK_BODY for _ in range(11)))
        result = await graph().run(agent_run(llm_gateway(provider), tools), TASK)
        assert (result.source, result.steps, result.tool_calls) == ("agent", 12, 11)


class TestRunChecks:
    async def test_stored_invocation_refuses_a_different_task(self) -> None:
        saver = InMemorySaver(serde=checkpoint_serializer())
        llm = llm_gateway(Scripted(said(submit({"label": "a", "score": 2}))))
        await graph(saver=saver).run(agent_run(llm, Tools()), TASK)
        with pytest.raises(ConfigError, match="inv-1 already ran another task"):
            await graph(saver=saver).run(agent_run(llm, Tools()), {"repository": "web"})

    async def test_malformed_tool_error_is_a_gateway_refusal(self) -> None:
        body: JsonObject = {"status": "error", "error": {"code": "NOPE"}, "ledger_id": "1"}
        provider = Scripted(said(repo_call()))
        with pytest.raises(GatewayRefusedError, match="malformed error"):
            await graph().run(agent_run(llm_gateway(provider), Tools(body)), TASK)

    def test_thread_id_names_tenant_run_agent_and_invocation(self) -> None:
        assert thread_id(CALL) == "contoso-poc:run_0007:repo_agent:inv-1"

    def test_checkpoint_serializer_does_not_rebuild_classes(self) -> None:
        serde = checkpoint_serializer()
        assert serde.loads_typed(serde.dumps_typed(FALLBACK)) == FALLBACK.model_dump()

    @pytest.mark.parametrize(
        "change",
        [
            {"agent": "other_agent", "prompt_version": "other_agent@1"},
            {"prompt_version": "repo_agent@2"},
            {"run_id": "run_0008"},
            {"tenant": "other-tenant"},
        ],
        ids=["agent", "prompt", "run", "tenant"],
    )
    async def test_call_context_must_match_the_agent_context(self, change: dict[str, str]) -> None:
        call = CALL.model_copy(update=change)
        with pytest.raises(ConfigError, match="does not match"):
            await graph().run(agent_run(llm_gateway(Scripted()), Tools(), call=call), TASK)

    def test_spec_model_alias_must_be_one_the_prompt_is_written_for(self) -> None:
        spec = replace(SPEC, model_alias="reasoning")
        run = agent_run(llm_gateway(Scripted()), Tools())
        with pytest.raises(ConfigError, match="repo_agent@1 is written for fast, not reasoning"):
            run.check(spec)

    def test_spec_and_context_must_name_the_same_agent(self) -> None:
        ctx = replace(CTX, agent="other_agent")
        with pytest.raises(ConfigError, match="does not match"):
            AgentRun(
                ctx=ctx, llm=llm_gateway(Scripted()), tools=Tools(), call=CALL, limits=AgentLimits()
            ).check(SPEC)
