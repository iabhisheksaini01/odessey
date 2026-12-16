# ADR-011: Gateway core: caller tokens, authorization and the ledger

## Status
Accepted

## Context
Doc 10 Phase 2 makes the MCP gateway the only door to providers (ADR-001) and lists a 13-step
request pipeline. The first increment builds the steps that decide whether a call may happen
at all, and records every call. Idempotency, rate budgets, credentials, dry-run, response shaping
and telemetry follow in later increments. Several details are not fixed by the doc.

## Decision
- **Caller tokens.** ES256 JWTs. Claims are the `CallerContext` fields plus `iss` (`urmp-control`),
  `aud` (`urmp-gateway`), `iat`, `exp` and `jti`. The algorithm is pinned, all registered claims
  are required, lifetime is at most one hour, and unknown claims are refused because
  `CallerContext` is closed. `urmp_control.tokens.issue_caller_token` mints them with a local key
  for the POC; KMS signing replaces the key later without changing the format.
- **No mTLS yet.** The POC gateway listens on localhost only. mTLS between services comes with
  deployment.
- **Roles.** A caller's role covers the tool's role as follows: read covers read; execute covers
  read and execute; bulk covers read and bulk; admin covers everything. Agents also need the
  tool in their skill, and the gateway recomputes the allow-list hash from the loaded skill pack,
  so a token minted for another skill version is refused. Execute and bulk calls need an
  approved manifest that contains the operation, unless they are dry runs. Admin callers skip
  the manifest check; the second approver from doc 10 is not enforced yet.
- **No probing.** An unknown tool and a tool the caller's role or skill does not cover get the
  same denial. Manifest denials keep their own message, because workers need it to act.
- **Scope.** Every call is checked for tenant, org allow-list (a tool that names no org gets the
  provider's configured org), deny rules on org, project or repository, and sandbox confinement:
  `sandbox:` principals work only in the sandbox org. The rule-validation ticket id for sandbox
  calls is not enforced yet.
- **Tools.** `@tool` returns an immutable spec; the composition root builds the registry from the
  toolbox modules, so there is no global registry. Startup checks refuse bad names, open input
  or output models, admin tools, write tools without a natural key, a read-back read tool and a
  dry-run planner, and read tools that declare any of these.
- **Fail closed on writes.** Until the idempotent write path exists, write tools pass every check
  and are then refused. Nothing writes without idempotency and read-back.
- **Ledger.** Every call is recorded, including denied and unauthenticated ones (principal
  `unauthenticated`). Raw arguments are not stored, only their hash. Each row hash covers the
  row's id, its content and the previous row's hash, so editing, deleting, reordering or
  relinking rows is detected. This increment uses an in-memory store; the Postgres `tool_calls`
  table comes next. The `started` and completed row pair arrives with the write path.
- **Unexpected exceptions.** A tool that raises outside the taxonomy is recorded as
  `error:INTERNAL` and the exception propagates: it is a bug, not a provider outcome.

## Consequences
- Phase 2 exit criteria 1 (agents cannot list or call tools outside their skill) and 2 (no
  execute without an approved manifest) have tests now; criterion 5 is covered for the in-memory
  ledger and moves to Postgres next.
- Sandbox tickets and a second approver for admin calls are open items for the write path.
