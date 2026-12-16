# ADR-072: Protection at L5: rulesets, bypass modes and deferred checks

## Status
Proposed

## Context
Built while the user was away; each choice below is the recommended default, open to review.

Doc 10, 12.3 (L5) compiles each branch's ADO policies into a ruleset, with bypass teams, and
keeps CI checks out until the pipeline rewire, since a required check nothing reports to GitHub
blocks every pull request. What existed:
- rulesets per repository and branch, and organization rulesets targeting repositories by the
  project property (10.3, ADR-059), with the parameters GitHub requires (11.4, ADR-066);
- bypass teams from a policy's own bypass list, always with `bypass_mode: always`;
- ADO's bypass permissions per repository and branch as `bypass_grant` records (8.4, ADR-054),
  never carried into a ruleset (noted as not built in ADR-056).

## Decision
- **Bypass grants become bypass actors:** a team ADO lets bypass the policies of a repository,
  or of a branch a ruleset targets, bypasses that ruleset. "Bypass policies when completing pull
  requests" is `bypass_mode: pull_request`; "bypass policies when pushing" is `always`. A team
  with both is `always`, the wider. A person cannot bypass a GitHub ruleset, so a person is
  noted. A branch grant reaches only a ruleset whose `ref_name.include` names that branch.
- **`RulesetState.pull_request_bypass`:** the bypass teams that bypass only on merge. The write
  sends each team's mode; the read-back gives it back, so the same ruleset is found unchanged.
- **Required checks wait for the pipeline rewire:** profile `plan.status_checks` (settings
  6.11.0), `defer` by default. Deferred, a ruleset leaves out `required_status_checks` and the
  desired state notes each check by name for the rewire to add; a ruleset of checks alone is not
  made. `enforce` keeps them. The rule sandbox always enforces, since the rule it tests may be a
  check.

## Consequences
- A plan sealed before this change has ruleset arguments without `pull_request_bypass`; their
  hash differs from what the gateway now computes, so executing such a plan's rulesets is
  refused (`MANIFEST_MISMATCH`). Re-plan before executing rulesets.
- Doc 10's separate `[urmp] main-ci-checks` ruleset in `evaluate` mode is not made: deferring
  leaves the checks out entirely until the rewire, which is Track B.
- **Verified:** bypass modes from grants, always winning, a person noted, a branch grant only on
  its branch; deferred checks noted and left out; the write and read-back of the mode; an
  execution of teams, repositories and rulesets with no check and bypass teams by id.
