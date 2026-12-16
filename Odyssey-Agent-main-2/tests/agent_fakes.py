import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from gateway_fakes import SKILL, caller, gateway, get_repo, token
from mcp_helpers import BASE, http
from pydantic import BaseModel, ConfigDict, Field
from urmp_contracts.settings import AgentLimits
from urmp_control.agents.context import AgentContext
from urmp_control.agents.template import AgentRun, AgentSpec
from urmp_control.gateway_client import GatewayTools
from urmp_control.llm.gateway import LlmGateway, submit_tool
from urmp_control.llm.types import CallContext, JsonObject, Message, ToolCall, ToolDef

# One agent wired to the in-process gateway's fake repo tool, shared by the unit and
# integration tests of the agent template.

URL = f"{BASE}/mcp"
TASK: JsonObject = {"repository": "api"}
REPO_TOOL = "ado-git-get_repository"
REPO_ARGS: JsonObject = {"project": "web", "repository": "api"}


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    score: Annotated[int, Field(ge=0, le=10)]


CTX = AgentContext(
    agent="repo_agent",
    prompt_version="repo_agent@1",
    model_aliases=("fast",),
    skill=SKILL,
    system="You check repositories.",
    tools=(
        ToolDef(REPO_TOOL, "Get a repository.", get_repo.input_model.model_json_schema()),
        submit_tool(Verdict),
    ),
    output=Verdict,
    tenant="contoso-poc",
    run_id="run_0007",
    caller=caller(),
    gateway_tools={REPO_TOOL: get_repo.name},
)
CALL = CallContext(
    tenant="contoso-poc",
    run_id="run_0007",
    agent="repo_agent",
    invocation_id="inv-1",
    prompt_version="repo_agent@1",
)
FALLBACK = Verdict(label="fallback", score=0)


def task_message(task: JsonObject) -> Message:
    return Message.user(json.dumps(task))


async def fallback(run: AgentRun, task: JsonObject, reason: str) -> BaseModel:
    return FALLBACK


SPEC = AgentSpec(
    agent="repo_agent",
    model_alias="fast",
    task_message=task_message,
    fallback=fallback,
)


def repo_call(call_id: str = "t1") -> ToolCall:
    return ToolCall(name=REPO_TOOL, arguments=REPO_ARGS, id=call_id)


@asynccontextmanager
async def real_tools() -> AsyncIterator[GatewayTools]:
    async with http(gateway(), {"Authorization": f"Bearer {token(caller())}"}) as client:
        yield GatewayTools(client, URL)


class Tools:
    def __init__(self, *bodies: JsonObject) -> None:
        self.bodies = list(bodies)
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        return self.bodies.pop(0)


OK_BODY: JsonObject = {"status": "ok", "data": {"name": "api"}, "ledger_id": "11"}
RATE_LIMITED: JsonObject = {
    "status": "error",
    "error": {
        "code": "RATE_LIMITED",
        "message": "slow down",
        "retryable": True,
        "retry_after_seconds": 5,
    },
    "ledger_id": "12",
}


def ticking(*values: float) -> Callable[[], float]:
    ticks: Iterator[float] = iter(values)
    last = [0.0]

    def clock() -> float:
        last[0] = next(ticks, last[0])
        return last[0]

    return clock


def agent_run(
    llm: LlmGateway,
    tools: Any,
    *,
    limits: AgentLimits | None = None,
    clock: Callable[[], float] | None = None,
    call: CallContext = CALL,
    ctx: AgentContext = CTX,
) -> AgentRun:
    return AgentRun(
        ctx=ctx,
        llm=llm,
        tools=tools,
        call=call,
        limits=limits or AgentLimits(),
        clock=clock or ticking(0.0),
    )
