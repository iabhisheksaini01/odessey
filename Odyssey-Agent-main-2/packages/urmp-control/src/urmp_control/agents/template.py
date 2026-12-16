import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal, TypedDict, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel, JsonValue
from urmp_contracts.errors import (
    BudgetExceededError,
    ConfigError,
    LlmBlockedError,
    LlmOutputInvalidError,
    LlmRejectedError,
)
from urmp_contracts.settings import AgentLimits

from urmp_control.agents.context import AgentContext
from urmp_control.agents.messages import decode_message, encode_message
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.gateway import (
    SUBMIT_TOOL,
    LlmGateway,
    SubmissionRejectedError,
    feedback_reply,
    malformed_reason,
)
from urmp_control.llm.types import (
    CallContext,
    ChatAlias,
    ChatRequest,
    JsonObject,
    Message,
    ToolCall,
    ToolReply,
)

# The agent template (doc 10, 4.2; ADR-030): reason, act and validate in a LangGraph loop, with
# a deterministic fallback when the agent fails or runs out of limits. The run never depends on
# the agent being right: every way out ends in an output of the agent's model.

Source = Literal["agent", "fallback"]


# What one agent type adds to the template. fallback must return an instance of the context's
# output model; it gets the run, so it can read through the agent's gateway tools. validators
# are the agent's own rules, run after the schema.
@dataclass(frozen=True, slots=True)
class AgentSpec:
    agent: str
    model_alias: ChatAlias
    task_message: Callable[[JsonObject], Message]
    fallback: Callable[["AgentRun", JsonObject, str], Awaitable[BaseModel]]
    validators: tuple[Callable[[BaseModel], Sequence[str]], ...] = ()


# One invocation's live objects. They reach the nodes as the graph's runtime context and are
# never checkpointed: a resumed run gets fresh ones (and a fresh token).
@dataclass(frozen=True, slots=True)
class AgentRun:
    ctx: AgentContext
    llm: LlmGateway
    tools: ToolCaller
    call: CallContext
    limits: AgentLimits
    clock: Callable[[], float] = time.time

    def check(self, spec: AgentSpec) -> None:
        pairs = {
            "agent": (spec.agent, self.ctx.agent, self.call.agent),
            "prompt version": (self.ctx.prompt_version, self.call.prompt_version),
            "run": (self.ctx.run_id, self.call.run_id),
            "tenant": (self.ctx.tenant, self.call.tenant),
        }
        for name, values in pairs.items():
            if len(set(values)) != 1:
                raise ConfigError(f"agent run {name} does not match: {', '.join(values)}")
        # A prompt is evaluated for the aliases it names (doc 10, 4.4); another model is untested.
        if spec.model_alias not in self.ctx.model_aliases:
            raise ConfigError(
                f"prompt {self.ctx.prompt_version} is written for "
                f"{', '.join(self.ctx.model_aliases)}, not {spec.model_alias}"
            )


@dataclass(frozen=True, slots=True)
class AgentResult:
    output: BaseModel
    source: Source
    fallback_reason: str | None
    steps: int
    tool_calls: int
    # Stored with the records and on receipts (doc 10, 4.4).
    prompt_version: str
    model_alias: ChatAlias


# Checkpointed state is plain JSON: messages are encoded, results are model dumps.
class AgentState(TypedDict, total=False):
    task: JsonObject
    messages: list[JsonObject]
    # Replies to the tool calls of the current step, saved one by one (ADR-035).
    replies: list[JsonObject]
    started_at: float
    steps: int
    tool_calls: int
    retries: int
    nudge: str | None
    failure: str | None
    result: JsonObject | None
    source: Source | None


# Only JSON-safe types are rebuilt from a checkpoint. The default serializer rebuilds any
# importable class it finds named in the stored bytes.
def checkpoint_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=None)


def thread_id(call: CallContext) -> str:
    return f"{call.tenant}:{call.run_id}:{call.agent}:{call.invocation_id}"


def _messages(state: AgentState) -> list[Message]:
    return [decode_message(m) for m in state["messages"]]


def _appended(state: AgentState, message: Message) -> list[JsonObject]:
    return [*state["messages"], encode_message(message)]


def _calls(message: Message) -> list[ToolCall]:
    return [b for b in message.blocks if isinstance(b, ToolCall)]


