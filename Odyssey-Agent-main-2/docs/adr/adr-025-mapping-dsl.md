# ADR-025: Mapping DSL, engine and the first maps

## Status
Accepted

## Context
Doc 10 (3.2) gives the mapping grammar (`id`, `match`, `when`, `emit`, `lowering`, `requires`,
`continue`, `tests`) and excerpts of two policy maps. Doc 10 (8.1) gives the engine algorithm.
The exit criteria for Phase 3 ask for mapping tests over all 17 policy configurations in the
seeded org.

The excerpts match on a cleaned-up shape (`kind: min_reviewers`, `$.value.count`) that no tool
returns. `ado.policy.list_configurations` returns ADO's own shape: a type id, ADO's setting names
and a list of scopes per policy. The excerpts also put `policy#project_wide` (a `continue` rule)
after `policy#min_reviewers`, which ends evaluation, so a project-wide minimum-reviewers policy
would never reach it.

The platform migrates organizations nobody has seen. Rules that only work for the seeded org,
or that guess from names, would break on the first customer.

## Decision
- **No organization data in the pack.** Rules key only on provider product constants (ADO's
  built-in policy type ids, the same in every organization) and API field names. They never name
  an org, project, repository, user or group, and never classify by name: a repository is a
  project wiki because ADO's wiki list says so (`ado.wiki.list_wikis`), not because of its name.
  Our own conventions (the custom property that holds a repository's source project, the
  work-item-link check name) come from the run context. Inline examples use placeholders. A test
  fails if any name recorded from a source org appears in `skills/`.
- **Inputs are tool output.** Source maps read the items of one gateway tool as it returns them.
  Turning ADO's shape into canonical meaning is the map's job, so all ADO knowledge is in YAML.
- **File shape.** A map file is a header and a rule list, not a bare list:
  `from` (a tool name, or `canonical`), `to` (`canonical` or `github`), `each` (one evaluation per
  element of a list, bound to a name), `join` (rows from run tables by key; `optional` for rows
  that may be absent), `signature` (the source signature for UNMAPPED), `rules`. Every input also
  carries `call` (the tool call's arguments) and `context` (the run context).
- **Grammar.** `match` keys are a field or a `$.` path (doc's `jsonpath`); `when` keys are run
  context paths such as `target.plan`. A predicate is a value (strict equality: `true` never
  equals `1`) or one of `eq`, `in`, `regex`, `exists`, plus `empty`, `contains` (a mapping
  operand matches part of a record) and `gt`. In `emit`, `requires` and `notes` a string is a
  `$.` path (typed value), a function call, an `x in $.list` test, a template with `$.` paths, or
  plain text. Expressions are parsed by a tokenizer into a fixed node set and checked at load;
  nothing is passed to `eval`. Functions: `lookup`, `first`, `any_of`, `bits`, `only`, `pluck`,
  `glob_to_codeowners`, `fnmatch_ref`, `mib`. The doc's `slug` and `team_for_group` come with the
  first rule that needs them. `notes` is a new key for information that is not a precondition.
- **Lowering.** The DSL adds `unmapped`: a known input with no deterministic rule yet, which goes
  to the Mapping Agent (doc 10, 8.2). `user_owned` is added with its first use.
- **Evaluation** (`apply_mapping_rules`). Rules run in order. A matching rule merges its emit
  (mappings deep, lists appended; two different values for one key fail). A rule without
  `continue` ends evaluation. The result's lowering is the worst of the matched rules (native,
  emulated, kept, gap, unmapped). No ending rule, or `unmapped`, gives UNMAPPED with the
  signature; a render error gives FAILED naming the rule. A key that renders to null is left out,
  so the output model's default or required-field error applies. There is one result per input
  (per `each` element), so nothing is dropped. Rules that set scope, ref and enforcement come
  first with `continue`; type rules end.
- **Outputs.** `canonical_entity` validates a source map's result as its catalog entity and adds
  id, source and lowering (doc 10, 8.1 step 5). `github_fragment` validates a target map's result
  as `urmp_contracts.targets.github.RulesetFragment`: one piece of desired GitHub state per
  canonical entity, in GitHub's REST field names. Phase 9 groups fragments into rulesets.
  `index_rows` builds join tables from tool output.
- **Canonical model.** Policy rule kinds cover every built-in ADO policy type: required checks
  get paths, producer ref, manual runs and expiry; new kinds `external_status`, `work_item_link`,
  `allowed_merge_methods`, `automatic_ai_review`, `proof_of_presence`; approvals keep all of
  ADO's vote options; path owners get a default of every path and a minimum approval count;
  enforcement may be `disabled`; a policy may target `~default_branch`. Push policies gain
  blocked paths, secret blocking and the uncompressed-size flag. `canonical.policy` goes to
  2.0.0: the schema check cannot prove a growing union additive, so ADR-010 asks for a major.
  `canonical.push_policy` goes to 1.1.0.
- **Maps.** `ado__canonical/repo.map.yaml`, `ado__canonical/policy.map.yaml` (a rule for each
  of the 18 policy types in ADO's catalog; the two repository-settings types are explicitly
  `unmapped`) and `canonical__github/policy.map.yaml`. Every rule has inline tests.
- **Gateway.** New read tool `ado.wiki.list_wikis` (knowledge domain). The fixture recorder
  keeps ADO's policy type ids (product constants) instead of remapping them, records the policy
  type catalog, and takes `--extra-project` to record more projects.
- **Code location.** `urmp_control.engines.mapping` (`dsl.py`, `functions.py`, `engine.py`), as
  doc 10's file structure says. A test keeps engines to pure imports.

## Consequences
- Every recorded policy configuration (17, across all recorded projects) maps without failure,
  validates as canonical, and either becomes a valid GitHub fragment or says why not, for the
  free, team and enterprise plans. Expectations are derived from each policy's own settings. A
  live test runs the same over the live org.
- Unknown policy types (extensions, new ADO types) become UNMAPPED with signature
  `ado.policy:<type id>`. A test fails if ADO's catalog has a type with no rule.
- ADO status checks are a gap on GitHub until someone names the replacing check. Reserved names
  and commit author email patterns go to the Mapping Agent. Advisory policies use GitHub's
  evaluate mode on Enterprise and are a gap elsewhere. Policies on project wiki repositories and
  deleted policies are recorded as gaps.
- **Not verified yet:** the setting names for the path length, file name and author email types
  (no recorded example; a wrong name fails validation instead of passing); how ADO's prefix scope
  and path filters compare with GitHub's fnmatch and CODEOWNERS patterns; every GitHub fragment
  shape, since nothing has been sent to GitHub (the GitHub toolbox does not exist yet); whether
  org rulesets need Enterprise (doc 10's assumption is kept).
- Phase 8 must build the run tables (`repositories`, `identities`, `pipelines`,
  `wikis_by_repository`, `github_handles`) and supply the context (`target.plan`,
  `target.project_property`, `target.work_item_check`); the settings for these do not exist yet.
  3.3 loads and validates the maps at startup.
