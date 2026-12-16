import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from gateway_fakes import NOW, StaticSource, caller
from repo_layout import REPO_ROOT
from urmp_contracts.base import ContractModel
from urmp_gateway.pipeline.creds import CredentialBroker, CredentialPurpose
from urmp_gateway.pipeline.rates import RATE_LIMITS, InMemoryBudgetStore, RateLimiter, RateLimits
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.http import AdoDialect, ProviderHttp

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "ado"
ORG = "contoso-source"


# Responses recorded from the seeded org by scripts/record_ado_fixtures.py, scrubbed.
def fixture(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((FIXTURES_DIR / f"{name}.json").read_text("utf-8"))
    return loaded


def replayed(name: str, body: Any = None) -> httpx.Response:
    record = fixture(name)
    return httpx.Response(
        record["status"],
        json=record["body"] if body is None else body,
        headers=record["headers"],
    )


Reply = str | httpx.Response
Route = Reply | list[Reply]


# Serves each request path from a fixture (or a list of them, in order). An unexpected path
# fails the test, so a tool cannot quietly call something nobody recorded.
class AdoReplay:
    def __init__(self, routes: Mapping[str, Route]) -> None:
        self.routes: dict[str, list[Reply]] = {
            path: list(r) if isinstance(r, list) else [r] for path, r in routes.items()
        }
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.raw_path.decode().split("?")[0].removeprefix(f"/{ORG}")
        queue = self.routes.get(path)
        if not queue:
            raise AssertionError(f"unexpected request {request.method} {path}")
        target = queue.pop(0) if len(queue) > 1 else queue[0]
        if not isinstance(target, str):
            return target
        host = fixture(target)["request"].get("host", "dev.azure.com")
        if request.url.host != host:
            raise AssertionError(f"{path} went to {request.url.host}, recorded on {host}")
        return replayed(target)

    def params(self, index: int = 0) -> dict[str, str]:
        return dict(self.requests[index].url.params)


def fixed_now() -> datetime:
    return NOW


def real_now() -> datetime:
    return datetime.now(UTC)


# clock=real_now when a provider's Retry-After must pass as it does in production.
def ado_client(
    handler: Callable[[httpx.Request], httpx.Response],
    clock: Callable[[], datetime] = fixed_now,
    limits: RateLimits = RATE_LIMITS,
) -> ProviderHttp:
    limiter = RateLimiter(limits, InMemoryBudgetStore(), clock)
    source = StaticSource(CredentialPurpose.ADO_API, "fixture-pat")
    broker = CredentialBroker({CredentialPurpose.ADO_API: source}, clock)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return ProviderHttp(AdoDialect(ORG), http, broker, limiter, clock)


SERVICE = caller(principal="service:discovery", skill=None, tool_allowlist_hash=None)


def spec(name: str) -> ToolSpec:
    found = ToolRegistry.from_specs(ADO_TOOLS).get(name)
    if found is None:
        raise AssertionError(f"no tool {name}")
    return found


# Runs a real ado.* tool against recorded responses.
async def call(replay: AdoReplay, tool: str, **args: Any) -> ContractModel:
    target = spec(tool)
    ctx = ToolContext(
        caller=SERVICE,
        tool=target.name,
        endpoint_class=target.endpoint_class,
        clients={"ado": ado_client(replay)},
    )
    return await target.fn(ctx, target.input_model.model_validate(args))
