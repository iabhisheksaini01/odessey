# ADR-060: Seal, approve and diff the plan

## Status
Accepted

## Context
Doc 10, 10.4 (`seal_manifest`): the plan manifest is canonical JSON (RFC 8785) of:
- the operations, sorted by id, with their compiled requests (body hashes);
- the topology and every decision, with who and when;
- the skill pack hash, the mapping rule versions and the rule-library versions used;
- the gateway policy version and limits profile;
- the excluded scope.

`manifest_hash = sha256(JCS(manifest))`. Any change gives a new hash, which needs approval again.
A re-plan shows a plan diff (added, removed, changed) against the last approved manifest.

What existed:
- the dry run (ADR-059) saved an unapproved plan manifest of operation id, tool and arguments
  hash only;
- the human gate had a plan request kind with the four-eyes rule (`FOUR_EYES`), but nothing
  asked it, and `approve_plan` refused every request;
- the gateway admits a write only for an operation of an approved manifest of its run, with the
  same arguments hash (ADR-043).

The team chose (10.4 questions):
- seal, approve and diff in this section;
- the gateway pin through a gateway read tool;
- the number of approvals as a profile setting, default 1;
- a send-back ends the run, and a re-plan is diffed against the last approved plan.

## Decision
- **Manifest 1.3.0:**
  - plan operations add `level`, `entity`, `kind`, `target`, `body_sha256` (the dry run's
    request preview; none for a delete) and `depends_on` (the sealed operations it waits for);
  - a plan manifest carries `plan`, a `PlanContext`:
    - `manifest_version` 1, `source`, `target`;
    - `topology` and `excluded` (`project:<name>`) from the topology decision;
    - `skill_pack` as `ref#sha256:…`;
    - `rules`: every mapping rule a record of the run was mapped by (`rules_applied`);
    - `gateway_version` and `gateway_policy`;
    - `approvals_required`;
    - `decisions`: every answer of the run except the plan's own, sorted by id, with kind,
      choice, by, at and reason;
  - only a plan manifest has a context, and it lists its operations by id;
  - the hash leaves unset fields out, so foundation and snapshot manifests hash as before.
- **No rule-library versions yet:** the rule library is not built. When it is, its rule ids join
  `rules`.
- **Gateway policy** (`gateway.policy.get`, read):
  - returns the gateway's package version and the sha256 of its `limits.yaml` and of its tool
    registry (each tool's name, role, destructive flag, dry-run and read-back);
  - `policy_sha256` covers all three;
  - computed once at start-up, so a plan is sealed under the policy that is serving.
- **Sealing** (activity `seal_plan`, WF1 patched step `seal-plan` after the dry run):
  - reads the dry-run artifact, the plan operations, the topology decision and the rules;
  - reads the policy as the plan worker;
  - the dry run no longer saves a manifest (`DryRunSummary.manifest_hash` stays empty);
  - nothing to write means nothing to seal or approve.
- **Diff:**
  - against the last approved plan manifest for the same tenant, source and target in another
    run;
  - operations are matched by `entity:kind:target`, since ids belong to their run;
  - a change is any of tool, arguments hash, body hash, level, or what it depends on (compared
    by key);
  - the first plan shows everything as added.
- **Approval:**
  - profile `plan.approvals_required` (settings 6.7.0, 1 to 5, default 1);
  - the gate opens the plan request for that many distinct approvers;
  - the run's starter is refused (`FOUR_EYES`), and an approver counts once;
  - `ApprovePlan` gains `choice` (`approve` or `send_back`) and `reason`. A send-back needs a
    reason and closes the request at once;
  - the run waits with the same durable reminders as decisions;
  - query `pending_plan` gives the hash, the approvals needed and who has approved;
  - CLI `urmp-control plan` and `urmp-control approve-plan --manifest … [--send-back --reason …]`.
- **Recording** (activity `record_plan_approval`, migration 0020 `control.manifest_approvals`):
  - every approver's answer is kept;
  - the manifest's `approved_by` and `approved_at`, which the gateway reads, are set only when
    enough distinct approvers approved and nobody sent it back. The gateway's enforcement is
    unchanged;
  - a send-back aborts the run with `plan sent back: <reason>`.
- **Output:** `DiscoveryResult.plan` (the sealed plan and its diff) and
  `DiscoveryResult.plan_approval`; story lines name the plan, the diff and each approver's
  answer.
- **Test rig:** a run started through the rig is approved by its approver, never the starter,
  unless a test answers the plan itself (`approve_plans=False`).

## Consequences
- **Verified on the planted recordings** (full pack):
  - the plan seals the dry run's would-create writes;
  - topology A, `project:test1` excluded, the pack ref with its digest;
  - the run's mapping rules, its decisions and the gateway policy;
  - approved by an approver who did not start the run.
- **Two approvals required:** the starter is refused, a second approval by the same approver
  is refused, and a send-back ends the run with the manifest unapproved.
- **Re-plan:** a second run of the same org matches every operation of the first approved
  plan.
- **Not built yet:**
  - **Execution of the approved plan** (Phase 11).
  - **The Plan Reviewer** (10.5) and its findings before approval.
  - **Rule-library versions** in `rules`.
  - **Gateway check of the policy:** the gateway does not yet refuse a manifest sealed under a
    different policy than it serves. With the pin in the manifest, that is a one-line check
    when execution starts.
- **Replay:** history set `2026-12-09-plan-approval`.
