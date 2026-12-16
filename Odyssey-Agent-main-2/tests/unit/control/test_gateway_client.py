import socket
from datetime import UTC, datetime
from typing import Any

import httpx2
import jwt
import mcp_types as types
import pytest
from gateway_fakes import (
    OTHER_KEY,
    SIGNING_KEY,
    SKILL_TOOLS,
    broken,
    caller,
    gateway,
    get_repo,
    rename_repo,
    token,
    worker,
)
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp_helpers import BASE, asgi_transport, http
from starlette.applications import Starlette
from urmp_contracts.errors import GatewayRefusedError, GatewayUnavailableError
from urmp_control.gateway_client import GatewaySessions, GatewayTools, list_gateway_tools

pytestmark = pytest.mark.unit

URL = f"{BASE}/mcp"


# The real gateway ASGI app in process: what the control plane sees over MCP.
async def test_agent_lists_the_tools_of_its_skill() -> None:
    headers = {"Authorization": f"Bearer {token(caller())}"}
    async with http(gateway(), headers) as client:
        tools = await list_gateway_tools(client, URL)
    assert sorted(t.name for t in tools) == sorted(next(iter(SKILL_TOOLS.values())))


async def test_listing_carries_description_schema_and_read_hint() -> None:
    headers = {"Authorization": f"Bearer {token(caller())}"}
    async with http(gateway(), headers) as client:
        tools = await list_gateway_tools(client, URL)
    [listed] = [t for t in tools if t.name == get_repo.name]
    assert listed.input_schema == get_repo.input_model.model_json_schema()
    assert listed.description
    assert listed.read_only is True


async def test_refused_token_is_an_error_not_an_empty_list() -> None:
    async with http(gateway(), {"Authorization": "Bearer not-a-token"}) as client:
        with pytest.raises(GatewayRefusedError, match="caller token is invalid"):
            await list_gateway_tools(client, URL)


async def test_unreachable_gateway_is_a_retryable_error() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    async with httpx2.AsyncClient() as client:
        with pytest.raises(GatewayUnavailableError) as caught:
            await list_gateway_tools(client, f"http://127.0.0.1:{port}/mcp")
    assert caught.value.retryable is True


async def test_write_tool_is_listed_as_not_read_only() -> None:
    async with http(gateway(), {"Authorization": f"Bearer {token(worker())}"}) as client:
        tools = {t.name: t for t in await list_gateway_tools(client, URL)}
    assert tools[rename_repo.name].read_only is False
    assert tools[get_repo.name].read_only is True


# A server that pages its tool list, two tools per page.
def paging_app() -> Starlette:
    names = [f"src.items.tool_{n}" for n in range(5)]

    async def list_tools(
        ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        start = int(params.cursor) if params is not None and params.cursor else 0
        page = [
            types.Tool(name=n, input_schema={"type": "object"}) for n in names[start : start + 2]
        ]
        following = str(start + 2) if start + 2 < len(names) else None
        return types.ListToolsResult(tools=page, next_cursor=following)

    server: Server[Any] = Server("paging", on_list_tools=list_tools)
    return server.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True
    )


async def test_every_page_of_the_tool_list_is_read() -> None:
    app = paging_app()
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE) as client:
            tools = await list_gateway_tools(client, URL)
    assert [t.name for t in tools] == [f"src.items.tool_{n}" for n in range(5)]


class TestCallGatewayTool:
    async def test_ok_result_is_the_tool_result_envelope(self) -> None:
        headers = {"Authorization": f"Bearer {token(caller())}"}
        async with http(gateway(), headers) as client:
            body = await GatewayTools(client, URL).call(
                get_repo.name, {"project": "web", "repository": "api"}
            )
        assert body["status"] == "ok"
        assert body["data"] == {"name": "api"}
        assert body["ledger_id"]

    async def test_refused_call_comes_back_as_an_error_envelope(self) -> None:
        headers = {"Authorization": f"Bearer {token(caller())}"}
        async with http(gateway(), headers) as client:
            body = await GatewayTools(client, URL).call(rename_repo.name, {"repo": "a"})
        assert body["status"] == "error"
        assert isinstance(body["error"], dict)
        assert body["error"]["retryable"] is False

    async def test_unreachable_gateway_is_a_retryable_error(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        async with httpx2.AsyncClient() as client:
            with pytest.raises(GatewayUnavailableError):
                await GatewayTools(client, f"http://127.0.0.1:{port}/mcp").call("a.b", {})

    async def test_invalid_token_comes_back_as_an_authz_envelope(self) -> None:
        async with http(gateway(), {"Authorization": "Bearer not-a-token"}) as client:
            body = await GatewayTools(client, URL).call(get_repo.name, {})
        assert body["status"] == "error"
        assert isinstance(body["error"], dict)
        assert body["error"]["code"] == "AUTHZ_DENIED"

    async def test_protocol_error_is_a_gateway_refusal(self) -> None:
        headers = {"Authorization": f"Bearer {token(caller())}"}
        async with http(gateway(), headers) as client:
            with pytest.raises(GatewayRefusedError, match="internal error"):
                await GatewayTools(client, URL).call(
                    broken.name, {"project": "web", "repository": "api"}
                )


class TestGatewaySessions:
    def sessions(self, transport: httpx2.AsyncBaseTransport, ttl: int = 600) -> GatewaySessions:
        return GatewaySessions(
            URL,
            SIGNING_KEY,
            ttl_seconds=ttl,
            clock=lambda: datetime.now(UTC),
            timeout=httpx2.Timeout(5.0),
            transport=transport,
        )

    async def test_session_reaches_the_gateway_as_the_caller(self) -> None:
        async with (
            asgi_transport(gateway()) as transport,
            self.sessions(transport).session(caller()) as tools,
        ):
            listed = await list_gateway_tools(tools.http, tools.url)
            body = await tools.call(get_repo.name, {"project": "web", "repository": "api"})
        assert sorted(t.name for t in listed) == sorted(next(iter(SKILL_TOOLS.values())))
        assert body["status"] == "ok"

    # Every request carries a token minted for it, valid for the ttl: a long session, such as a
    # snapshot reading every target skill, never outlives its token.
    async def test_each_request_carries_its_own_token_for_the_ttl(self) -> None:
        seen: list[dict[str, Any]] = []
        async with asgi_transport(gateway()) as inner:

            class Recording(httpx2.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                    bearer = request.headers["Authorization"].removeprefix("Bearer ")
                    seen.append(jwt.decode(bearer, options={"verify_signature": False}))
                    return await inner.handle_async_request(request)

            async with self.sessions(Recording(), ttl=300).session(caller()) as tools:
                for _ in range(2):
                    body = await tools.call(get_repo.name, {"project": "web", "repository": "a"})
                    assert body["status"] == "ok"
        assert len({c["jti"] for c in seen}) == len(seen) > 2
        assert {c["exp"] - c["iat"] for c in seen} == {300}
        assert {c["principal"] for c in seen} == {caller().principal}

    async def test_unknown_signing_key_is_refused_by_the_gateway(self) -> None:
        async with asgi_transport(gateway()) as transport:
            sessions = GatewaySessions(
                URL,
                OTHER_KEY,
                ttl_seconds=60,
                clock=lambda: datetime.now(UTC),
                timeout=httpx2.Timeout(5.0),
                transport=transport,
            )
            async with sessions.session(caller()) as tools:
                with pytest.raises(GatewayRefusedError):
                    await list_gateway_tools(tools.http, tools.url)
