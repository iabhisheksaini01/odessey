# ADR-066: Rule approval, versions, promotion and seeds

## Status
Accepted

## Context
Doc 10, 11.4:
- **Approval:** after validation passes, a rule is `pending_approval`; a human approves it
  (`approve_rule`) and it is approved at its tenant's scope.
- **Promotion:** to global is opt-in and anonymized.
- **Versions:** immutable; a change is a new version and a new validation. Receipts pin
  `rule_id@version`.
- **Deprecation:** `deprecated_by` points to the successor, and the planner warns when a
  manifest uses a deprecated rule.
- **Seed rules:** the library starts with seeds, validated in the sandbox before the first real
  run.

What existed:
- the store's guards: immutable versions, forward-only status, approval only after a passed
  validation, append-only validations (ADR-063);
- the `ValidateRule` workflow ending at `pending_approval` (ADR-065);
- a placeholder `approve_rule` update on WF1 that nothing asked for.

The team chose (11.4 questions):
- **Where:** approval at the end of `ValidateRule`.
- **Four-eyes:** build it as the framework would. The POC is the framework, and providers are
  added by others in their own files.
- **Promotion:** strict.
- **Seeds:** seed all, and validate the ones that can run now.

## Decision
- **Approval** (`ValidateRule`, patched step `rule-approval`):
  - Once every case passed, the workflow asks a rule approver (request kind `rule`, key
    `rule:<id>@<version>`), with the cases and their results in view (query `pending_rule`).
  - **Four-eyes:** the gate refuses the principal who approved the scenario (`FourEyesError`).
    A request can now name principals excluded from answering it.
  - **Rejecting** needs a reason.
  - Activity `decide_rule` sets `approved` (who, when) or `rejected`. A retry finds the decision
    already made.
- **Versions and deprecation:**
  - Approving a version deprecates the older approved version of the same rule at the same
    scope, with `deprecated_by` naming the new one (`replaced` in the report).
  - Learned and seeded versions are reused when their meaning is the same (ADR-065).
- **Receipts pin versions:**
  - The sealed plan's `PlanContext.library_rules` lists the `rule_id@version` of each library
    rule an approved mapping used as is (`DecidedMapping.pinned_rule`).
  - It is `None` when empty, so plans sealed before keep their hash. Manifest schema 1.4.0.
- **The planner warns:**
  - The plan review looks up each pinned rule's status now.
  - Review rule `deprecated-rule`: a deprecated pinned rule is a high finding naming its
    successor, which approvers acknowledge.
  - Review rule `unapproved-rule`: a pinned rule no longer approved is critical and stops the
    run before sealing (ADR-062).
- **Promotion to global** (`PromoteRule` workflow, activity `promote_rule`, command
  `promote-rule`):
  - Only an approved tenant rule can be promoted.
  - It is refused while the rule's form, lowering or signature holds any of the tenant's names:
    the names its project, repository, group, team and identity records carry, the tenant slug
    and its source and target orgs.
  - A refusal counts the names and never prints them.
  - The global version keeps the rule's meaning, with its evidence rebuilt from the form's shape
    alone. It is stored `pending_validation` and gets its own `ValidateRule`, through a rule
    approver like any rule.
- **Seed rules** (`skills/rules/seed/*.yaml`, `SeedRules` workflow, command `seed-rules`):
  - each seed is stored at scope global (tenant-free pack knowledge), `pending_validation`, with
    its search vector, and gets its own `ValidateRule`; seeding again adds nothing;
  - the seven seeds:

    | Seed | Signature | Form | Validates now? |
    |---|---|---|---|
    | reserved-names | `ado.policy:db2b9b4c-…` | push policy `blocked_paths`, case-insensitive | yes (file path restriction) |
    | sonarcloud-status | `ado.policy.status:sonarcloud/quality-gate` | required check "SonarCloud Code Analysis" | yes: the block. Not that SonarCloud reports (precondition) |
    | squash-only | `ado.policy.merge_strategy{squash}` | allowed merge methods: squash | yes (pull request rule) |
    | branch-deny-contribute | `ado.acl.branch.deny_contribute` | restrict updates | yes, without bypass |
    | group-deny-create-branch | `ado.acl.repo.deny_create_branch` | restrict creation | yes, without bypass |
    | work-item-linking | `ado.policy:40e92b44-…` | work item link → required check | no: the target's check name is not configured (ADR-025) |
    | dag-ruleset-after-bypass-teams | `dag:ruleset.bypass.team` | order edge | no: the planner checks it, not the sandbox |

  - **User-scoped reviewer** is not a seed: it names a person, so it is learned per tenant
    (ADR-065).
- **A validated rule left unanswered** (patched step `rule-approval-resumed`): a version already
  `pending_approval` whose validation ended before a rule approver answered goes straight to
  approval on its recorded results (`last_validation`), with the same four-eyes exclusion.
