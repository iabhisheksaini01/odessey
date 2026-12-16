# ADR-068: Level execution

## Status
Accepted

## Context
Doc 10, 12.2:
- **Fan-out:** `ApplyEntityBatch` child workflows of at most 25 operations, run concurrently
  within the provider budget. GitHub's content-creation budget is the usual bottleneck.
- **Each operation:** a gateway call, then its operations row (`succeeded`, `failed` or
  `ambiguous`, output, ledger id).
- **Level gate:** a level ends when every operation is `succeeded`, `skipped` (by a decision) or
  `escalated`. Then `VerifyLevel` (Phase 13) runs before the next level.
- Doc 10, 5.1 has `WF2_ExecuteLevels` started by the plan approval signal.

What existed:
- the approved plan's operations, stored `pending` with their approved arguments (ADR-067);
- the gateway's idempotent writer, which reads back after a write, and its retry rule per error
  code (ADR-016, ADR-023);
- the human gate and its decisions (ADR-037).

The team chose (12.2 questions):
- **Start:** an operator command.
- **Failures:** a human decides per operation.
- **Gate:** statuses only, until Phase 13.
- **Live check:** teams only.

## Decision
- **Starting:** `urmp-control execute --run-id … --as <operator> [--entity <entity> …]` starts
  `WF2_ExecuteLevels` for the run's approved plan.
  - Approval allows the writes; the operator picks when they happen. This departs from doc 10's
    "plan approval signal". An auto-start can be a profile setting later.
  - An execution may be started again: for other entities, or after a fix. What succeeded is not
    run again. The workflow id is the run's, reused once the last execution has finished.
  - `prepare_execution` refuses a manifest that is not the run's approved plan, a plan whose
    operations were not stored at seal, and an entity the plan has no operations of.
- **Scope by entity:** `--entity` narrows one execution to some entities. Operations of other
  entities stay `pending`, and so does any operation in scope that needs one of them.
- **Levels, rounds and batches:**
  - Levels run in order.
  - Inside a level, operations run in rounds. Each round holds the operations whose dependencies
    have all succeeded: a child team waits for its parent in the same level.
  - A round is split into `ApplyEntityBatch` children of at most `execution.batch_size` (25).
    At most `execution.max_batches` (2) run at once (profile settings, schema 6.9.0).
  - A batch writes one operation after another, as GitHub asks of one integration. A failure is
    recorded and the batch goes on: everything in it is ready on its own.
- **One operation** (`execute_operation`):
  - It is marked `running`, then one gateway call as `worker:execute` under the approved
    manifest and the operation's id. The gateway checks the arguments and body (ADR-067) and
    writes at most once (ADR-016).
  - `succeeded` keeps the tool's read-back as output, with the ledger id.
  - A final error is recorded `failed` with its code. A retryable one retries by its code's rule
    (ADR-023); when the retries are spent, the batch records it `failed`.
  - An ambiguous write that stays ambiguous after its retries is recorded `failed` with
    `AMBIGUOUS_WRITE`, and a human decides. The `ambiguous` status is left for Phase 13's verifier.
- **Failures go to a human:**
  - Each failed operation asks decision `dec:exec:<operation>:<attempt>`: `retry`, `skip` or
    `escalate`. Skip and escalate need a reason. The level waits, with reminders.
  - `retry` runs it again in the next round.
  - What depends on a skipped or escalated operation is skipped, with why ("needs X, which was
    skipped").
  - The reason is kept on the operation's row. Migration 0027 lets a failed operation be
    skipped.
  - `urmp-control decide` sends a `dec:exec:` answer to the execution workflow. `urmp-control
    execution` prints its story and what it waits for.
- **The level gate:** a level ends when nothing in scope is left that can run. Its result counts
  succeeded, skipped, escalated and those left pending (waiting for operations outside this
  execution). Phase 13 adds `VerifyLevel` at that point, behind a workflow patch.
- **Content creation is counted for writes only:**
  - GitHub's secondary limit counts requests that create or change content. The gateway billed
    every request a write tool made to `github.rest.write`, its own lookups and read-backs
    included. A team took about eight content creations instead of one, and 34 teams took
    3.5 minutes in the test rig.
  - `github.rest.write` now names `reads_as: github.rest.read`, and the limiter bills a GET sent
    under it as a read. The same 34 teams take seconds.

- **Found live: GitHub refuses `"parent_team_id": null` on create** (422; the field is an
  integer on create, "integer or null" only on update).
  - A team without a parent now sends no `parent_team_id`.
  - Writes only add (ADR-059): an existing team keeps a parent the plan does not name, and its
    dry run no longer plans the parent away.
  - The changed body made the plan approved before it refuse those three operations at the
    gateway (ADR-067), so a new plan was sealed and approved.
- **A rejection says what was refused:** `PROVIDER_REJECTED` now carries the provider's
  structured fields: GitHub's `resource.field: code` per error, or the field path of its schema
  check; ADO's `typeKey`. Each part must be an identifier, so the provider's free text never
  reaches callers. GitHub's 422 for the null parent carried neither, so the reason came from
  GitHub's API description.

## Consequences
- **Live run** (2026-12-12, the target org, teams only):
  - The first execution hit the 422 on the three top-level teams. Each waited for a decision,
    and their 31 child teams waited too. A retry showed the same refusal, and they were
    escalated with the reason; the children and their grants were skipped.
  - After the fix and a new approved plan, which differed from the last approved one in exactly
    those three operations, all 34 teams were created. Parents ran first, and children nested
    under them: 12 under `checkout`, 11 under `payments-ado`, 8 under `platform`.
  - No membership was added and no invitation was sent. Grants wait for repositories, and
    everything outside the scope stays pending.
- **Verified (test rig):**
  - a full run's approved plan executes its 34 team creates, children after their parents in the
    same level; grants that need repositories stay pending, and so does everything outside the
    scope;
  - executing again writes nothing;
  - a team GitHub refuses is retried by its rule, then waits for a human. A skip skips its
    children with the reason, and a retry after the cause is gone succeeds;
  - a manifest that is not approved, or an entity the plan lacks, cannot run.
- **Not built yet:**
  - `VerifyLevel` and remediation (Phase 13);
  - the per-level executors such as GEI imports (12.3), so repository-dependent operations wait;
  - rollback (12.4);
  - `continue_as_new` for very long levels: a plan of thousands of operations keeps one parent
    history, so it is needed before org-scale runs.
- **Replay:** history set `2026-12-12-execution`.
