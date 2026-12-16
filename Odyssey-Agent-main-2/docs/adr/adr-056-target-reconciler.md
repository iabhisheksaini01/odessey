# ADR-056: Target-state reconciler

## Status
Accepted

## Context
Doc 10, 9.2 (`reconcile_entities`): the desired state is the canonical records through the
`canonical__github` maps. Both sides are normalized with the target skill's similarity and
fingerprinted, then each desired object is classified:

| Class | Rule | Default action |
|---|---|---|
| absent | not found by identity key | create |
| identical | fingerprints equal | skip |
| equivalent | not equal, but an equivalence holds | skip, with a note |
| drift | found, carries our managed marker, differs | reapply (or adopt) |
| conflict | found, not ours, differs | a human decides; never overwrite |

Doc 10 lists conflict options per entity type: team, repository, ruleset, custom property.

What existed:
- the snapshot and the similarity functions (ADR-055);
- `policy.map.yaml` (canonical policies to ruleset fragments) and nothing else on the GitHub
  side;
- equivalence and the managed marker written only as prose in the skills;
- decision answers that could not carry a reason.

The team chose (9.2 questions):
- teams named doc style by a map rule;
- doc 10's drift rule plus an `orphan` class;
- conflicts and drifts as decisions in this run, with safe defaults;
- repositories, teams, rulesets and the custom property in scope.

## Decision
- **Maps** (`canonical__github`):
  - `repository.map.yaml`: name, project, archived (a disabled repository) and default branch.
    A project wiki is a gap: it moves to the GitHub wiki (Track C);
  - `group.map.yaml`: the team's slug is `prefixed($.project, trim_suffix($.name, ' Team'))`.
    So `Payments Team` becomes `payments`, `Payments-Leads` becomes `payments-leads`, and
    `Contributors` becomes `payments-contributors`. The name is the slug;
  - `policy.map.yaml` gains 8.4's derived rules: `block_force_push` to `non_fast_forward`,
    `restrict_creation` to `creation` (emulated), `restrict_updates` to `update`. Each names its
    bypass teams through the `team_slugs` table. A person maps to null and is noted, because
    GitHub lets only teams bypass a ruleset.
- **DSL functions** (generic): `slug`, `trim_prefix`, `trim_suffix`, `prefixed`.
- **Fragments:** `TeamFragment`, `RepoFragment`, three branch rule types, and `bypass_teams` on
  ruleset fragments. `github_object(result, model)` validates any of them.
- **Desired state** (`engines/desired.py`, pure). Each object is shaped as its target skill's
  read returns it:
  - **Repository:** new and empty (GitHub Enterprise Importer imports only into an empty one),
    with the profile's project property (the property with `values_from: projects`);
  - **Team:** members are the identities settled to a login (`auto`); its repository roles come
    from 8.4's grants;
  - **Ruleset:** fragments with rules are grouped by repository, target, enforcement,
    conditions and bypass teams, and their rules merged (the stricter value wins). It is named
    `[urmp] <branches>`, with the rule types appended when it has bypass teams.
    `project_repositories` fragments become one ruleset per repository of the project;
  - **Custom property:** the foundation's desired definitions for the run's projects.

  What cannot be desired is noted with its source id, for example a path owner with no GitHub
  handle yet, or a work item check the profile does not set.
- **Similarity** gains machine-readable rules beside the prose:
  - `equivalent`: `superset` (the found list holds every desired value), `extra_keys` (the
    found mapping holds every desired key and value) and `case_insensitive`. Each relaxation
    that holds is applied, and the objects compared again;
  - `managed`: a path with `prefix` or `equals`. Rulesets use the name prefix `[urmp] `.
    Repositories and teams have no marker yet, so a found one that differs is a conflict.
- **Conflict options** are target skill data (`conflict_options`), with exactly one default.
  The default never needs a reason:

  | Skill | Options (default first) |
  |---|---|
  | `code.repo` | rename_ours, delete_existing (needs a reason), skip |
  | `identity.team` | rename_ours, merge_members, adopt_existing |
  | `code.ruleset` | keep_theirs_add_ours, replace, skip |
  | `governance.custom-property` | extend_values, use_other_name |

  Drift is always `reapply` (default) or `adopt`.
- **Classifier** (`engines/reconcile.py`, pure):
  - desired objects are keyed like the snapshot (the shared `keyed` function, duplicates `#2`);
  - each object is absent, identical, equivalent, drift or conflict;
  - a found object that is ours by its marker but matches nothing desired is an `orphan`,
    reported and never deleted;
  - the detail names what differs: a list by the items only on each side, a value by both
    values.

  The ruleset key gains `conditions.repository_property.include`, so two projects' org rulesets
  do not share a key. Bypass actors leave the ruleset fingerprint: they name teams by id, which
  a desired ruleset cannot know before the teams exist, so execution's read-back compares them.
- **Answers with reasons:**
  - `Decision.needs_reason` names the options that need a reason (never the default);
  - `AnswerDecision` and `HumanAnswer` carry an optional `reason`, and the gate refuses such a
    choice without one;
  - `urmp-control decide --reason` sends it.
- **Storage:** `control.reconcile_items` (migration 0017): one row per item with its class.
  A retry replaces the run's items; an answer adds choice, reason and principal to the item.
- **The workflow** (patched step `reconcile`, after the target snapshot):
  1. `reconcile_entities` builds the desired state and classifies it;
  2. each conflict and drift becomes decision `dec:reconcile:<hash>`, with the item's options,
     default and reasons;
  3. `record_reconcile` stores the answers.

  The story counts each class and names each ask, equivalent, orphan and the first notes.
  `DiscoveryResult.reconcile` holds the summary with the answers.

## Consequences
- **Verified with the full pack:**
  - on the rig's empty target everything is absent, and nothing asks a human;
  - on the planted recordings, doc 10's cases come out as the doc expects:
    - `identity.team:payments` is a conflict (1 member only on GitHub);
    - `code.repo:common-lib` is a conflict (not empty, other default branch, no properties);
    - `ado_project` is equivalent (superset, extra `Data`);
    - the planted `[urmp] main-protection` ruleset is an orphan;
    - every other desired object is absent.
  - `urmp_managed` also conflicts in the rig, because its recorded description was written by
    another profile. A live run with the profile that wrote it finds it identical;
  - deleting `common-lib` without a reason is refused; with one, the reason is stored.
- **Drift:** the planted ruleset is on a repository no ADO repository maps to, so it is an
  orphan, not a drift. Drift is tested where a desired ruleset matches ours by key.
- **Not built yet:**
  - **Markers for repositories and teams:** execution sets them (with the managed property and
    a team marker), so a rerun after execution sees drift, not conflict.
  - **GitHub's ruleset parameter defaults:** a created ruleset reads back with every parameter,
    so it would differ from the desired one until the skill normalizes those defaults (execution
    read-back).
  - **Bypass grants (8.4) on pull request rulesets, CODEOWNERS and repository settings:** not
    compared yet.
  - **Topology B:** the desired state is for the one target organization.
  - **Members and invitations** stay with 8.3's identity map.
- **Replay:** history set `2026-12-09-reconcile`.
