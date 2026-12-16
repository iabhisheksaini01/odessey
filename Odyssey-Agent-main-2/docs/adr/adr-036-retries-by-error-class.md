# ADR-036: Retries by error class: the network rule and escalation of discovery failures

## Status
Accepted

## Context
Doc 10, 5.2 gives each class of error a retry rule:

| Class | Retry |
|---|---|
| `RATE_LIMITED` | wait `retry_after`, no attempt limit inside `schedule_to_close` |
| `PROVIDER_5XX`, network | 2s doubling to 5min, 6 attempts |
| `AMBIGUOUS_WRITE` | gateway reads back first, 3 attempts, then critical |
| `PRECONDITION_FAILED` | 30s doubling to 10min, 10 attempts, then a recoverable finding |
| `AUTHZ_DENIED`, `SCOPE_DENIED`, `SCHEMA_INVALID`, `CONFLICT`, `UNREADABLE`, `BUDGET_EXCEEDED` | none; workflow logic handles them |
| GEI job running | heartbeat every 30s with job status, `heartbeat_timeout` 2min |

ADR-023 built the gateway codes' rows: `TOOL_ERROR_POLICIES` and `activity_error`. With the
discovery activities (ADR-035), two gaps showed:

- **Network errors of the control plane had no limit.** A retryable error from the taxonomy
  (an outage of the gateway, the control database, the model or the secret store) and any
  exception outside it fell to `ACTIVITY_RETRY_POLICY`, which has no attempt limit. They retried
  until `schedule_to_close`, an hour by default.
- **The escalation was lost.** The extractor turned a call the gateway refused into a generic
  `EXTRACTION_FAILED`, so `DiscoverDomain` recorded a `SCOPE_DENIED` as an extraction failure,
  and an `EntityFailure` did not say what the run should do with it.

## Decision
- **Network rule.** `urmp_contracts.tool_errors.NETWORK_RETRY` is 2s doubling to 5min, 6
  attempts. `PROVIDER_5XX` uses the same object, so the two cannot drift apart.
- **`control_error(error, attempt)`** (`urmp_control.temporal.errors`) replaces
  `urmp_application_error`. It handles every activity failure that is not a gateway error:
  - A final error from the taxonomy ends the activity with its code and message.
  - A retryable one is an outage. It follows `NETWORK_RETRY`, and its attempt and delay are
    set on the error, as `activity_error` does for gateway codes.
  - An exception outside the taxonomy is a bug or a library's network error. It retries the
    same way, with code `INTERNAL`. Its message is its type name only, since the original text
    can hold a host, a DSN or provider text.
  - The payload codec calls it too. `PAYLOAD_TOO_LARGE` is final, so the attempt does not
    matter.
- **Every activity maps failures in one place.** The `_reported` context manager in
  `urmp_control.temporal.activities` sends gateway errors to `activity_error` and everything
  else to `control_error`.
- **Refused calls keep their code.** `urmp_control.extraction.ToolRefusedError` is an
  `ExtractionFailedError` that carries the gateway's `ToolError`. The activity sends it through
  `activity_error`, so `SCOPE_DENIED` stays `SCOPE_DENIED` with its own policy.
- **Escalation per code.** `escalation_of(code)` in `urmp_contracts.tool_errors`:
  - gateway codes use `TOOL_ERROR_POLICIES`;
  - retryable taxonomy errors that outlast their attempts are `recoverable`, like a provider
    5xx; the list is derived from `urmp_contracts.errors`, so a new outage error is covered;
  - `EXTRACTION_FAILED` is `recoverable`;
  - `ENTITY_CONFLICT` is `reconcile`;
  - `ACTIVITY_TIMEOUT` (new: an activity whose attempts ran out of time) is `recoverable`;
  - anything else, including `INTERNAL`, `CONFIG_INVALID` and a code nobody listed, is
    `critical`: it holds for a human.
- **`EntityFailure.escalation`.** Each failure carries its escalation. The contract checks that
  it matches the code, so no caller can record a `SCOPE_DENIED` as recoverable.
  `DiscoverDomain` builds failures with `entity_failure`: an `ApplicationError` gives its code;
  a Temporal timeout gives `ACTIVITY_TIMEOUT`; any other cause gives `INTERNAL`.
- **`BUDGET_EXCEEDED`** is an LLM budget error in the control plane (ADR-029), not a gateway
  code. It is final and escalates as `critical`. A gateway call over its own budget is parked
  as `RATE_LIMITED` with a `retry_after` (ADR-016), as before.
- **Not built: the GEI heartbeat.** No GEI toolbox, data-plane worker or `dp-cin` queue exists
  yet. The heartbeat and its timeout come with the first GEI job activity (Track A).

## Consequences
- **Verified, unit:** the network rule's delays and its sixth-attempt end; an unexpected
  exception named by type only, with its text not in the details; a store outage in the
  extraction activity; escalations for every gateway code and the control codes; the
  escalation check on `EntityFailure`; `entity_failure` for a coded error, a timeout and an
  unknown cause.
- **Verified, integration:** a scope the gateway refuses fails alone as `SCOPE_DENIED`,
  `critical`, while the other scopes complete.
- **A model outage now ends sooner.** `LLM_UNAVAILABLE` used to retry until `schedule_to_close`.
  It now ends after 6 attempts, about a minute of waits plus the attempts themselves, as a
  `recoverable` failure. It does not fall back to the extractor. Whether a model outage should
  fall back is an open question for the Phase 4 exit criterion (a run with Bedrock disabled).
- **Findings are not built.** The escalation is recorded on the failure; the finding records,
  the remediation loop (13.4) and the decision queue come later.
- Amends [ADR-023](adr-023-error-taxonomy-retries.md) (control-plane errors now have a rule),
  [ADR-031](adr-031-agent-catalog-and-entity-agent.md) (a refused call raises
  `ToolRefusedError`) and [ADR-035](adr-035-discovery-workflows.md) (activity errors go through
  `control_error`; failures carry an escalation).
