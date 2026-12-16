# ADR-021: The gateway as an MCP server

## Status
Accepted

## Context
Doc 10 (2.11) says the gateway serves MCP over Streamable HTTP at `/mcp`. Each tool publishes
`inputSchema` and `outputSchema` and returns `structuredContent`. Its annotations mirror its
role. Until now the gateway was a library that only the tests called.

The doc does not say:
- which MCP implementation to use;
- how callers authenticate over MCP;
- what `structuredContent` holds, and so what `outputSchema` describes;
- how errors reach the client;
- how the running service is put together from a profile.

## Decision
- **SDK.** The official MCP Python SDK (`mcp` 2.x), using the low-level `Server`. It implements
  Streamable HTTP and negotiates both protocol eras (2025-11-25 handshake, 2026-07-28 per
  request), so we do not maintain a protocol layer ourselves. The low-level server leaves
  argument validation to our pipeline, so invalid arguments are refused and recorded there.
- **Stateless, JSON responses.** Each request carries its own token and is answered in one JSON
  response. There are no MCP sessions, so any replica can serve any request, and nothing
  survives between requests. The gateway sends no server-to-client requests, so SSE is not
  needed.
- **Authentication.**

  | Request | Answer |
  |---|---|
  | No `Authorization: Bearer` token | HTTP 401 with `WWW-Authenticate: Bearer`, before MCP handling |
  | A token, then `tools/call` | goes to `handle_tool_call`; a bad token is an `AUTHZ_DENIED` tool error and a ledger row |
  | A token, then `tools/list` | the gateway verifies it; a bad token is JSON-RPC `INVALID_REQUEST` |

  Tokens are the control plane's caller tokens (ADR-011), checked by the one verifier the
  pipeline already uses. The gateway serves no OAuth metadata: its callers are our services,
  not public clients. Bound to a loopback address, it also refuses other `Host` names (DNS
  rebinding protection).
- **Tool list.** Only the tools the caller may call (`can_list`), with `ttlMs: 0` and
  `cacheScope: private`, because the list depends on the caller. All tools fit in one page.
- **Schemas.** `inputSchema` is the input model's JSON Schema. `structuredContent` is the whole
  `ToolResult` envelope, so `outputSchema` is the envelope's schema with `data` typed as the
  tool's output model. Tools with a dry run also allow a `WouldResult` there. The envelope
  carries the ledger id, the artifact handle for large results (ADR-018) and the error, which
  a bare output would lose. The SDK client checks every result against this schema. Tools have
  no description yet; skills describe them to agents.
- **Results.** `isError` is true when the envelope's status is `error`. The text content is the
  same JSON, for clients that ignore `structuredContent`. A bug inside a tool is recorded as
  `error:INTERNAL` and reaches the client only as JSON-RPC `internal error`.
- **Composition root.** `urmp_gateway.app.gateway_from_settings` builds the running gateway:

  | Part | Built from |
  |---|---|
  | caller token verifier | `gateway.caller_token_public_key_ref` (P-256 PEM) |
  | ledger, operation store | Postgres pool from `storage.postgres_dsn_ref`; migrations run at startup under their advisory lock |
  | rate budgets | Redis from `storage.redis_url_ref` |
  | artifact store | S3 (`storage.s3_endpoint_url` for an S3-compatible store); credentials from the standard AWS chain |
  | credentials | `broker_from_settings` (ADR-013) |
  | provider clients | ADO for `source.org`, GitHub for the target |
  | scope policy | tenant, home orgs, `allowed_scopes` and `gateway.deny` |

  Startup stops if the key is not an EC public key, Postgres or Redis cannot be reached, or the
  artifact bucket does not exist. The gateway does not create buckets: in AWS they come with
  their Object Lock settings from infrastructure. Only the secret backends the profile's refs
  name are built, so a local profile needs no AWS secret access.
- **Settings 2.0.0.** New fields `storage.redis_url_ref`, `storage.s3_endpoint_url`,
  `gateway.caller_token_public_key_ref`, `gateway.bind_host` (default `127.0.0.1`) and
  `gateway.deny`. A deny rule must name an allowed org. The gateway listens on the port and path
  of `gateway.url`. New required fields are a breaking change, hence the major version.
- **What the running gateway refuses for now.** These are rules, not placeholders:
  - Agents are offered no tools, because no skill pack declares any yet (`skill_tools` is
    empty). Service callers can call the read tools.
  - Every execute and bulk call is refused: `NoApprovedManifests` approves nothing until
    `approve_plan` stores manifests (Phase 5). There are no write tools yet.
  - No org is a sandbox, so sandbox principals are refused until sandbox tools exist.
- **Entry point.** `urmp-gateway serve --profile <path>` runs the composition root under
  uvicorn. `scripts/caller_token.py` makes a local key pair and issues read tokens with the
  control plane's issuer, for operators and MCP clients such as MCP Inspector.

## Consequences
- The integration tests run `urmp-gateway serve` as a process against the local stack and call
  it over TCP. The live test builds the same gateway and reads the seeded org through MCP.
- Not in this change:
  - scheduling the nightly ledger export (ADR-019);
  - `urmp doctor` (Phase 0);
  - the telemetry step (13);
  - mTLS between services (ADR-011).
- Loading a profile needs every `${VAR}` in it, including the Bedrock ones the gateway does not
  use.
- The SDK is pinned to major 2. Its 2026-07-28 support is new; protocol changes reach us through
  SDK upgrades, and the tests cover both eras.
