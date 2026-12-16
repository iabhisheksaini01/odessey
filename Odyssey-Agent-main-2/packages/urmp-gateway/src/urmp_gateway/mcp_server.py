import json
import logging
from importlib.metadata import version
from typing import Any

import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_REQUEST
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from urmp_contracts.envelopes import ToolResult, WouldResult

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.handler import Gateway
from urmp_gateway.registry import ToolSpec

logger = logging.getLogger(__name__)

SERVER_NAME = "urmp-gateway"


def bearer_token(headers: Headers) -> str | None:
    scheme, _, value = headers.get("authorization", "").partition(" ")
    value = value.strip()
    return value if scheme.lower() == "bearer" and value else None


# A request with no bearer token is refused before MCP handling, with the 401 generic clients
# expect. A request with a token always reaches the gateway, which authenticates it and records
# refused tool calls in the ledger (ADR-021).
class RequireBearer:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and bearer_token(Headers(scope=scope)) is None:
            refused = PlainTextResponse(
                "bearer token required", status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
            await refused(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _result_model(spec: ToolSpec) -> type[BaseModel]:
    # A dry run of a write tool returns its plan in place of the output (ADR-015).
    data: Any = spec.output_model if spec.dry_run is None else spec.output_model | WouldResult
    model: type[BaseModel] = ToolResult[data]
    return model


# structuredContent is the ToolResult envelope, so outputSchema describes the envelope: ok with
# data or an artifact handle, or error with a ToolError (doc 10, 2.11).
def tool_definition(spec: ToolSpec) -> types.Tool:
    return types.Tool(
        name=spec.name,
        description=spec.description,
        input_schema=spec.input_model.model_json_schema(),
        output_schema=_result_model(spec).model_json_schema(mode="serialization"),
        annotations=types.ToolAnnotations.model_validate(spec.annotations),
    )


def _bearer(ctx: ServerRequestContext[Any, Any]) -> str:
    if not isinstance(ctx.request, Request):
        raise TypeError("the gateway serves MCP over HTTP only")
    return bearer_token(ctx.request.headers) or ""


def mcp_app(gateway: Gateway, *, path: str, host: str = "127.0.0.1") -> Starlette:
    definitions = {spec.name: tool_definition(spec) for spec in gateway.registry.all()}

    # The list depends on who asks, so clients may not share or keep it (SEP-2549).
    async def list_tools(
        ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        try:
            specs = await gateway.list_tools(_bearer(ctx))
        except GatewayError as error:
            raise MCPError(code=INVALID_REQUEST, message=error.message) from None
        tools = [definitions[spec.name] for spec in specs]
        return types.ListToolsResult(tools=tools, ttl_ms=0, cache_scope="private")

    async def call_tool(
        ctx: ServerRequestContext[Any, Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        try:
            result = await gateway.handle_tool_call(
                _bearer(ctx), params.name, params.arguments or {}
            )
        except Exception:
            # The gateway has recorded the call; the client gets no internals.
            logger.exception("tool call failed tool=%s", params.name)
            raise MCPError(code=INTERNAL_ERROR, message="internal error") from None
        body = result.model_dump(mode="json", by_alias=True, serialize_as_any=True)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
            structured_content=body,
            is_error=result.status == "error",
        )

    server: Server[Any] = Server(
        SERVER_NAME,
        version=version(SERVER_NAME),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    # Stateless with JSON responses: every request carries its own token and is answered in
    # one response, so any gateway replica can serve it.
    app = server.streamable_http_app(
        streamable_http_path=path, json_response=True, stateless_http=True, host=host
    )
    app.add_middleware(RequireBearer)
    return app
