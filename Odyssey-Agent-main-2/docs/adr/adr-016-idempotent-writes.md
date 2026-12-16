# ADR-016: Idempotent writes and read-back

## Status
Accepted

## Context
Doc 10 (2.6) gives the outcome of a first write attempt and what a retry does: return a stored
success or rejection, read back after a 409 or an uncertain outcome, and retry after a rate
limit. Pipeline step 6 keys operations by `(operation_id, manifest_hash)`, and 2.9 records a
`started` ledger row before the provider call so a crash leaves evidence. The doc does not say
where outcomes are stored, how "matches desired" is decided, how the natural key reaches the
read-back tool, or what stops two workers from sending the same write.

## Decision
- **Operations table.** Outcomes live in `gateway.operations` (migration 0002), not in the
  ledger: the ledger is append-only, and an operation moves through states. Every change is a
  compare-and-set on a version number, so only one attempt can start or finish an operation.
- **Key.** The key is the hash of `(operation_id, manifest_hash)`. The operation id already
  carries the run and the target. The tool and the arguments hash are stored, not keyed: a retry
  with other arguments is refused with `CONFLICT` instead of being sent as a new write.
- **Outcomes.** Tools report provider failures as `ProviderCallError` with a kind; 2c's HTTP
  client picks the kind from the status and body.

  | First attempt | Stored | Retry |
  |---|---|---|
  | success | `succeeded` + output | stored output, no provider call |
  | rejected (4xx validation or permission) | `failed` + `PROVIDER_REJECTED` | stored error |
  | already exists (409, or a 422 saying so) | read back at once | `succeeded`, or stored `CONFLICT` |
  | uncertain (timeout, 5xx, reset) | `ambiguous`, `AMBIGUOUS_WRITE` | read back first |
  | rate limited (provider, or the gateway's own budget) | `deferred` | sent again |
  | any other exception | `ambiguous` | read back first |

- **Read-back.** The natural key's values fill the read-back tool's input fields in order; a key
  that does not fit is a bug. Not found means absent, and the write is sent. When the target
  exists, the dry-run planner decides whether it matches: `noop` means the write landed as
  asked, and what was read becomes the stored output, so the registry requires the read-back
  tool to return the write tool's output model. `update` or `conflict` means it differs:
  `CONFLICT` after a 409, `CRITICAL_PARTIAL_WRITE` after an uncertain outcome, stored so it is
  not retried. A plan that says `create` while read-back found the target stays ambiguous.
  Read-back calls run inside the write call and are not authorized or ledgered separately.
- **Crashes and concurrency.** A `started` record younger than 120 seconds belongs to a live
  call, and a retry gets `AMBIGUOUS_WRITE` with a 5-second delay. An older one was left by a
  crash and is read back like an ambiguous record.
- **Ledger.** The handler appends a `started` row just before the write is sent, and the outcome
  row after. A replayed outcome sends nothing and gets no `started` row.
- **Error code.** `PROVIDER_REJECTED` (not retryable) is added for a provider's own refusal,
  because `AUTHZ_DENIED` means the gateway refused. `ToolError` goes to schema version 1.1.0.
- **No operation, no write.** A write without `operation_id` and `manifest_hash` is refused.
  Break-glass admin writes therefore need an operation id too.

## Consequences
- Writes that are not dry runs now run. No real write tools exist yet; they come with the
  GitHub toolbox.
- 2c's HTTP client must classify responses into the four failure kinds, including GitHub 422
  bodies that mean "already exists".
- The planner is now part of correctness, not only of the Plan screen: a planner that wrongly
  says `noop` turns a missing object into a stored success. Planner tests carry that weight.
