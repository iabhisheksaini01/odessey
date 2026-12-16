# ADR-061: Plan Reviewer

## Status
Accepted

## Context
Doc 10, 10.5 (`review_org_plan`) lists the findings expected for our org before approval:
- **high:** an external contractor's grant compiles to admin on cart-service;
- **medium:** legacy-billing is disabled, and GEI cannot read it;
- **medium:** quiet windows are unknown;
- **low:** user-scoped required reviewers are not migrated.

The agent catalog had the Plan Reviewer as planned:
- reasoning model alias, output `PlanReview`;
- fallback "no findings; the plan still needs human approval".

Everything a review needs was already stored by earlier steps:
- the dry run and its blocked operations (ADR-059);
- lanes, waves and findings (ADR-058);
- widenings (ADR-054);
- mapping proposals waiting for the sandbox (ADR-052);
- answers given with a reason.

The team chose (10.5 questions):
- an evidence pack and no tools for the agent;
- rule findings always, with the agent adding to them;
- high findings acknowledged at approval;
- the review's digest sealed into the plan.

## Decision
- **Evidence pack** (`engines/review.plan_evidence`, pure): one item per thing an approver should
  look at, each with an id `<kind>:<n>`, a summary and facts:
  - `blocked_op`: blocked roots only, with a cause (`disabled`, `too_large`, `refused`,
    `precondition`) and how many operations they block. Cascaded blocks are counted, not
    repeated;
  - `conflict`;
  - `widening`;
  - each wave finding by its kind;
  - `rule_gap` (per repository);
  - `pending_rule`;
  - `destructive_decision` (an answer given with a reason).
- **Review rules are pack data** (`skills/plan/review.yaml`):
  - for each item, the first rule of its kind whose `when` matches the item's facts gives a
    finding, with severity, domain, and issue and suggestion templates over the summary and
    facts;
  - ids are `rule:<rule id>`, numbered `.2`, `.3` when a rule fires again;
  - a template naming a fact the item lacks is a configuration error;
  - severities follow doc 10: widening high, disabled source medium, unknown quiet windows
    medium.
- **People's names stay out of the model:**
  - an evidence item marks facts about a person `private`, such as the widening's name, and its
    summary never carries them;
  - approvers see the name in the rendered finding;
  - the model's copy of the pack says `withheld`.
  - Found in the live run, where a guest's display name is an address.
- **The Plan Reviewer Agent** (`plan_reviewer@1`, reasoning, built):
  - holds no tools;
  - reads the evidence pack as untrusted data, with private facts withheld;
  - may add up to five findings (`agent:<n>`); each must cite evidence ids, which a validator
    checks exist;
  - cannot drop or soften a rule's finding;
  - its fallback adds nothing, so the rules' findings stand alone;
  - catalog fallback text updated to say so.
- **Activity `review_plan`** (WF1 patched step `plan-review`, after the dry run, before
  sealing):
  - saves the evidence to `plan/review_evidence.jsonl.gz`;
  - findings are merged: rules first, then the agent's, each by severity;
  - `review_sha256` is the digest of the findings;
  - saved as the agent output, so a retry asks nothing again.
- **Sealing:** `PlanContext.review_sha256` pins the review; approving the hash approves what
  the review reported.
- **Approval:**
  - the plan request carries the high findings' ids; `pending_plan` shows them (`acknowledge`);
  - `ApprovePlan.acknowledged` must include every one, or the gate refuses the approval. A
    send-back needs none;
  - each answer keeps what it acknowledged (`HumanAnswer.acknowledged`, migration 0021
    `control.manifest_approvals.acknowledged`);
  - CLI `approve-plan --acknowledge <id>` (repeat).
- **Output:** `DiscoveryResult.plan_review`; story lines list each finding with rule or AI.
- **Pack 0.21.0:** the review rules and the `plan_reviewer@1` prompt. Schema `plan.review`.

## Consequences
- **Verified on the planted recordings** (full pack):
  - rules: `disabled-source` (medium), `widening` (high), `quiet-window`, `rule-gap`;
  - the reviewer added one finding citing an evidence item;
  - the review digest is sealed;
  - the approver had to acknowledge `rule:widening`, and an approval without it was refused.
- **Where we differ from doc 10:**
  - the "user-scoped required reviewers become CODEOWNERS PRs" finding is not produced, since
    CODEOWNERS is not built. A rule can be added with it;
  - doc 10 cites "access_matrix row 31"; evidence here is the run's own item ids.
- **Not built yet:**
  - **Plan diff as evidence:** the review runs before sealing, so it does not see the diff
    against the last approved plan.
  - **Evals for the Plan Reviewer** on recorded plans.
- **Replay:** history set `2026-12-09-plan-review`.
