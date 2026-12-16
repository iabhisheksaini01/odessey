# ADR-038: Where run state lives: runs and agent outputs

## Status
Accepted

## Context
Doc 10, 5.4 gives each `state[...]` key of docs 6 and 7 a home:

| State key | Home | Shape |
|---|---|---|
| `providers`, `topology` | Postgres `runs` (+ workflow memo) | small JSON |
| `skills_index` | S3 (pack) + hash in `runs` | ref |
| `domain_plan` | Postgres `agent_outputs` | JSON |
| `inventory[domain]` | Postgres `entities` (status `extracted`) + S3 for bulk sets | rows + refs |
| `unknowns`, `checklist` | Postgres `findings`, `checklist_items` | rows |
| `canonical`, `identity_map`, `access_matrix` | Postgres `entities` (status `mapped`), `identity_map`, S3 for the matrix | rows + ref |
| `target_snapshot`, `reconcile` | S3 snapshot + `entities.reconcile_class` | ref + column |
| `org_plan`, `manifest_hash` | Postgres `plans` (immutable once sealed) | row |
| `operations` | Postgres `operations` | rows (checkpoint per op) |
| `parity`, `findings` | Postgres `verifications`, `findings` | rows |
| receipts | S3 Object Lock + `receipts` index | signed blobs |

Before this change only `entities` existed (ADR-035). WF1 already produces two more of these
states: a run with a starter, a skill pack and a status, and the supervisors' plans. Neither
was stored outside Temporal.

## Decision
- **Scope: homes for state that exists now.** `control.runs` and `control.agent_outputs`
  (migration 0004). Every other home comes with the phase that writes to it:

  | Home | Phase |
  |---|---|
  | resolved `providers`, `topology`, the workflow memo | 6 |
  | `entities` status `mapped`, `identity_map`, the access matrix | 8 |
  | target snapshot, `reconcile_class` | 9 |
  | `plans` | 10 |
  | `operations` | 12 |
  | `verifications`, `findings`, `checklist_items` | 13 and the checklist |
  | receipts | 14 |
  | bulk sets in S3 | bulk mode (7.1) |
  | S3 copy of the pack | signed pack release (ADR-026) |

  A table with no writer would only fix a schema before its data exists.
- **`control.runs`** (Storage 1), written by the `record_run` activity as WF1's first step.
  - **Fixed at start:**
    - `source` and `target` as `provider:org`, from the profile;
    - `skill_pack` as `ref#digest`, the "hash in runs" of `skills_index`;
    - `started_by`;
    - `workflow_id`.

    Starting the same run again sets it back to `discovering`. Starting it with any other fixed
    value is a `RUN_CONFLICT`: a run uses one skill pack for its whole life (Storage 1), so a
    new pack needs a new run id.
  - **`topology`** is null until the topology decision (Phase 6).
  - **`status`** follows WF1 through `set_run_status`, at each change: `discovering`,
    `awaiting_decisions`, `completed`, `aborted`.
    - `awaiting_decisions` is not in doc 10's enum; it is WF1's wait for discovery decisions
      (ADR-037).
    - `planning`, `awaiting_plan_approval`, `executing:L<n>`, `verifying` and `held` come with
      their phases.
- **`control.agent_outputs`.** One output per run, agent and key: the Org Supervisor's plan
  under `org`, and each domain supervisor's plan under its domain. A row holds the output, its
  digest, and whether an agent or the catalog fallback made it, with the fallback's reason.
  - The planning activities return a stored output instead of planning again. A retry, a later
    decision round or a restarted run then works from the plan the run started with, as
    extraction does with stored sets.
  - Another output under a stored key is a `RUN_CONFLICT`.
- **Same rules as the other control tables:** nothing stored is overwritten, an outage is
  `STORE_UNAVAILABLE` (the network rule, ADR-036), and there are no foreign keys between
  control tables.

## Consequences
- **Verified:**
  - **Integration:**
    - the run row follows WF1 from `awaiting_decisions` to `completed` or `aborted`;
    - each supervisor's output is saved once across decision rounds;
    - a stored plan is returned instead of a new one;
    - a run restarted on another pack, or another output under a stored key, is refused;
    - the worker records `provider:org` from the profile.
  - **Live, against the seeded org:** the run row ends `completed` with the seeded org as its
    source.
- **`agent_outputs` holds plans, not doc 10's `AgentOutput` envelope.** Evidence, confidence
  and the proposal status arrive with the first supervisor that is an agent (7.1, 7.2).
- **The run's LLM budget and spend** are not columns: the budget is in the profile, and the
  spend is the sum of the run's `llm_calls`. The control surface (Phase 15) reports both.
- **A status write that fails after its retries fails WF1.** The run row then shows the last
  status written, and the workflow's failure is in Temporal.
- Amends [ADR-035](adr-035-discovery-workflows.md) (WF1 records its run, and the planning
  activities store their plans) and [ADR-037](adr-037-human-in-the-loop.md) (the run status is
  also in `control.runs`).
