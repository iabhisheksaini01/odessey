# ADR-069: Issue types, team maintainers and invitations with teams

## Status
Accepted

## Context
Doc 10, 12.3 (L1 and L2) lists the executors of the first two levels:
- **L1:** the organization baseline, the custom property schema, and six issue types (Epic,
  Feature, Story, Bug, Task, Incident).
- **L2:** parent and child teams, maintainers from ADO team admins, invitations by email with
  their team ids, and outside-collaborator decisions.

What existed:
- the baseline and property schema (6.3, ADR-043) and the property operations at L1;
- parent and child teams, created live in 12.2 (ADR-068);
- outside-collaborator decisions in identity resolution (8.3, ADR-053);
- canonical `team.admins`, never filled.

The team chose (12.3 questions):
- **Issue types** come from the source's processes, not a fixed six.
- **Maintainers:** discover team admins, and make them maintainers when they are already org
  members.
- **Invitations** carry their teams.
- **Live check:** everything but invitations.
- **Ownership** (found while building): read from the execution record.

## Decision
- **Team admins** (`ado.core.list_team_admins`, skill `project.team` 0.2.0):
  - ADO marks a team's admins on its member list (`isTeamAdmin`). The tool reads every team's
    members, then resolves only the admins, all teams' admins in one batched identity lookup.
    Each admin is named as its own user or group record is. Names and addresses stay in the tool;
    a service or unresolved identity is left out.
  - One person may administer several teams, so each row is keyed by team and identity for the
    extractor's principal table; the team map fills `admins`.
  - The tool lives in its own module, which depends on the core and identity modules without
    either depending on it.
- **Maintainers:**
  - An ADO team is backed by a group of its name in its project. The desired GitHub team of that
    group makes the team's admins maintainers, when they have a GitHub login.
  - An admin still to be invited is not added: adding someone to a team invites them, which only
    the invitation operation may do. After accepting, the next plan makes them maintainer.
- **Invitations with teams:**
  - The desired state gives each person still to be invited the teams their groups become.
  - The invitation carries them (`InviteRequest.teams`), and GitHub adds the person on
    acceptance. The body names them `ref://team/<slug>`; the send looks up their ids (ADR-067).
  - The invitation skill declares `teams[*]` a reference to `identity.team`. So the invitation
    waits for its teams, names a renamed team by its new name, and drops a team the plan does not
    create.
  - A team id lookup is shared by rulesets and invitations (`teams.team_ids`).
- **Issue types:**
  - Work tracking becomes a built domain (ADR-008), with eleven canonical types: process,
    work_item_type (with its states and category), behavior, work_item_field, picklist,
    work_item_rule, query, tag, work_item_template, board, delivery_plan. Each API group names
    its types, and none holds provider free text.
  - Source skill `work-tracking.work-item-type`, tool `ado.wit.list_work_item_types`. It reads
    the project's process id, the project's type categories and the process's types with their
    states. The process API answers in 17 KB per project, where the project API always sends
    every form layout (760 KB). ADO's hidden internal types are not listed; Test Plans' types are
    marked `test`.
  - Target skill `work-tracking.issue-type` with tools `github.issue_types.list`, `.get` and
    `.put`. The put creates by name, or sets color and enabled; it never sets a description.
  - A type is matched by name and its color is not compared, so the types GitHub gives every
    organization (Task, Bug, Feature) are kept as they are. A disabled one is a conflict: enable
    it (the default) or leave it.
  - Map `canonical__github/issue-type.map.yaml`:
    - a standard, enabled type becomes an issue type with the nearest GitHub color;
    - hidden, test and disabled types stay in ADO, with a note.
    The palette is the map's data. The new DSL function `nearest_color` compares hue, because
    RGB distance named ADO's orange Epic yellow.
  - GitHub refuses an issue type named Issue with 422 and no error detail (live, below); its
    documentation states no name rule. On GitHub an issue with no type is an issue, so ADO's
    Issue type (Basic, Agile and CMMI) is kept with a note, matched in any case. Its work items
    become plain GitHub issues with no type and no label (team choice).
  - Desired state: one issue type per name across projects; the first project's color holds.
  - The org limit is 25 issue types: GitHub refuses one more with 422, and the operation waits
    for a human (ADR-068).
- **Objects the platform created are its own:**
  - A re-plan after a partial execution found the teams 12.2 created with their repository roles
    still pending. They differed, bore no marker, and so were conflicts whose default renames.
  - Now every succeeded create of the tenant, joined to its planned operation, names an object
    the platform made (`PostgresExecutionStore.created`). The reconciler keys those objects as it
    keys the snapshot.
  - A difference on such an object is drift, reapplied by default. One nothing desired matches is
    an orphan, reported and never deleted.
  - An object created under the renamed name of a desired object (a conflict's `-ado` copy) is
    that object's, not an orphan.
  - Before comparing, references to such a renamed copy are written with its new name, as the
    DAG writes them before a write. Without that, a child team created under `payments-ado`
    showed drift against a desired parent `payments`. The reference helpers (`values`,
    `renamed`) moved to `engines/references.py`, shared by the DAG and the reconciler.
- A dependency in another entity is settled from the execution record. An invitation that waits
  on a team the operator skipped stays pending while only teams run, and is skipped with the
  reason when invitations run.
- The App needs the organization permission "Issue types: read and write".

## Consequences
- **Verified:**
  - the team-admin tool pages, looks up only admins and returns nothing personal;
  - a linked admin maintains the team, and an admin still to be invited is not added;
  - an invitation names its teams, waits for them, sends their ids, and is not sent while a team
    is missing;
  - the work-item-type tool's categories and states;
  - the issue type tools create, keep a default's description, and list by name; each dry run
    hashes the request the tool shows;
  - desired issue types are one per name, and kept types are noted;
  - a re-plan after a partial execution keeps the platform's teams as drift and plans no
    duplicate;
  - a child team, or a team's repository grant, that names an object renamed earlier compares
    identical;
  - an invitation that waits on a skipped team is skipped when invitations run;
  - live, executing issue types and teams (no invitations): Epic, Incident and User Story
    created; Task, Bug and Feature were GitHub's and kept; Issue refused with 422 and waited for a
    human. No team write was due: every team existed, and its drift is the repository grants at
    L3. The re-plan showed no reference drift and sealed the earlier plan's 47 writes unchanged.
- **Open:** issue type names are deduplicated case-sensitively; whether GitHub treats `Bug` and
  `bug` as one name is not known.
- **Not built yet:**
  - the other work-tracking skills (processes, fields, boards, queries, delivery plans) for
    Track C;
  - removing an issue type;
  - descriptions on issue types (provider free text is not carried).
