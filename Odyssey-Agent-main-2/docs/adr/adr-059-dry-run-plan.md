# ADR-059: Dry run of every write

## Status
Accepted

## Context
Doc 10, 10.3 (`dry_run_plan`): every operation of the plan goes through the gateway with
`dry_run=true`. The result counts what would create, update, noop, conflict or be blocked, and
lists each blocked operation with why (doc 10's example: `legacy-billing`, whose source is
disabled).

What existed:
- the org DAG with waves (ADR-057, ADR-058), each operation holding its desired object;
- the gateway's dry-run path (doc 10, 2.1) and `WouldResult`, used so far only by the
  foundation (ADR-043);
- GitHub execute tools for the foundation only (the org baseline and custom properties).

The team chose (10.3 questions):
- **full tools, dry run used:** each write is a real execute tool with its read-back and its
  dry-run plan, not a dry-run-only stub;
- **preflight checks** for the repository import;
- **blocked, decided at approval** for a disabled source;
- **sealed, unapproved plan manifest.**

## Decision
- **New GitHub execute tools.** Each has a read-back with the same output model, a natural key,
  and a dry-run plan that reads the target and returns a `WouldResult`:

  | Tool | Read-back | Dry run |
  |---|---|---|
  | `github.teams.put` | `github.teams.get` | create, update (diff), noop |
  | `github.teams.grant_repos` | `github.teams.get_repos` | adds only what is missing |
  | `github.repos.import_from_ado` | `github.repos.get` | the importer's preflight |
  | `github.repos.delete` | `github.repos.get` | delete, or noop when gone |
  | `github.repos.set_properties` | `github.repos.get_properties` | update or noop |
  | `github.rulesets.put` | `github.rulesets.find` | create, update, noop |
  | `github.rulesets.delete` | `github.rulesets.find` | delete, or noop when gone |
  | `github.orgs.invite` | `github.orgs.find_invitation` | invite, or noop when pending |

  - A write that needs an object the plan creates earlier (a parent team, a bypass team, the
    team a grant is for) cannot find it yet. Its dry run carries that object as a pending
    precondition, not a failed one.
  - Writes add and never remove what they do not name: a team keeps members it has, and a
    repository keeps property values the plan does not set.
  - An invitation by address names the invitee by the address's SHA-256 in every output; the
    address is used only to send.
- **`WouldAction.DELETE`** (WouldResult 1.1.0): a delete sends a request, so it needs a
  `request_preview`, without a body hash.
- **The import's preflight** (`github.repos.import_from_ado`):
  - blocked when the ADO repository is disabled, or over the importer's 40 GiB limit;
  - a conflict when the target name is held (the importer only creates);
  - otherwise a create, previewed as the importer's GraphQL call.
  - The source facts (disabled, size) come from discovery's repository records and are passed
    as arguments, so this GitHub tool never reads ADO. Those records were read through the
    gateway under the source's scope.
  - **The import itself refuses** with `PRECONDITION_FAILED`: it runs as a data-plane bulk job
    with the importer's token (doc 10, Phase 12), which is not built yet. It refuses rather than
    pretend.
- **Skills name their tools:** `operations.tools` maps each operation kind (create, update,
  delete, invite, and each follow-up) to a tool. The pack check refuses a tool that is not
  granted as execute in the skill's `tools.yaml`. Execute grants and versions: repo 0.4.0,
  team 0.4.0, ruleset 0.5.0, custom-property 0.4.0, invitation 0.3.0.
- **Arguments** (`urmp_control/plan_args.py`): one builder per tool turns an operation's desired
  object into the tool's input model.
  - A ruleset's scope is its repository, or `org`; its bypass teams come from its bypass
    actors.
  - An import takes its source facts from the repository record named by the operation's
    sources.
  - An email invitation reads the address from the identity record; with none, it is blocked.
  - An object that does not fit the tool's contract is blocked with the fields at fault. It
    never reaches the gateway.
- **The dry run** (activity `dry_run_plan`, by `worker:plan` with role execute and
  `dry_run=true`):
  - operations are sent in plan order;
  - an operation waiting on one that is blocked or a conflict is blocked too, unsent, with
    which one;
  - a refusal from the gateway blocks the operation with the code; a retryable error retries
    the activity;
  - **replace:** a human's `delete_existing` deletes the old object first. The create that
    follows reads the name as held, so it is a create once that delete has run, with
    `target name free` as a pending precondition.
- **Plan manifest:**
  - every operation that would create, update or delete is sealed in a manifest of kind
    `plan` (Manifest 1.2.0, migration 0019): each operation id, tool and arguments hash;
  - it is saved unapproved. Approving its hash (10.4) is what lets the gateway run any of
    it, with the arguments it lists;
  - noop, conflict and blocked operations are kept beside it in
    `{tenant}/{run_id}/plan/dry_run.jsonl.gz`.
- **Output:** `DiscoveryResult.dry_run` holds the counts, the blocked operations and conflicts,
  and the manifest hash. The patched WF1 step `dry-run` runs after the waves.

## Consequences
- **Verified on the planted recordings** (full pack): 85 operations, 78 would create and 7 are
  blocked, with no conflicts left (each conflict was answered in 9.2).
  - **`legacy-billing`:** its import is blocked (the source is disabled). Its property values,
    its ruleset and four team grants that name it are blocked with it.
  - **Replace:** with `delete_existing` on `common-lib`, the delete would send and the import
    after it is a create.
- **Blocking is per operation:** a team's grants are one operation, so one blocked repository
  blocks all of that team's grants. The human sees which repository at approval.
- **Not built yet:**
  - **The manifest's other contents:** doc 10, 10.4 adds topology, decisions, pack and rule
    versions, and the plan diff on re-plan.
  - **The Plan Reviewer** (10.5) reads the blocked operations and the findings.
  - **Re-enabling a disabled source** is a source write that needs its own approval.
- **Replay:** history set `2026-12-09-dry-run`.