def _limit(state: AgentState, limits: AgentLimits, calls: int) -> str | None:
    if state["steps"] >= limits.max_steps:
        return f"step limit: {state['steps']} of {limits.max_steps}"
    wanted = state["tool_calls"] + calls
    if wanted > limits.max_tool_calls:
        return f"tool call limit: {wanted} of {limits.max_tool_calls}"
    return None


def _unknown_tool(name: str) -> JsonObject:
    return {"status": "error", "error": {"message": f"{name} is not one of your tools"}}


def route_after_reason(state: AgentState) -> Literal["tool", "submit", "limit"]:
    if state.get("failure"):
        return "limit"
    if state.get("nudge"):
        return "submit"
    calls = _calls(decode_message(state["messages"][-1]))
    if not calls or any(c.name == SUBMIT_TOOL for c in calls):
        return "submit"
    return "tool"


def route_after_act(state: AgentState) -> Literal["act", "reason"]:
    return "act" if state.get("replies") else "reason"


def route_after_validate(state: AgentState) -> Literal["ok", "retry", "fail"]:
    if state.get("result") is not None:
        return "ok"
    if state.get("failure"):
        return "fail"
    return "retry"


class _Nodes:
    def __init__(self, spec: AgentSpec) -> None:
        self.spec = spec

    async def reason(self, state: AgentState, runtime: Runtime[AgentRun]) -> AgentState:
        run = runtime.context
        limits = run.limits
        elapsed = run.clock() - state["started_at"]
        if elapsed > limits.wall_clock_seconds:
            reason = f"wall clock limit: {int(elapsed)} of {limits.wall_clock_seconds} seconds"
            return {"failure": reason}
        steps = state["steps"] + 1
        # The last step a model gets, by steps or by tool calls, must be its submission.
        last = steps >= limits.max_steps or state["tool_calls"] >= limits.max_tool_calls
        request = ChatRequest(
            messages=tuple(_messages(state)),
            max_output_tokens=limits.max_output_tokens,
            system=run.ctx.system,
            tools=run.ctx.tools,
            force_tool=SUBMIT_TOOL if last else None,
        )
        try:
            response = await run.llm.invoke(self.spec.model_alias, request, run.call)
        except LlmOutputInvalidError as error:
            return {"steps": steps, "nudge": malformed_reason(error)}
        except (BudgetExceededError, LlmBlockedError, LlmRejectedError) as error:
            return {"steps": steps, "failure": f"{error.code}: {error}"}
        update: AgentState = {
            "steps": steps,
            "messages": _appended(state, response.message),
        }
        calls = _calls(response.message)
        if calls and all(c.name != SUBMIT_TOOL for c in calls):
            update["failure"] = _limit({**state, "steps": steps}, limits, len(calls))
        return update

    # One tool call per node run, so each reply is checkpointed as it returns and a resumed
    # run repeats only the call that was in flight (doc 10, Phase 5 exit; ADR-035).
    async def act(self, state: AgentState, runtime: Runtime[AgentRun]) -> AgentState:
        run = runtime.context
        calls = _calls(_messages(state)[-1])
        done = state.get("replies") or []
        call = calls[len(done)]
        tool = run.ctx.gateway_tool(call.name)
        if tool is None:
            body = _unknown_tool(call.name)
        else:
            body = await run.tools.call(tool, call.arguments)
            raise_if_retryable(tool, body)
        reply = Message(
            role="user", blocks=(ToolReply(name=call.name, content=body, call_id=call.id),)
        )
        replies = [*done, encode_message(reply)]
        if len(replies) < len(calls):
            return {"replies": replies}
        blocks = tuple(block for raw in replies for block in decode_message(raw).blocks)
        return {
            "messages": _appended(state, Message(role="user", blocks=blocks)),
            "tool_calls": state["tool_calls"] + len(calls),
            "replies": [],
        }

    async def validate(self, state: AgentState, runtime: Runtime[AgentRun]) -> AgentState:
        run = runtime.context
        try:
            result = self._accepted(state, run)
        except SubmissionRejectedError as rejected:
            if state["retries"] >= 1:
                return {"failure": rejected.reason}
            return {
                "messages": _appended(state, rejected.reply),
                "retries": state["retries"] + 1,
                "nudge": None,
            }
        return {"result": result.model_dump(mode="json"), "source": "agent"}

    def _accepted(self, state: AgentState, run: AgentRun) -> BaseModel:
        nudge = state.get("nudge")
        if nudge:
            raise SubmissionRejectedError(nudge, Message.user(nudge))
        message = _messages(state)[-1]
        result = run.llm.accept_submission(message, run.ctx.output)
        problems = [p for check in self.spec.validators for p in check(result)]
        if problems:
            reason = f"{SUBMIT_TOOL} arguments break the agent's rules: {'; '.join(problems)}"
            raise SubmissionRejectedError(reason, feedback_reply(message, reason))
        return result

    async def fallback(self, state: AgentState, runtime: Runtime[AgentRun]) -> AgentState:
        run = runtime.context
        reason = state.get("failure") or "agent ended without a result"
        output = await self.spec.fallback(run, state["task"], reason)
        if not isinstance(output, run.ctx.output):
            raise ConfigError(
                f"{self.spec.agent} fallback returned {type(output).__name__}, "
                f"not {run.ctx.output.__name__}"
            )
        return {"result": output.model_dump(mode="json"), "source": "fallback"}


