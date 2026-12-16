# ADR-065: Generating rules and validating them in the sandbox

## Status
Accepted

## Context
Doc 10, 11.3 (`generate_rule` → `validate_rule_in_sandbox`):
- the generator is the Mapping Agent (Track B's Pipeline Translation Agent comes later);
- the sandbox is a separate org (the profile's `target.sandbox_org`), reached through the gateway with the `sandbox:*`
  principal, which may execute only there;
- validation is behavioural: not "the ruleset was created" but "it blocks what ADO blocked".

What existed:
- the rule library and search (ADR-063, ADR-064);
- an approved emulated or low-confidence mapping became a `pending_rule`, which the approval gate
  defers (ADR-062);
- the gateway's `sandbox` principal kind, held to the sandbox org by the scope check (ADR-001);
- execute tools for repositories and rulesets (ADR-059).

The team chose (11.3 questions):
- **Sandbox org:** create it now, and build against it live.
- **Coverage:** one generic engine for every kind of rule, not a chosen few. New kinds of rule
  are new scenarios.
- **Scenarios:** hybrid. The pack's scenario when there is one, the Scenario Agent's draft
  otherwise, and a human approves either before it runs.
- **Flow:** a workflow of its own, with a system-approved sandbox manifest.

## Decision
- **Generating a rule** (`engines/rule_learning`, activity `generate_rules`, WF1 patched step
  `rule-learning` after the mappings are decided):
  - each approved `pending_rule` mapping becomes a rule version, with no model call;
  - **id:** `rule:<source signature>`;
  - **form:** the canonical type plus the construct's own fields. What the item's maps emitted
    (scope, enforcement) is left out (ADR-064);
  - **origin:** the agent, prompt version and run that proposed it;
  - **evidence:** the search text, embedded so the rule can be found once approved;
  - **versions:** a version with the same meaning (signature, pair, scope, kind, form, lowering)
    is reused; another form is the next version.
- **Validation runs on its own:**
  - WF1 starts a `ValidateRule` child per rule with parent close policy `ABANDON`, and does not
    wait;
  - the run id and workflow id come from the migration run and the rule;
  - started by `system:rule-learning`, so no person is the starter.
- **Scenarios** (`skills/rules/scenarios/*.yaml`, contract `rule.scenario`):
  - **shape:** setup, cases and teardown made of steps; each step is one sandbox action with
    arguments and, inside a case, an expectation on what GitHub did (`outcome: refused`);
  - **inputs:** arguments come from the rule's own form through the mapping DSL (`$.rule.…`,
    `$.params.…`), with three new functions: `glob_example`, `plus`, `path_of_length`;
  - **the bar,** for pack scenarios and agent drafts alike:
    - setup creates the repository first and applies the rule;
    - teardown deletes the repository;
    - some case proves a refusal or a block;
  - **coverage:** the pack has one per ruleset feature the GitHub maps lower to:
    - **push:** file path restriction, file size, path length;
    - **branch:** creation, update, non-fast-forward;
    - **pull request:** reviews, required status checks.
  - **no pack scenario:** the Scenario Agent (`scenario_writer@1`, no tools, contract
    `rule.scenario_draft`) drafts one from the rule, quoted as untrusted data. Its draft must
    meet the same bar, target the rule's feature, need no actor but the App, and render for the
    rule. Its fallback drafts nothing, and the rule waits.
- **Rendering** (`engines/sandbox`):
  - every argument is known before the first write, so the manifest pins each one. For example,
    a pull request is named by its branches, not a number GitHub gives later;
  - each step's arguments are checked against its tool's contract when rendered;
  - `apply_rule` lowers the rule's form through the pack's GitHub maps and the plan's argument
    builder, as the migration would, scoped to the sandbox repository (blocking, the default
    branch). The sandbox applies exactly the ruleset a migration would.
  - The rule is lowered first. Scenario inputs read the parameters of the GitHub rule it lowers
    to (`$.feature.restricted_file_paths`): the test is of what GitHub will enforce, not of the
    canonical form. A rule that lowers to no rule of the scenario's feature cannot run, and the
    reason gives the maps' own notes.
- **Proposals are checked against the lowering** (`claimed_feature_problem`): a Mapping Agent
  proposal whose form does not give the GitHub ruleset rule it claims is sent back, within the
  agent's one retry. The reason gives the maps' notes and the form fields the maps read to emit
  that rule (`GitHub's file_path_restriction comes from blocked_paths`). Only ruleset rule types
  the pack's policy map emits are checked.
- **The flow** (`ValidateRule`):
  1. Record the validation as a run of its own (`control.runs.kind = rule_validation`, status
     `validating`), choose the scenario and render it. Anything that stops it running is said,
     and the rule stays `pending_validation`.
  2. A rule approver (request kind `rule`) approves or rejects the scenario, shown with each
     case and what it proves. A rejection leaves the rule waiting.
  3. Seal the sandbox manifest (kind `sandbox`) of exactly the rendered steps, approved by
     `system:rule-sandbox`: the human gate was the scenario.
  4. Run the steps through the gateway as `sandbox:rule-validator`, in order. A failed setup
     skips the cases, a failed case step skips the rest of its case, and teardown always runs.
  5. Judge each case and record one validation per case. Every case passed moves the rule to
     `pending_approval`; any failed moves it to `rejected`.
- **Gateway:**
  - **tools:** 14 sandbox tools, 7 steps and 7 read-backs. They are `sandbox_only`, refused for
    any other principal.
  - **refusals:** a refusal is an observation, told from other failures by GitHub's message, so
    a stale-commit 409 is an error and never proof that a rule blocked a push. The client reads
    such answers itself only when a tool asks (`read_statuses`).
  - **retries:** each write has a read-back and a dry run that finds a step already landed.
  - **credential:** the sandbox org has its own installation token (`GITHUB_SANDBOX`), held only
    by sandbox and ruleset tools. A sandbox principal's calls go through it alone, and no other
    caller sees it.
  - **scope:** the profile's `target.sandbox_org` is now the scope policy's sandbox org; before,
    no org was, and sandbox principals were refused everywhere.
- **Operator commands:** `validate-rule`, `scenario`, `approve-scenario`, `validation`.
- **Storage** (migration 0024):
  - run kind and the `validating` status;
  - manifest kind `sandbox`;
  - `rule_validation_runs`: the rule, its scenario and digest, who wrote it, who approved it;
  - `agent_outputs` keeps the Scenario Agent's draft, so a retry asks once.

## Consequences
- **Verified:**
  - a full discovery run learns the reserved-names rule, starts its validation, and a rule
    approver approves the pack scenario;
  - in the sandbox fake, the restricted path is refused and another accepted, the repository is
    created and deleted, the rule is `pending_approval` with two passed validations, and the
    ledger shows each step under the sandbox principal;
  - only a rule approver may approve a scenario, and a rejection leaves the rule waiting.
- **Live, against the seeded ADO org, the real model and the POC's sandbox org:**
  1. **First run:**
     - The Mapping Agent proposed `{block_reserved_names: true}` with a `file_path_restriction`
       lowering, which the maps cannot carry.
     - The rule was stored. Its validation stopped before any GitHub write, with an unclear
       reason.
     - This led to the lowering-first rendering and the proposal check above.
  2. **Second run:**
     - The check sent the proposal back.
     - On its retry the agent added explicit case-insensitive globs but kept the flag.
     - The map rule `gh#push_reserved_names` marked any flagged policy unmapped, patterns or
       not, so the record dropped out of the desired state. That was a map bug a real migration
       would hit too.
     - Fixed: the flag is unmapped only when `blocked_paths` is empty. Policies without
       patterns are unchanged.
  3. **Third run:**
     - The agent's retry passed. The human decision approved the mapping, and the run stored
       `rule:ado.policy:db2b9b4c-…@2` and started its validation.
     - A rule approver approved the pack scenario.
     - In the sandbox org the gateway created a private repository and applied the push
       ruleset with the agent's globs.
     - Pushing `CON` was refused by GitHub ("409 Repository rule violations found: File path
       is restricted"), and an ordinary file was accepted.
     - The repository was deleted, leaving 0 repositories in the org.
     - Both cases passed, and the rule is `pending_approval`.
     - Every step is in the gateway's operation store and audit trail under
       `sandbox:rule-validator`, under a manifest approved by `system:rule-sandbox`.
     - Version 1 stays `pending_validation`, with its reason on record.
- **Limits:**
  - **one actor:** the App acts as itself, with no bypass. Behaviour tied to a person ("this
    group may not create branches", bypass for a team) needs a second sandbox account, and a
    scenario that needs one cannot run yet;
  - **file size:** the Contents API takes files up to 100 MB, so a size limit over that cannot be
    tested and the rule says so.
- **Not built yet:**
  - **11.4:** approval of a `pending_approval` rule, promotion to global;
  - **the AB# link check:** the workflow-file check of doc 10's example, and a case that shows a
    required check passing;
  - **the approval gate's third path** (ADR-062): approving a pending rule within the same run.
- **Replay:** history set `2026-12-10-rule-sandbox`.
