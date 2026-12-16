from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from urmp_gateway.mcp_server import mcp_app
from urmp_gateway.pipeline.handler import Gateway

BASE = "http://127.0.0.1:8700"


# The real ASGI app, lifespan included, reached through an in-process transport.
@asynccontextmanager
async def http(gw: Gateway, headers: dict[str, str]) -> AsyncIterator[httpx2.AsyncClient]:
    app = mcp_app(gw, path="/mcp")
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=BASE, headers=headers) as c:
            yield c


# The SDK's own client, so tests see what any MCP client sees (it checks results against
# each tool's outputSchema).
@asynccontextmanager
async def connected(gw: Gateway, bearer: str, mode: str = "legacy") -> AsyncIterator[Client]:
    async with http(gw, {"Authorization": f"Bearer {bearer}"}) as client:
        transport = streamable_http_client(f"{BASE}/mcp", http_client=client)
        async with Client(transport, mode=mode) as session:
            yield session


# The app's transport with its lifespan running, for clients the code under test builds itself.
@asynccontextmanager
async def asgi_transport(gw: Gateway) -> AsyncIterator[httpx2.ASGITransport]:
    app = mcp_app(gw, path="/mcp")
    async with app.router.lifespan_context(app):
        yield httpx2.ASGITransport(app=app)
