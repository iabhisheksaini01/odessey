# ADR-062: The approval gate and the plan summary

## Status
Accepted

## Context
Doc 10, 10.6 (`await_plan_approval`):
- the plan screen shows a summary by status (🟢🟡🔵🔴👤), with the decisions, checklist items,
  dry-run results, reviewer findings and plan diff;
- the gate's conditions are deterministic:
  - all blocking checklist items answered;
  - all decisions taken;
  - no critical reviewer finding open;
  - every 🟡 pending rule approved, or its operations explicitly deferred;
- `approve_plan(manifest_hash)` by an approver who did not start the run seals the plan, and the
  gateway then runs only that manifest's operations;
- the output is `state["org_plan"]`: operations, levels, waves, lanes, human decisions, blocking
  checklist items; and `state["manifest_hash"]`.

What existed:
- **10.4:** approval, four-eyes, multiple approvers, the gateway's manifest check (ADR-060);
- **10.5:** high findings acknowledged at approval (ADR-061);
- **decisions:** every one is answered before the plan is sealed, since the run waits on each;
- **checklist items:** carry `blocking`, but nothing enforced it;
- **pending rules:** mapping proposals with status `pending_rule` waited for a sandbox test and
  a rule approver, neither of which is built.

The team chose (10.6 questions):
- the gate checked before the run asks for approval, with the run waiting;
- a decision to defer each pending rule;
- a `critical` severity;
- the summary with the doc's fields plus status counts.

## Decision
- **Gate** (WF1 patched step `plan-gate`, after the review, before sealing). In order:
  1. **Critical findings stop the run.**
     - A finding of severity `critical` cannot be acknowledged.
     - The run aborts with `the plan has critical findings: <ids>`, recorded by
       `rule:plan-gate`.
     - The plan must change and be sealed again.
     - Review rule `refused` (the gateway refused a dry run) is now critical. The plan-review
       schema is 1.1.0.
  2. **Blocking checklist items.**
     - The run waits, with durable reminders, until every blocking item is answered.
     - The story names the items.
     - Discovery itself still goes on past them (ADR-049).
  3. **Pending rules.**
     - Each `pending_rule` mapping is a decision `dec:defer:<key>`: `defer` (the default) or
       `hold`.
     - A hold aborts the run (`plan held for pending rules: …`).
     - Deferred rules' source signatures are sealed into the plan as `PlanContext.deferred`.
       It is `None` when empty, so plans sealed before keep their hash.
     - A pending rule's policy was never lowered into the desired state, so it has no
       operations to remove; deferring records that the plan goes without it.
- **The approval request opens only after the gate passes.** No condition can fail again after
  that: answers stand and the review is sealed. `approve_plan` therefore needs no recheck.
- **Plan summary** (`engines/plan_gate.plan_summary`, pure; `SealedPlan.summary`, also in
  `pending_plan`):
  - `operations`: writes sealed;
  - `levels`: levels of those writes;
  - `waves`: repository waves holding a write;
  - `lanes`: repositories per lane;
  - `human_decisions`;
  - `checklist_blocking`: blocking items answered before sealing;
  - `manifest_hash`;
  - `status`:

    | Doc | Field | Counts |
    |---|---|---|
    | 🟢 | `ready` | writes that would send |
    | 🟡 | `pending` | emulated rules plus deferred pending rules |
    | 🔵 | `kept` | excluded scope that stays in Azure DevOps |
    | 🔴 | `blocked` | blocked or conflicting writes plus rules GitHub cannot carry |
    | 👤 | `human` | decisions people took |
- **Story:** the seal line adds levels, waves, lanes, decisions, blocking items and the status
  counts. `urmp-control plan` prints the summary with the waiting plan.

## Consequences
- **Verified on the planted recordings and the rig:**
  - the planted plan's summary: lanes 5 assisted, 2 expert, 1 express; 1 project kept;
  - an unanswered blocking checklist item holds the run at the gate until an operator answers;
  - a pending rule is deferred by default and sealed as deferred, and holding it stops the
    run;
  - a refused dry run (a 401 from GitHub) makes a critical finding that stops the run before
    sealing.
- **Not built yet:**
  - **Rule approval through the sandbox** (Phase 11): a third path for a pending rule, beside
    defer and hold.
  - **The plan screen itself:** the portal is Phase 15; the summary is its data.
- **Replay:** history set `2026-12-10-approval-gate`.
