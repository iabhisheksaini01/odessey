# ADR-023: Error taxonomy, Temporal retries and escalation

## Status
Accepted

Amended by [ADR-036](adr-036-retries-by-error-class.md).

## Context
Doc 10 (2.12) gives each gateway error code a Temporal behaviour and a finding class for when
the error persists. The codes and their retryable flags already exist (`ToolErrorCode`,
`RETRYABLE_TOOL_ERRORS`, ADR-016). Nothing says how many times, or how far apart, a code is
retried, or what a run does with it once retries end.

Doc 10 gives the retry numbers twice. 2.12 says `PROVIDER_5XX` retries "with backoff (max 5)";
5.2 says "exponential 2s to 5min, max 6", and adds limits 2.12 leaves out: `AMBIGUOUS_WRITE`
max 3 then critical, `PRECONDITION_FAILED` 30s to 10min, max 10, and `RATE_LIMITED` unlimited
within `schedule_to_close`.

Temporal's `RetryPolicy.maximum_attempts` applies to every failure of an activity, so one policy
cannot hold a different limit per error code.

Temporal itself belongs to Phase 5; this is its first use.

## Decision
- **One table.** `urmp_contracts.tool_errors.TOOL_ERROR_POLICIES` gives every code a retry rule
  (first delay, cap, max attempts, doubling between attempts) or none, and an escalation:
  `critical`, `recoverable`, `reconcile`, `checklist`, `caller` or `none`. `AUTHZ_DENIED` is also
  marked as a security finding. `RETRYABLE_TOOL_ERRORS` is derived from the table, so a code's
  retryable flag and its retry rule cannot disagree. `ToolErrorCode` moves into the same module;
  `urmp_contracts.envelopes` re-exports both names, so existing imports are unchanged.
- **Numbers.** 5.2's limits, read as Temporal attempts (the first call counts). 2.12's "max 5"
  retries is 5.2's 6 attempts.

  | Code | Retry | If it persists |
  |---|---|---|
  | `RATE_LIMITED` | wait `retry_after`, no attempt limit | none (bounded by `schedule_to_close`) |
  | `PROVIDER_5XX` | 2s doubling to 5min, 6 attempts | recoverable |
  | `AMBIGUOUS_WRITE` | 2s doubling to 5min, 3 attempts | critical |
  | `PRECONDITION_FAILED` | 30s doubling to 10min, 10 attempts | recoverable |
  | `AUTHZ_DENIED`, `SCOPE_DENIED` | none | critical (`AUTHZ_DENIED` is also security) |
  | `SCHEMA_INVALID` | none | recoverable |
  | `NOT_FOUND` | none | caller decides |
  | `CONFLICT` | none | reconcile, then a human |
  | `UNREADABLE` | none | manual checklist item |
  | `CRITICAL_PARTIAL_WRITE` | none | critical |
  | `PROVIDER_REJECTED` | none | recoverable |

  `CRITICAL_PARTIAL_WRITE` and `PROVIDER_REJECTED` came after the 2.12 table (ADR-016). A refused
  request is a mapping or input error, so `PROVIDER_REJECTED` goes to the remediation loop.
- **Retry-After wins.** When the gateway passes on a delay (`retry_after_seconds`: a provider's
  `Retry-After`, a parked budget, or ADR-016's 5 seconds for a write still in flight), the next
  attempt waits exactly that long, not capped. Otherwise the rule's backoff applies.
- **Bridge.** `urmp_control.temporal.errors.activity_error(error, attempt)` turns a `ToolError`
  into a Temporal `ApplicationError`. Its `type` is the code and its details are the
  `ToolError`. It is non-retryable when the code has no retry rule or this was the last
  attempt; otherwise it carries `next_retry_delay`. Activities use `ACTIVITY_RETRY_POLICY`, which
  sets no attempt limit (the codes do), and the workflow's `schedule_to_close` bounds the
  activity. `tool_error_of(failure)` gives a workflow the `ToolError` behind a failed activity.
  Its escalation is a lookup in the table.
- **Dependency.** `urmp-control` depends on `temporalio` (1.x).

## Consequences
- An integration test runs a real gateway call inside an activity on the local Temporal. A
  scripted ADO 429 with `Retry-After` parks the activity for that delay through the real Redis
  rate budget, then it resumes and succeeds. A 503 retries at 2s and 4s. `SCOPE_DENIED` ends
  after one attempt as `critical`.
- Failures that are not a `ToolError` (a bug, the gateway unreachable) retry under
  `ACTIVITY_RETRY_POLICY` until `schedule_to_close`. When Phase 5 defines how activities reach
  the gateway, that path needs its own limit.
- Raising findings, the decision queue and checklist items are Phase 5 and 13 work; this ADR
  only decides which one an error leads to.
- Phase 2 exit criteria:
  1. An agent token cannot list or call a tool outside its skill: met (authz and MCP tests).
  2. An execute call without an approved manifest hash is rejected: met (authz tests).
  3. A worker killed after send, retried to `succeeded` via read-back with no duplicate, against
     the sandbox org: **open**. It needs the GitHub write toolbox and GitHub App credentials for
     the sandbox org. The read-back path exists (ADR-016) and has unit tests.
  4. A forced GitHub 403 secondary rate limit parks and resumes the operation: **open** for
     GitHub. The gateway parks on a 403 secondary limit (ADR-017), and the park-and-resume path
     through Temporal is tested with an ADO 429. The GitHub run waits for the same toolbox.
  5. Every call appears in `tool_calls` on a valid hash chain: met (Postgres integration test).
