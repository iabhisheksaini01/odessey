# Connect to the gateway over MCP

The gateway serves MCP (Streamable HTTP) at `gateway.url` in the profile. Locally that is
`http://127.0.0.1:8700/mcp`. It is stateless and answers in JSON (ADR-021).

Every request needs a caller token in the `Authorization: Bearer <token>` header. A request
without one gets `401 bearer token required`. That includes opening the URL in a browser tab,
which cannot send the header.

## Before you start
- The local stack and the gateway are running (`deploy/local/README.md`, "Run the gateway").
  Keep the gateway in its own terminal.
- A caller-token key pair exists in `~/.config/urmp/` (step 1 of "Run the gateway").

## 1. Get a token

From the repo root:

```sh
uv run python scripts/caller_token.py issue --key ~/.config/urmp/caller-token.key --tenant <tenant>
```

- `<tenant>` is `tenant` in your profile.
- The default principal is `service:operator`, which sees every read tool.
- A token lasts 15 minutes by default. `--ttl <seconds>` sets another lifetime, up to 3600.

## 2. Connect a client

### MCP Inspector

1. Run `npx @modelcontextprotocol/inspector` and open the link it prints.
2. Add a server with **Add Servers**, or **Clone** an HTTP one and edit it:
   - **Server ID:** `urmp-gateway`
   - **Transport:** Streamable HTTP
   - **URL:** `http://127.0.0.1:8700/mcp`
3. In the server's **Settings**, add a header: `Authorization` = `Bearer <token>`.
4. Turn the server on. It shows **Connected**.
5. Open **Tools** and run one. Example: `ado.core.list_projects` with no arguments.

### curl

```sh
TOKEN=$(uv run python scripts/caller_token.py issue --key ~/.config/urmp/caller-token.key --tenant <tenant>)
curl -s -X POST http://127.0.0.1:8700/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -H "MCP-Protocol-Version: 2025-11-25" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"ado.core.list_projects","arguments":{}}}'
```

Use `"method":"tools/list"` with no `params` to list the tools. The server keeps no session, so
no `initialize` call is needed first.

### Python (MCP SDK)

```python
import asyncio
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main(token: str) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        transport = streamable_http_client("http://127.0.0.1:8700/mcp", http_client=http)
        async with Client(transport) as session:
            print([tool.name for tool in (await session.list_tools()).tools])
            result = await session.call_tool("ado.core.list_projects", {})
            print(result.structured_content)


asyncio.run(main(sys.argv[1]))
```

Run it with `uv run python <file> "$TOKEN"`.

## What you get back

Each call returns the gateway's result envelope as `structuredContent`, and the same JSON as
text: `status` (`ok` or `error`), then `data` or `error`, then `ledger_id`. Every call, refused
ones included, is a row in `gateway.tool_calls` in Postgres.

## When it does not work

| What you see | Cause | Fix |
|---|---|---|
| Connection refused | The gateway is not running | Start it again and keep its terminal open |
| `401 bearer token required` | No `Authorization` header | Add the header |
| The client calls `/.well-known/...` or `/register` and gets 401 | It got a 401 and tried OAuth, because the header is missing | Add the header; the gateway does not use OAuth |
| `AUTHZ_DENIED`, caller token is invalid | The token expired or was signed by another key | Issue a new token |
| `SCOPE_DENIED` | The org or project is outside `allowed_scopes`, or on the `deny` list | Expected; change the profile if the scope is wrong |
| `421` | The `Host` header is not a loopback name | Use `127.0.0.1` or `localhost`; a loopback gateway refuses other host names |
