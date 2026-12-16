from collections.abc import AsyncIterator, Callable, Generator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Protocol, cast

import httpx2
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from urmp_contracts.envelopes import CallerContext, ToolError
from urmp_contracts.errors import GatewayRefusedError, GatewayUnavailableError, UrmpError

from urmp_control.agents.context import ListedTool
from urmp_control.llm.types import JsonObject
from urmp_control.tokens import issue_caller_token

# The control plane's only way to providers is the MCP gateway (ADR-001). The http client carries
# the caller token; the gateway lists only what that caller may use.


def _leaves(error: BaseException) -> Iterator[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        for inner in error.exceptions:
            yield from _leaves(inner)
    else:
        yield error


# The MCP client runs its transport in a task group, so failures may arrive grouped.
def _gateway_error(error: BaseException) -> UrmpError | None:
    for leaf in _leaves(error):
        if isinstance(leaf, MCPError):
            return GatewayRefusedError(f"gateway refused the request: {leaf.error.message}")
        if isinstance(leaf, httpx2.TransportError):
            return GatewayUnavailableError(f"gateway unreachable ({type(leaf).__name__})")
    return None


# A retryable tool error the agent raises instead of showing to the model, so the activity
# retry (doc 10, 2.12) waits and the checkpoint resumes at the tool call (ADR-030).
class GatewayToolFailedError(UrmpError):
    code = "GATEWAY_TOOL_FAILED"
    retryable = True

    def __init__(self, tool: str, error: ToolError) -> None:
        super().__init__(f"{tool}: {error.code}: {error.message}")
        self.tool_error = error


class ToolCaller(Protocol):
    async def call(self, name: str, arguments: JsonObject) -> JsonObject: ...


# Retryable tool errors are raised for the activity retry; other error envelopes are answers.
def raise_if_retryable(tool: str, body: JsonObject) -> None:
    if body.get("status") != "error":
        return
    try:
        error = ToolError.model_validate(body.get("error"))
    except ValidationError:
        raise GatewayRefusedError(f"gateway returned a malformed error for {tool}") from None
    if error.retryable:
        raise GatewayToolFailedError(tool, error)


# One caller's tool calls. The body is the gateway's ToolResult envelope, ok or error: a refusal
# is an answer, not an exception. Only transport and protocol failures raise.
class GatewayTools:
    def __init__(self, http: httpx2.AsyncClient, url: str) -> None:
        self.http = http
        self.url = url

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        try:
            async with Client(streamable_http_client(self.url, http_client=self.http)) as session:
                result = await session.call_tool(name, dict(arguments))
        except (MCPError, httpx2.TransportError, BaseExceptionGroup) as error:
            mapped = _gateway_error(error)
            if mapped is None:
                raise
            raise mapped from None
        if result.structured_content is None:
            raise GatewayRefusedError(f"gateway returned no tool result for {name}")
        return cast(JsonObject, dict(result.structured_content))


# Each request to the gateway carries a token minted for it (doc 10, 2.3): a session that makes
# many calls never outlives a short-lived token.
class CallerAuth(httpx2.Auth):
    def __init__(self, mint: Callable[[], str]) -> None:
        self._mint = mint

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = f"Bearer {self._mint()}"
        yield request


# One caller's way to the gateway: tokens minted for that caller, each valid for ttl_seconds, on
# a client of its own (doc 10, 2.3). transport is the network unless a test serves the app in
# process.
class GatewaySessions:
    def __init__(
        self,
        url: str,
        key: EllipticCurvePrivateKey,
        *,
        ttl_seconds: int,
        clock: Callable[[], datetime],
        timeout: httpx2.Timeout,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url
        self._key = key
        self._ttl = ttl_seconds
        self._clock = clock
        self._timeout = timeout
        self._transport = transport

    @asynccontextmanager
    async def session(self, caller: CallerContext) -> AsyncIterator[GatewayTools]:
        def mint() -> str:
            return issue_caller_token(caller, self._key, now=self._clock(), ttl_seconds=self._ttl)

        async with httpx2.AsyncClient(
            transport=self._transport, auth=CallerAuth(mint), timeout=self._timeout
        ) as client:
            yield GatewayTools(client, self.url)


async def list_gateway_tools(http: httpx2.AsyncClient, url: str) -> tuple[ListedTool, ...]:
    tools: list[ListedTool] = []
    try:
        async with Client(streamable_http_client(url, http_client=http)) as session:
            cursor: str | None = None
            while True:
                # The list depends on the caller, so it is never served from a cache.
                page = await session.list_tools(cursor=cursor, cache_mode="bypass")
                tools += [
                    ListedTool(
                        name=tool.name,
                        description=tool.description or "",
                        input_schema=dict(tool.input_schema),
                        read_only=bool(tool.annotations and tool.annotations.read_only_hint),
                    )
                    for tool in page.tools
                ]
                cursor = page.next_cursor
                if cursor is None:
                    return tuple(tools)
    except (MCPError, httpx2.TransportError, BaseExceptionGroup) as error:
        mapped = _gateway_error(error)
        if mapped is None:
            raise
        raise mapped from None
