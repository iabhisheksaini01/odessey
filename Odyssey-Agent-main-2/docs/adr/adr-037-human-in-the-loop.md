# ADR-037: Human in the loop: updates, signals, queries and discovery decisions

## Status
Accepted

Amended by [ADR-038](adr-038-run-state-homes.md) and [ADR-040](adr-040-provider-resolution.md).

## Context
Doc 10, 5.3 gives the runs a human interface:

- **Updates** (validated, acknowledged): `approve_plan(manifest_hash, approver)`,
  `answer_decision(decision_id, choice, by)`, `approve_rule(rule_id, version, by)`,
  `answer_checklist(item_id, answer, by)`.
- **Signals:** `pause`, `resume`, `abort(reason)`.
- **Queries:** `progress()`, `pending_decisions()`, `current_level()`.
- **Four-eyes:** the validator rejects `approve_plan` when the approver started the run or lacks
  the `approver` role (Phase 15).
- **Long waits** use durable timers and reminder activities (portal notification or email).
  Nothing times out silently.

Most of what these updates answer does not exist yet:

- the plan and its manifest hash (Phase 10);
- the rule library (13);
- checklist items (findings);
- roles and signed-in identities (15);
- a portal or a mail channel.

The Phase 5 exit criterion also asks that a plan approval sent while workers are down is applied
when they return.

## Decision
- **Scope: the gate, with discovery decisions as its first use.** The user chose this slice.
  WF1 gets every update, signal and query. Decisions are the only requests it opens now, so
  `approve_plan`, `approve_rule` and `answer_checklist` refuse every call as `NOT_PENDING` until
  their phases open requests.
- **Contracts** (`urmp_contracts.human`):
  - `Principal` is `kind:name`, such as `user:<id>`.
  - `RoleGrants` holds three roles from 15.3: `operator`, `approver`, `rule_approver`.
  - `REQUEST_ROLES` says which role answers each kind of request: approvers answer plans and
    decisions, rule approvers answer rules, operators answer checklist items.
  - `FOUR_EYES` holds `plan` only, as 5.3 says. The starter may answer a decision.
  - `Decision` follows doc 10's decision record (Storage 5): id, question, options, a default
    that must be one of the options, evidence, affected operations.
  - One input model per update and per signal. Signals carry `by`, for the role check and the
    log.
  - `HumanAnswer` (kind, key, choice, by, at) is the update's acknowledgement and the record of
    the answer.
  - `Progress` and `Reminder`.
- **One path for every request** (`urmp_control.temporal.human.HumanGate`). The gate is plain
  state with no Temporal import. A request has a kind, a key and its choices; an approval has
  the one choice `approve`. `check` refuses an answer with one of four new codes:
  - `NOT_PENDING`: no such request is open, or it was already answered;
  - `ROLE_MISSING`: the sender lacks the kind's role;
  - `FOUR_EYES`: a plan approval from the principal who started the run;
  - `CHOICE_INVALID`: the choice is not one of the request's options.

  The plan, rule and checklist kinds take the same path as decisions, so the checks they will
  need are already tested.
- **Updates.** Each validator runs `check`, so a refused update is rejected before Temporal
  accepts it and never reaches the history. Each handler checks again, then records the answer
  with `workflow.now()` and returns it. Refusals reach the sender as an `ApplicationError` whose
  type is the code, for the Phase 15 API to map to HTTP statuses.
- **Signals.** Temporal cannot refuse a signal back to its sender, so a signal from a principal
  without the operator role is ignored and logged without the principal. Pause and abort take
  effect between steps: before each order of domains and before each decision round. A running
  child finishes first. The first abort wins. Abort also ends a wait for answers.
- **Queries:**
  - `progress()` gives status, paused, domains planned and done, sets, records, failures,
    pending decisions and the abort reason.
  - `pending_decisions()` gives the open decisions in the order they were asked.
  - `current_level()` is `None`: levels belong to WF2.
- **Discovery decisions.** Every failed invocation becomes a decision with the options `retry`
  and `exclude`; the default is `retry`. The question names the skill, code, escalation and
  message (ADR-036).
  - **Every failure, whatever its escalation.** Findings and the remediation loop (13.4) do not
    exist yet, so a human answers each one.
  - **How a round runs.** WF1 asks all of a round's decisions, then waits for every answer. Each
    domain that had a decision runs again as a new child (`{wf}.{domain}.{round}`):
    - an excluded invocation is skipped, with the decision in the skip reason;
    - stored sets are found again without reading;
    - only retried invocations call the gateway.

    A new failure gets a new decision (`dec:discover:{invocation}:{round}`). Discovery finishes
    when a round has no failures, or when the run is aborted.
  - **The result.** `DiscoveryResult` carries `status` (`completed` or `aborted`), the abort
    reason and every answer.
- **Reminders.** The wait has no end of its own. Each time its durable timer
  (`reminder_seconds`) fires, `send_reminder` adds one row per open item to
  `control.notifications` (migration 0003), addressed to the role that answers it.
  - Adding the same reminder again adds nothing.
  - The Phase 15 portal and any mail sender read the table and set `sent_at`.
  - If the reminder activity fails, the failure is logged and the wait goes on.
- **Roles from the profile until Phase 15.** `control.roles` and `control.reminder_seconds`
  (default 14400, at least 60) are new settings. Settings 6.1.0 is a minor version: the new
  fields have defaults, and nobody holds a role by default.
  - `RunInput` gains `started_by`, `roles` and `reminder_seconds`, fixed when the run starts,
    so validators check them without reading configuration.
  - A role change applies to runs started after it.
- **CLI.** `urmp-control discover` needs `--as <principal>`. New commands: `pending`, `decide`,
  `pause`, `resume` and `abort`. Answers and signals are validated before Temporal is reached.

## Consequences
- **Verified, on the local Temporal and Postgres:**
  - a refused scope waits for a decision while the other scopes are stored; `exclude` completes
    the run without reading again;
  - `retry` runs the failed invocation again and asks again;
  - each round is its own child;
  - every refusal code reaches the sender, and refused updates are not in the history;
  - reminders repeat on the durable timer until the decision is answered;
  - abort ends the wait with its reason;
  - a paused run starts nothing until resumed;
  - a history with an update and a timer replays on the current code;
  - the worker fixes the profile's roles into the run.
- **Exit criterion, with a decision in place of the plan.** An answer sent while no worker runs
  is applied when a worker returns. Temporal 1.37 cannot admit an update without a worker
  (`ADMITTED` is not supported), so the sender's call stays open until a worker accepts it. If
  the sender gives up, the answer is not stored and must be sent again. The plan approval
  itself is tested when the plan exists (Phase 10).
- **No authentication until Phase 15.** Anyone who can reach Temporal can claim any principal
  with `--as`. The role and four-eyes checks hold only once the control-surface API, signed in
  through Entra OIDC, is the only client that sends updates.
- **Not built:**
  - the requests behind `approve_plan`, `approve_rule` and `answer_checklist`;
  - a Postgres `decisions` table (5.4); decisions and answers live in the workflow and its
    result;
  - findings and the remediation loop, which will take recoverable failures off the human;
  - delivery of notifications;
  - cancelling running children on abort;
  - the "run stalled for 30 minutes without a pending decision" alert.
- **Histories from before this change do not replay:** `RunInput` has new required fields.
  There are no production runs, and the replay test records its own history.
- Amends [ADR-035](adr-035-discovery-workflows.md): WF1 waits for decisions, and its result
  carries status and answers.
