# ADR-054: Effective access compiled to GitHub

## Status
Accepted

## Context
Doc 10, 8.4 (`compute_effective_access`, then `compile_access`) computes what every identity can
do on every repository and branch in ADO, and compiles that into GitHub roles, bypass actors and
ruleset rules. The compile step is additive only, and nothing widens access silently.

What existed:
- `access.acl` entries per project, repository and branch (ADR-048);
- `identity.group`, project groups only;
- the identities of 8.3.

What did not exist:
- group memberships;
- the org-level entries, which the root token `repoV2` holds (Project Collection Administrators
  and the like).

The team chose (8.4 questions):
- memberships come from a new `identity.membership` skill;
- one GitHub team per ADO group;
- a widening is a decision in this run, not a plan item later;
- the output is an access matrix artifact plus derived grant and branch rule records.

## Decision
- **`identity.membership` 0.1.0** (org scope):
  - Tool `ado.graph.list_group_memberships` names members from the groups and users lists it
    already reads, and looks up only the subjects missing from them. It dedupes pairs and skips
    service identities and subjects of kind other.
  - The map joins group and member principals and produces one `membership` per pair (99 in
    the seeded org).
- **`access.org-acl` 0.1.0** (org scope):
  - Tool `ado.security.list_git_root_acl` reads token `repoV2` with `recurse=false`.
  - The root uses well-known SIDs, which a batch lookup does not match, so the tool asks the
    identities API one descriptor at a time.
  - Its entries are `access_control_entry` records on resource kind `org`, catalog entry
    `org-acl`.
- **The engine** (`engines/access.py`, pure):
  1. Expand memberships transitively.
  2. Apply entries level by level: org, project, repository, then branch. At each level,
     `state = (state ∪ allow) − deny`, so a deny wins within a level and a more specific level
     overrides an inherited one.
  3. Map each principal's state to a GitHub role:

     | ADO rights | GitHub role |
     |---|---|
     | `administer`, or every right GitHub admin adds: manage permissions, manage policies, delete, rename | admin |
     | manage permissions without the rest | admin, flagged `widens_to_admin` |
     | contribute or create branch | write |
     | read | read (flagged `loses_tag_creation` if it also creates tags) |

  4. Emit the rules:
     - **Every repository:** `block_force_push`, which bypasses whoever may force-push.
     - **`refs/heads/*`:** `restrict_creation` (emulated) when a principal that writes lacks
       create branch. Everyone holding create branch bypasses it.
     - **Deny-only groups:** a group whose entries only deny gets no grant, since it adds no
       access. The rules still check it, because a deny narrows its members, and it never
       bypasses a rule.
     - **A ref:** `restrict_updates` when a principal loses contribute on it. Those who keep it
       bypass.
     - **Bypass grants:** a pull request bypass becomes `pull_request`; policy exempt becomes
       `always`.
  5. Write the matrix: one row per identity and repository, with the effective rights, branch
     overrides, sources and target.
- **Why the role table differs from doc 10's.** Doc 10 maps "manage_permissions or administer"
  to a flagged admin. Modern ADO never grants the deprecated Administer bit. Its admin groups
  hold manage permissions, manage policies, delete and rename, so a literal reading flagged
  every Project Administrators group and the org admins. Only manage permissions without those
  rights widens: the doc's contractor case.
- **Why tags and pull request comments are not write.** Doc 10's write row needs contribute.
  ADO's default Readers group may comment on pull requests in every project, and a build
  identity may create tags. Counting either as write would have given push access to every
  project's Readers. A GitHub read role already comments on pull requests. Tag creation alone
  has no GitHub role, so it is flagged as lost.
- **Canonical changes:**
  - `policy` 3.0.0 adds `restrict_updates`, `restrict_creation` and `block_force_push`, each
    with sorted, unique `bypass` principals;
  - `access_grant` 1.2.0 adds `flags`: `direct_grant`, `guest`, `widens_to_admin`,
    `downgraded`, `loses_tag_creation`.
- **Derived records:**
  - entity sets have a new source, `derived` (migration 0015): no prompt, no model;
  - they are compiled under skill ref `azure-devops/access.compiler@1.0.0`, with one set per
    entity: `effective_access`, `access_grant`, `bypass_grant`, `policy`.
- **Artifacts:** the artifact store (`Artifacts`, `S3Artifacts`) gains `write_rows`, which
  writes gzipped JSON lines. The matrix goes to `{tenant}/{run_id}/access/matrix.jsonl.gz`;
  only its reference travels in Temporal.
- **The workflow** (patched step `effective-access`, after identity resolution):
  1. `compute_access` writes the matrix and returns a summary with each widening principal.
  2. Each widening becomes decision `dec:access:<hash of principal>`, with options `downgrade`
     and `accept_admin`. The default is `downgrade`.
  3. `record_access` stores the derived sets with the answers applied. A downgraded principal's
     widening grants become `maintain`, flagged `downgraded`.

  The story counts grants, flags and rules and names each widening. `DiscoveryResult.access`
  holds the summary. The step runs only when the plan has the access domain: without entries,
  every rule would claim nobody holds a right when nothing was read.
- **Recorder:** descriptor placeholders are a stable hash of the real descriptor
  (`<kind>.contoso-<sha256[:12]>`). Counter placeholders depended on the order a skill met
  descriptors, so two skills recorded one subject under different names, and the rig served
  colliding paths. Five skills were re-recorded: `identity/user`, `pat`, `commit-author`,
  `membership` and `org-acl`.
- **Test rig:** the full pack makes about 250 ADO reads. The rig's ADO budget is 1000. The
  production budget, 180 per 5-minute window, is unchanged.

## Consequences
- **Verified with the full pack on the seeded recordings:**
  - 6 identities on 10 repositories; 91 grants (21 flagged); 1 bypass grant;
  - one `block_force_push` rule per repository and one `restrict_updates` rule on Payments'
    `release/1.0`;
  - no `restrict_creation` rule. The seeded create branch deny is on Checkout-Contractors for
    `checkout-web`, but that group writes nowhere and the contractor holds no rights on
    `checkout-web`, so the deny narrows nothing. Doc 10's example assumes the contractors also
    write there. Before the write role fix, every project's Readers made 10 such rules;
  - the matrix has 41 rows;
  - one widening, the guest contractor's direct permission management on `cart-service`. The
    default answer downgrades it, and its grant is stored as `maintain`.
- **Not built yet:**
  - **Org-level group records:** Project Collection Administrators and the like have
    memberships and entries but no `group` record. Their names are missing from the story, and
    they get no team, until the governance skills read them.
  - **Team ids:** grants name ADO principals. The GitHub team names come with the desired
    state (9.2).
  - **Nested deny on GitHub:** a team's bypass reaches its child teams' members, so a denied
    group nested under a group that bypasses cannot be excluded. The engine does not detect
    this yet; the seeded org has no such case.
  - **Narrowing is flagged but not a decision:** a lost tag right is recorded on the grant and
    shown in the matrix; the plan shows it (Phase 10).
  - **Execution:** writing teams, grants and rulesets is L4 and L5.
- **Replay:** history set `2026-12-08-access`, with a new scenario, `access-accepted`, where a
  human accepts admin.
- **A live run makes more reads** (memberships and root entries), so it may park on the
  production ADO budget, as the run's story says when it does.