Graph = CompiledStateGraph[AgentState, AgentRun, AgentState, AgentState]


class AgentGraph:
    def __init__(self, spec: AgentSpec, graph: Graph) -> None:
        self.spec = spec
        self.graph = graph

    async def run(self, run: AgentRun, task: JsonObject) -> AgentResult:
        run.check(self.spec)
        # A reason per step, an act per tool call, at most two validates and a fallback.
        limits = run.limits
        config: RunnableConfig = {
            "configurable": {"thread_id": thread_id(run.call)},
            "recursion_limit": limits.max_steps + limits.max_tool_calls + 5,
        }
        snapshot = await self.graph.aget_state(config)
        stored = cast(AgentState, snapshot.values) or None
        if stored is not None and stored.get("task") != task:
            raise ConfigError(f"invocation {run.call.invocation_id} already ran another task")
        if stored is None:
            start: AgentState = {
                "task": task,
                "messages": [encode_message(self.spec.task_message(task))],
                "started_at": run.clock(),
                "steps": 0,
                "tool_calls": 0,
                "retries": 0,
            }
            values = await self.graph.ainvoke(start, config, context=run, durability="sync")
        # A run is finished when it holds a result. A worker killed after a node's writes were
        # saved, but before its step's checkpoint, leaves a snapshot that names no next node,
        # because the successors are planned with that checkpoint; resuming plans them (ADR-039).
        elif stored.get("result") is None:
            values = await self.graph.ainvoke(None, config, context=run, durability="sync")
        else:
            values = stored
        return _result(self.spec, run, cast(AgentState, values))


def _result(spec: AgentSpec, run: AgentRun, values: AgentState) -> AgentResult:
    result: JsonValue = values.get("result")
    source = values.get("source")
    if result is None or source is None:
        raise ConfigError(f"agent {run.call.agent} finished without a result")
    return AgentResult(
        output=run.ctx.output.model_validate(result),
        source=source,
        fallback_reason=values.get("failure") if source == "fallback" else None,
        steps=values["steps"],
        tool_calls=values["tool_calls"],
        prompt_version=run.ctx.prompt_version,
        model_alias=spec.model_alias,
    )


def build_agent_graph(spec: AgentSpec, checkpointer: BaseCheckpointSaver[str]) -> AgentGraph:
    nodes = _Nodes(spec)
    graph = StateGraph(AgentState, context_schema=AgentRun)
    graph.add_node("reason", nodes.reason)
    graph.add_node("act", nodes.act)
    graph.add_node("validate", nodes.validate)
    graph.add_node("fallback", nodes.fallback)
    graph.add_edge(START, "reason")
    graph.add_conditional_edges(
        "reason", route_after_reason, {"tool": "act", "submit": "validate", "limit": "fallback"}
    )
    graph.add_conditional_edges("act", route_after_act, {"act": "act", "reason": "reason"})
    graph.add_conditional_edges(
        "validate", route_after_validate, {"ok": END, "retry": "reason", "fail": "fallback"}
    )
    graph.add_edge("fallback", END)
    return AgentGraph(spec, graph.compile(checkpointer=checkpointer))