- **What rejects a rule** (found live, see below):
  - A case now ends `passed`, `failed` or `not_run`. `failed` means GitHub was seen doing
    something else. `not_run` means a setup step or a tool failed, or a step never ran, so the
    case tested nothing.
  - Any `failed` case rejects the rule. Every case `passed` sends it to a rule approver.
    Otherwise it stays `pending_validation`, with the reason, and `validate-rule` runs it again
    once the cause is fixed.
  - Migration 0025 lets `rule_validations` record `not_run`.
- **Revalidation** (`RevalidateRule` workflow, activity `revalidate_rule`, command
  `revalidate-rule`):
  - A version its own cases rejected is stored again, same content, as the next version, and
    validated and approved like any rule. The rejected version and its record stay.
  - Only when the pack changed since its last validation: under the same pack it would see the
    same.
  - Never when its cases all passed: that rejection was a rule approver's, and it stands.
  - Learning and seeding reuse the newest version with the same meaning.
- **Parameters GitHub requires** (found live, see below):
  - GitHub refuses a `pull_request` rule without all five review parameters, and a
    `required_status_checks` rule without `strict_required_status_checks_policy`, with 422.
  - The GitHub ruleset skill declares them in `rule_parameters`, each valued to require nothing
    (0 reviews, flags off). The desired state fills any a lowering leaves out; a value the
    lowering sets wins. This is provider data, so the maps stay as they are.
- **The pull request scenario** (version 2) shows only what the rule enforces:
  - A case may have `when`, an expression over what GitHub will enforce. The case runs only
    when it is set.
  - `unreviewed_merge_is_blocked` runs when the rule asks for reviews, and merges by a method
    the rule allows.
  - `disallowed_merge_method_is_blocked` runs when the rule limits merge methods, and merges by
    one it leaves out (`other_than`).
  - `merge_pr` takes a `method`, and the scenario functions gain `first_of` and `other_than`.
  - When no case that blocks or refuses is left, the rule waits for a scenario of its own (for
    example a rule that only asks for resolved threads), as with bypass teams.
- **Validation stops before writing** when the lowered ruleset names bypass teams. The sandbox
  has no such teams, and showing a bypass needs a second account. The rule waits rather than
  fail a setup that proves nothing.
- **Signatures:** exact search keys on the maps' signature (`ado.policy:<type id>`), which is too
  coarse for status and merge strategy policies. Those seeds use doc 10's discriminating
  signatures and are found by similarity, where a match is a candidate and gets its own sandbox
  run, until the maps sign by settings.
- **Commands:** `rule`, `approve-rule`, `promote-rule`, `revalidate-rule`, `seed-rules`.

## Consequences
- **Live run** (2026-12-11, the sandbox org, real GitHub):
  - Seeding stored the seven seeds. The five that can run waited for scenario approval; the
    DAG and work-item seeds said why they cannot run.
  - A learned rule's second version was approved by a second rule approver after the first was
    refused as the scenario's approver.
  - Promotion of that rule was refused: it still holds one of the tenant's names.
  - The squash-only seed's ruleset write got 422: its pull request rule lacked GitHub's required
    review parameters. That setup error rejected the rule under the old policy. Both are fixed
    above.
  - `revalidate-rule` then stored the same rule as version 2 under the changed pack. GitHub
    took the ruleset with the filled-in parameters, blocked a plain merge into the protected
    branch, and merged the same change into an open branch. The repository was deleted
    afterwards. Version 2 was approved by the second rule approver; version 1 stays rejected.
- **Verified:** also:
  - a full run's learned rule is approved end to end by a second rule approver;
  - the scenario approver is refused as rule approver, and a rejection without a reason is
    refused;
  - approving version 2 deprecates version 1 with its successor;
  - a sealed plan pins the library rule it used;
  - a deprecated or withdrawn pinned rule becomes a high or critical finding;
  - promotion refuses a rule naming the tenant's org and promotes a clean one to a global
    version awaiting validation;
  - seeding stores the seven seeds once, and the DAG seed's validation says why it cannot run;
  - a setup error leaves the rule `pending_validation`, and only a case that saw GitHub do
    otherwise rejects;
  - revalidation is refused under the same pack and after a rule approver's rejection;
  - the squash-only seed passes in the test sandbox, which now refuses an incomplete rule as
    GitHub does.
- **Not built yet:**
  - **the AB# check:** the work-item-linking seed waits for it and for the target's check
    setting;
  - **bypass behaviour:** needs a second sandbox account;
  - **signatures by settings:** in the maps;
  - **a scenario for rules no case can show yet** (for example resolved threads only);
  - **the Scenario Agent's prompt** still describes scenarios without `when`; a version 2 with
    an eval run comes with the next scenario change.
- **Known flake, not from this change:**
  `test_provider_resolution_workflow::test_a_hard_stop_not_accepted_waits_for_a_decision`
  can read the run's status row before the status activity commits it.
- **Replay:** history sets `2026-12-11-rule-approval` and `2026-12-11-rule-revalidation`.
