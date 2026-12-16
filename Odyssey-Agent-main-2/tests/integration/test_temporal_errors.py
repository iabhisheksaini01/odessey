import secrets
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from ado_replay import ORG, AdoReplay, Route, fixture
from gateway_fakes import StaticSource, caller, gateway, token
from local_stack import ENV_FILE, read_env_file
from redis.asyncio import Redis
from temporal_flows import CallToolFlow
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import Worker
from urmp_control.temporal.errors import activity_error
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.pipeline.rates import RATE_LIMITS, RateLimiter
from urmp_gateway.storage.budgets import RedisBudgetStore
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.http import AdoDialect, ProviderHttp

# A gateway error driving a real Temporal retry: the activity calls the gateway, the gateway
# calls a fault-injected ADO and uses the real Redis rate budget, and the workflow runs on the
# local Temporal (deploy/local). Only ADO's responses are scripted.
pytestmark = pytest.mark.integration

SERVICE = caller(principal="service:discovery", skill=None, tool_allowlist_hash=None)
PROJECTS = fixture("list_projects")["request"]["path"]


def now() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
async def budgets() -> AsyncIterator[RedisBudgetStore]:
    client = Redis(host="127.0.0.1", port=6379, password=read_env_file(ENV_FILE)["REDIS_PASSWORD"])
    namespace = f"urmp-test:{secrets.token_hex(6)}"
    try:
        yield RedisBudgetStore(client, namespace)
    finally:
        keys = [key async for key in client.scan_iter(f"{namespace}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.fixture
async def temporal() -> Client:
    return await Client.connect("127.0.0.1:7233", namespace="urmp")


def ado_gateway(budgets: RedisBudgetStore, replay: AdoReplay) -> Gateway:
    limiter = RateLimiter(RATE_LIMITS, budgets, now)
    source = StaticSource(CredentialPurpose.ADO_API, "fixture-pat")
    broker = CredentialBroker({CredentialPurpose.ADO_API: source}, now)
    http = httpx.AsyncClient(transport=httpx.MockTransport(replay))
    client = ProviderHttp(AdoDialect(ORG), http, broker, limiter, now)
    return gateway(specs=ADO_TOOLS, clients={"ado": client}, skill_tools={})


class GatewayActivity:
    def __init__(self, gw: Gateway) -> None:
        self.gw = gw
        self.attempts: list[tuple[int, float]] = []

    @activity.defn(name="call_tool")
    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        attempt = activity.info().attempt
        self.attempts.append((attempt, time.monotonic()))
        result = await self.gw.handle_tool_call(token(SERVICE), tool, arguments)
        if result.error is not None:
            raise activity_error(result.error, attempt)
        body: dict[str, Any] = result.model_dump(mode="json", serialize_as_any=True)["data"]
        return body


async def run(
    temporal: Client, calls: GatewayActivity, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    queue = f"urmp-test-{secrets.token_hex(6)}"
    async with Worker(
        temporal, task_queue=queue, workflows=[CallToolFlow], activities=[calls.call_tool]
    ):
        result: dict[str, Any] = await temporal.execute_workflow(
            CallToolFlow.run, args=[tool, arguments], id=f"wf-{queue}", task_queue=queue
        )
    return result


def throttled(seconds: int) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": str(seconds)}, json={"message": "slow"})


async def test_rate_limited_call_parks_then_resumes(
    temporal: Client, budgets: RedisBudgetStore
) -> None:
    routes: dict[str, Route] = {PROJECTS: [throttled(2), "list_projects"]}
    replay = AdoReplay(routes)
    calls = GatewayActivity(ado_gateway(budgets, replay))
    result = await run(temporal, calls, "ado.core.list_projects", {})
    assert [p["name"] for p in result["data"]["items"]][:2] == ["Payments", "test1"]
    assert [attempt for attempt, _ in calls.attempts] == [1, 2]
    parked = calls.attempts[1][1] - calls.attempts[0][1]
    assert parked >= 2
    assert len(replay.requests) == 2


async def test_final_error_ends_the_activity_with_its_escalation(
    temporal: Client, budgets: RedisBudgetStore
) -> None:
    calls = GatewayActivity(ado_gateway(budgets, AdoReplay({})))
    result = await run(temporal, calls, "ado.git.list_repos", {"project": "test1"})
    assert result == {"code": "SCOPE_DENIED", "escalation": "critical"}
    assert [attempt for attempt, _ in calls.attempts] == [1]


async def test_provider_outage_is_retried_with_backoff(
    temporal: Client, budgets: RedisBudgetStore
) -> None:
    outage = httpx.Response(503, json={"message": "down"})
    replay = AdoReplay({PROJECTS: [outage, outage, "list_projects"]})
    calls = GatewayActivity(ado_gateway(budgets, replay))
    result = await run(temporal, calls, "ado.core.list_projects", {})
    assert "items" in result["data"]
    gaps = [b[1] - a[1] for a, b in zip(calls.attempts, calls.attempts[1:], strict=False)]
    assert [round(gap) for gap in gaps] == [2, 4]
