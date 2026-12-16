# ADR-001: The MCP gateway is the only door to providers

## Status
Accepted

## Context
Agents, workflows and workers all need to read from the source platform (Azure DevOps first) and
write to the target platform (GitHub first). If each component calls provider APIs directly,
credentials spread across services, writes can bypass approval, rate limits are tracked in several
places and there is no single audit trail.

## Decision
All provider I/O goes through one MCP gateway service (`urmp-gateway`).

- Tools are grouped per skill and filtered by caller role. Agents get read tools only. Workers get
  execute tools, and every execute call must carry the hash of an approved plan manifest.
- Credentials are resolved inside the gateway's credentials broker from `secret://` references.
  Callers never hold provider tokens.
- Each call passes one fixed pipeline: authentication, authorization, argument validation, scope
  allow-list, idempotency, rate limits, credentials, dry-run, call, response shaping, ledger.
- Every call is written to an append-only, hash-chained ledger (`tool_calls`).
- The data-plane worker runs bulk jobs (repo import, git, LFS, packages). It is the only other
  component that talks to providers, only for job types the gateway issues, and only with an
  approved plan hash.

## Consequences
- Security rules live in one place and are tested once.
- A confused agent or a buggy worker cannot reach an org outside the allow-list.
- The gateway is on every path. It must run as more than one replica, and its latency adds to
  every call.
- Supporting a new provider API means adding a toolbox to the gateway before any agent can use it.
- Deployable packages never import each other. Only `urmp-contracts` is shared code; a unit test
  checks this.
