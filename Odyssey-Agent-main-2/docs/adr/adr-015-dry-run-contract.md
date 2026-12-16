# ADR-015: Dry-run results

## Status
Accepted

## Context
Doc 10 (2.7) says every execute tool has a planner that compiles the exact request and reads the
current target state without writing, and shows one example result with `would` set to `create`,
`update`, `noop`, `conflict` or `blocked_precondition`. The Plan screen and the plan dry-run (doc
10, 10.3) aggregate these results, so their shape has to be fixed and checkable. The doc gives no
schema, no diff format, and writes precondition status as free text (`"pending (created in L3)"`).
Until now the `@tool` planner returned the tool's normal output model.

## Decision
- **Contract.** `WouldResult` is a versioned contract (`envelope.would_result`) with the doc's
  fields: `tool`, `dry_run` (always true), `would`, `request_preview`, `current`, `diff` and
  `preconditions`. Planners return it; `@tool` types the planner that way.
- **Rules per action.**
  - `create` and `update` carry the request they would send. `noop` and `conflict` carry none,
    because nothing would be sent.
  - `create` has no current state. `update`, `noop` and `conflict` must carry what they read.
  - `update` needs a non-empty diff, and `noop` has none.
  - Any failed precondition makes the result `blocked_precondition`, and
    `blocked_precondition` needs one. A blocked result may still show the request it would send
    once unblocked.
- **Request preview.** The method is one of `POST`, `PUT`, `PATCH` or `DELETE`. The path is the
  absolute API path, including any query string such as `api-version`. `body_hash` is the
  sha256 of the body's canonical JSON (`request_body_hash`), required for bodies and refused for
  `DELETE`. The body itself is not returned; the write path recomputes the hash from the request
  it builds and compares.
- **Diff.** A list of `{path, current, proposed}` entries, one per changed field.
- **Preconditions.** `status` is `met`, `pending` or `failed`, and free text goes in `detail`
  (`pending`, detail `created in L3`). The Plan screen can count statuses without parsing text.
- **Gateway.** A dry-run call to a write tool goes through authentication, authorization (no
  approved manifest needed, per ADR-011), argument validation and scope, then runs the planner
  in place of the write. A planner that answers for another tool is a bug and is recorded as
  `error:INTERNAL`. A dry-run call to a read tool runs the read. Write tools that are not dry
  runs stay refused until the idempotent write path exists.
- **Tool hints.** The MCP hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`) are
  derived from the tool's role, `destructive` flag and natural key rather than declared per tool,
  as doc 10 (2.2) shows them. A tool cannot then claim to be read-only while holding the execute
  role.

## Consequences
- Planners read current state through the provider clients that 2c adds to `ToolContext`; the
  test fakes return fixed results until then.
- The plan dry-run (doc 10, 10.3) can aggregate `WouldResult`s directly.
