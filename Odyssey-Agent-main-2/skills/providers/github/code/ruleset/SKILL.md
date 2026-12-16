---
entity: code.ruleset
provider: github
domain: code
version: 0.7.0
tools: tools.yaml
# Canonical policies lower to rulesets (doc 10, 8.4 and 9.1; ADR-054, ADR-055).
carries: [policy, push_policy]
# How the reconciler compares a desired ruleset with one that exists (doc 10, 9.1 and 9.2). A
# repository ruleset is keyed within its repository; an organization ruleset by the repositories
# it targets. Bypass actors name teams by id, which a desired ruleset cannot know before the
# teams exist, so they are compared at execution's read-back, not here (ADR-056).
similarity:
  identity_key: [repository, target, conditions.ref_name.include, conditions.repository_property.include]
  ignore_fields: [id, bypass_actors]
  normalize:
    - sort: rules[*].type
  equivalent_when: ["name differs but rules, conditions and bypass actors are equal"]
  managed_marker: "name starts with '[urmp] '"
  managed: { path: name, prefix: "[urmp] " }
# Doc 10, 9.2's options when a ruleset on the same branches exists and is not ours (ADR-056).
conflict_options:
  - { key: keep_theirs_add_ours, text: "Keep the existing ruleset and add ours under its own name.", effect: create, default: true }
  - { key: replace, text: "Replace the existing ruleset with ours.", effect: replace }
  - { key: skip, text: "Do not add ours.", effect: none }
# Doc 10, 10.1's levels (ADR-057): rulesets at L5, once the teams that bypass them exist.
operations:
  level: 5
  tools:
    create: github.rulesets.put
    update: github.rulesets.put
    delete: github.rulesets.delete
  # A create is undone by deleting what it made, before cutover only (ADR-067).
  compensation: delete
  references:
    - { path: repository, entity: code.repo }
    - { path: "bypass_actors[*].team", entity: identity.team }
# Parameters GitHub's REST API requires of these rule types (it answers 422 without them), each
# with the value that requires nothing. A lowering that sets a stricter value keeps it.
rule_parameters:
  pull_request:
    required_approving_review_count: 0
    dismiss_stale_reviews_on_push: false
    require_code_owner_review: false
    require_last_push_approval: false
    required_review_thread_resolution: false
  required_status_checks:
    strict_required_status_checks_policy: false
---
# Rulesets (GitHub)

## What exists
A ruleset is a named set of rules with an enforcement (active, evaluate, disabled), the refs or
repositories it targets, and bypass actors (repository roles, teams, GitHub Apps, deploy keys).

- **Levels:** a repository ruleset applies to one repository. An organization ruleset (GitHub
  Enterprise Cloud, or Team for some rule types) targets repositories by name pattern or by
  custom property, such as `ado_project`. An enterprise ruleset spans organizations.
- **Branch and tag rules:** `pull_request` (required approving review count, dismiss stale
  reviews on push, require code owner review, require approval of the most recent push, require
  conversation resolution, allowed merge methods), `required_status_checks`, `non_fast_forward`,
  `deletion`, `creation`, `update`, `required_linear_history`, `required_signatures`,
  `merge_queue`, `required_deployments`, `code_scanning`, `workflows`.
- **Metadata rules:** `commit_message_pattern`, `commit_author_email_pattern`,
  `committer_email_pattern`, `branch_name_pattern`, `tag_name_pattern`.
- **Push rules** (a push ruleset; private and internal repositories, organization level on
  Enterprise Cloud): `file_path_restriction` (glob patterns of paths a push may not add or
  change), `max_file_path_length`, `file_extension_restriction`, `max_file_size` (in MB).

## How a canonical policy lowers
- `required_approvals` → `pull_request.required_approving_review_count` (native).
- `resolve_threads_before_merge` → `pull_request.required_review_thread_resolution` (native).
- `allowed_merge_methods` → `pull_request.allowed_merge_methods` (native).
- `required_check` with a known producer → `required_status_checks` (native when the producer
  posts to GitHub, emulated when a bridge posts for it).
- `path_owners` → CODEOWNERS plus `require_code_owner_review` (native).
- Push policy `max_file_size_bytes` → `max_file_size` (native; GitHub's unit is MB).
- Push policy `max_path_length` → `max_file_path_length` (native).
- Push policy `blocked_paths` → `file_path_restriction` (native for globs).
- Push policy `author_email_patterns` → `commit_author_email_pattern` (native).

## Gotchas
- No rule blocks Windows reserved names (CON, PRN, AUX, NUL, COM1-9, LPT1-9) as such. Glob
  patterns in `file_path_restriction` can emulate them; names with trailing dots or spaces and
  some Unicode forms are not covered, so that lowering is emulated, not native.
- No rule enforces case-insensitive path uniqueness: an ADO case enforcement policy is a gap.
- A required status check that nothing posts blocks every pull request; lower it only with a
  producer.
- Push rules see the whole push, including history being pushed for the first time.
- A `pull_request` rule without all five of its review parameters, or a
  `required_status_checks` rule without `strict_required_status_checks_policy`, is refused
  with 422 even when only one of them matters; `rule_parameters` above fills the rest.

## How to read
`github.rulesets.list` with the organization returns its rulesets and each repository's own
(not inherited), with conditions, rules and bypass actors.

## Output contract
No records. The snapshot stores each ruleset with its fingerprint.
