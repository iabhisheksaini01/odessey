# ADR-057: Org DAG

## Status
Accepted

## Context
Doc 10, 10.1 (`build_org_dag`): the plan is one operation per desired entity action, ordered by
level (L0 to L11) and by edges:
- **reference:** an operation needs another's output;
- **containment:** a parent before its child;
- **level:** the level tag;
- **cross-repo:** submodules, templates, package consumers;
- **rule-derived:** DAG rules from the rule library;
- **decision:** a human's answer gates the operation.

Each level is sorted topologically. A cycle fails the plan with the cycle printed: it is a plan
bug, never resolved automatically.

What existed:
- 9.2's reconcile items with the humans' answers;
- the desired state, with teams flat (parent null);
- no notion of an operation beyond the manifests' tool calls (6.3, 7.1).

The team chose (10.1 questions):
- operations for what 9.2 reconciles, plus pending invitations;
- levels as target skill data;
- a project's teams nest under its default team;
- an operation that needs an object a human skipped is dropped, with a note.

## Decision
- **Team nesting:** `group.map.yaml` sets a project group's team parent to the project's team,
  `unless_equal(slug($.project), <slug>)`: the default team and org groups stay top level.
  GitHub gives a child team its parent's repository roles, so the desired state notes every role
  a child would inherit. No access widens silently. The seeded default teams hold no grants, so
  none is inherited.
- **Operations are target skill data** (`operations` in the front matter):

  | Skill | Object level | Follow-ups | Rename | References |
  |---|---|---|---|---|
  | `governance.custom-property` | L1 | | `-ado` | |
  | `identity.team` | L2 | `grant_repos` at L4 when `repos` | `-ado` | parent (containment), `repos[*].name` (for `grant_repos`) |
  | `identity.invitation` | L2 | | | |
  | `code.repo` | L3 | `set_properties` at L3 when `custom_properties` | `-ado` | `custom_properties.*` (for `set_properties`) |
  | `code.ruleset` | L5 | | | `repository`, `bypass_actors[*].team` |

  A follow-up never comes before its object, and a level is L0 to L11.
- **Answers become effects:** each conflict option carries an `effect`:
  - `create`, `create_renamed` (the skill's rename suffix on its name fields);
  - `replace` (delete, then create);
  - `update_existing`, `reuse`, or `none`.

  Absent creates; identical and equivalent reuse what exists; drift updates or reuses. A skip
  (`none`) or an unanswered conflict drops the object with why.
- **The DAG** (`engines/dag.py`, pure):
  - **Ids:** an operation's id is `make_operation_id` over the object's reconcile key and the
    kind, never over a name a rename changes, so edges stay valid;
  - **References are read once** from the desired item. A renamed object's new name is written
    into whatever names it. The first draft applied renames twice, and on the planted data it
    dropped every child of the renamed `payments` team;
  - **Each reference:**
    - an edge to the object's operation when there is one;
    - nothing when the object exists already;
    - otherwise the reference cannot be met:
      - a single-valued reference (a parent, a ruleset's repository) drops the operation;
      - a listed reference (`[*]`, `.*`) leaves out only that element, with a note. A team's
        `grant_repos` loses its grant on a project wiki, not all its grants;
      - a follow-up left with nothing to do is dropped.
  - **Dropping cascades:** an object's follow-ups go with it, and so does anything that needs it;
  - **Pending invitations** from the run's identity links are L2 operations;
  - **Order:** level first, then the edges, ties by entity, target and kind. An edge to a later
    level, or a cycle, fails the plan. The cycle is printed from its first object, for example
    `identity.team:a -> identity.team:b -> identity.team:a`.
- **Edge types used now:** reference and containment. The level is the operation's tag, and
  ordering across levels is the order itself, so no level edges are listed. A decision is the
  operation's `decision` field, the `dec:reconcile:<hash>` that settled it (one helper,
  `reconcile_decision_id`, shared with the workflow). Cross-repo and rule-derived edges need data
  not built yet (below).
- **Storage:**
  - the operations go to `{tenant}/{run_id}/plan/dag.jsonl.gz`;
  - `control.plan_operations` (migration 0018) holds id, level, position, kind, entity, target
    and the operation;
  - a retry replaces both.
- **The workflow** (patched step `org-dag`, after the reconciler): `build_org_dag` reads the
  reconcile items and recomputes the desired state (pure, so the same). The story counts the
  operations per level and names each one dropped. `DiscoveryResult.org_dag` holds the summary.

## Consequences
- **Verified on the planted recordings** (full pack):
  - 85 operations, L1 to L5 in order;
  - `payments-ado` (L2) and `common-lib-ado` (L3) are created under their new names, and
    `payments-leads` nests under `payments-ado`;
  - only what a project wiki would need is dropped: 2 rulesets on wiki repositories (ADO's
    automatic wiki policies), and the wiki grant of 8 teams.
- **Not built yet:**
  - **Cross-repo edges:** submodules, templates and package consumers come with the `submodule`
    skill and the CI/CD domain.
  - **Rule-derived edges:** come with the rule library (Phase 11).
  - **Doc 10's other operations** (issue types, LFS, repository settings, CODEOWNERS, Track A
    and C, webhooks) come with their skills.
  - **Tools and arguments per operation:** bound by the dry run (10.2), which needs the GitHub
    write tools.
- **Replay:** history set `2026-12-09-dag`.
