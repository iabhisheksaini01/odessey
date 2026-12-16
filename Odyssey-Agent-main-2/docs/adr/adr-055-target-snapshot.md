# ADR-055: Target snapshot

## Status
Accepted

## Context
Doc 10, 9.1 (`snapshot_target`): never write blindly. Before the reconciler (9.2) classifies
each desired object (absent, identical, equivalent, drift, conflict), the run reads what already
exists in the target organization. The Target Supervisor reads the desired-state entity types
and calls the read tools. The result is stored as a snapshot artifact plus per-entity
fingerprints.

A fresh trial organization would make everything absent, which tests nothing, so the doc plants
four cases in the POC target first:
- a team `payments` made by hand with a different member (conflict);
- a repository `common-lib` with a README (conflict: GitHub Enterprise Importer imports only
  into an empty repository);
- a ruleset `[urmp] main-protection` on an empty repository, later edited by hand (drift);
- the custom property `ado_project` with an extra value `Data` (equivalent: a superset).

What existed:
- the GitHub reads of 6.3 and 8.3 (organization, baseline, one property, members, SAML);
- one target skill, `code.ruleset`, with no read tools.

The team chose (9.1 questions):
- the cases are planted by a seed script in the design repo, run by a person who owns the org;
- the snapshot reads the types the desired state uses: teams, repositories, rulesets, custom
  properties, members and invitations;
- the Target Supervisor picks, and its fallback reads everything;
- the snapshot goes to the artifact store and the fingerprints to Postgres.

## Decision
- **Seed script** `poc-seed/10-github-target-cases.sh` (design repo):
  - it uses the person's own `gh` login, needs `admin:org`, and stops unless that login owns
    the org;
  - running it again changes nothing;
  - `drift` makes the hand edit (1 to 2 required approvals) as a separate step;
  - it names no org and reads the org from `github.env`.
- **Read tools.** Each takes the organization alone and returns every object of one kind,
  making nested calls itself:
  - `github.teams.list`: each team with members (by team role) and repositories (with the
    team's role);
  - `github.repos.list`: visibility, archived, default branch, the custom property values the
    list carries, and `empty`, read from one branch page. GitHub's `size` stayed 0 for both
    planted repositories, the one with a README included;
  - `github.rulesets.list`: the org's rulesets and each repository's own
    (`includes_parents=false`), each read again for its rules. Rule parameters stay as GitHub
    returns them; the live org already returns a parameter newer than GitHub's ruleset docs;
  - `github.custom_properties.get_schema`: every definition in one call;
  - `github.orgs.list_invitations`: an address leaves the gateway only as the SHA-256 of its
    lowercase form.

  Doc 10's `list_values` is not a separate call; the repository list carries the values.
- **Target skills.** A target skill has `similarity` and no `extract_mode`; its new front matter
  field `carries` names the canonical types it lowers:

  | Skill | Read tool | Carries |
  |---|---|---|
  | `identity.team` | `github.teams.list` | group, membership, access_grant |
  | `identity.member` | `github.orgs.list_members` | identity |
  | `identity.invitation` | `github.orgs.list_invitations` | identity |
  | `code.repo` | `github.repos.list` | repository |
  | `code.ruleset` 0.2.0 | `github.rulesets.list` | policy, push_policy |
  | `governance.custom-property` | `github.custom_properties.get_schema` | repository |

  - A snapshot skill has exactly one read tool.
  - The ruleset key gains `repository`, so two repositories' rulesets on the same branches do
    not share a key.
  - The organization itself stays with the 6.3 foundation, which checks it every run.
- **Similarity** (`engines/similarity.py`, pure): reads the paths of a similarity spec (dotted
  names, `[*]`, `[n]`). It drops ignored fields, sorts lists by the named field, fills defaults,
  and gives the key (the identity fields, as JSON) and the fingerprint (the SHA-256 of the
  normalized object). The reconciler (9.2) compares with the same functions.
- **The Target Supervisor** (`target_supervisor@1`, fast model, no tools):
  - Candidates: every target skill of the target provider that carries a type, with the run's
    record count of each type. A candidate is required when any count is above zero.
  - It reads or skips each candidate, with a reason; the rule rejects skipping a required one.
  - It sees counts, never what the reads return. Fallback: read every candidate.
  - Its plan is saved once per run; its schema is exported as `target.read_plan`.
- **Activities:**
  - `plan_target_reads` counts the run's records by type and asks the Target Supervisor;
  - `snapshot_target` reads each picked skill's tool as `service:target-snapshot`. It follows
    an artifact handle when the gateway offloaded a list past its inline limits (200 items or
    64 KB), and fails on a refusal, because an organization that could not be read is not an
    empty one. Each object becomes a line `{skill, entity, key, fingerprint, item}` of
    `{tenant}/{run_id}/target/snapshot.jsonl.gz`. Objects that share a key get `#2`, `#3`.
- **Fingerprints:** `control.target_fingerprints` (migration 0016): entity, key, fingerprint,
  and the object's line in the artifact. A retry replaces the run's rows in one transaction.
- **The workflow** (patched step `target-snapshot`, after effective access):
  - it runs when the plan has any domain;
  - the story names who picked the reads, each pick with its reason, and the counts found;
  - `DiscoveryResult.target_snapshot` holds the counts, the skipped picks and the artifact.
- **Recorder:** `scripts/record_github_fixtures.py --record-skill` records a target skill's
  cases by running the real tool live, GET only, through the gateway's own client and App
  token. Changes to the scrubbing:
  - each person's login and id get `contoso-user-N` and `2000000+N` everywhere, in URLs too,
    and the leak check covers the real values;
  - an App's bot account is kept;
  - the org's free text is replaced only in the org object. The first recording renamed the
    planted ruleset `Contoso Target`.
- **Test rig:** the fake GitHub target answers the snapshot reads as an empty org, or with
  `planted=True` serves the target skills' recordings. The scripted Target Supervisor reads the
  required candidates and skips the rest.

## Consequences
- **Verified with the full pack:**
  - on the rig's empty target, every candidate is read and the snapshot holds the one member;
  - on the planted recordings, it holds 2 repositories (`common-lib` not empty,
    `urmp-drift-test` empty), the `payments` team with its creator as maintainer, the planted
    ruleset, the 3 property definitions with `Data`, and 1 member.

  Each fingerprint row matches its artifact line.
- **Classification is 9.2:** the snapshot stores what exists; absent, identical, equivalent,
  drift and conflict come with the desired state.
- **Drift needs a baseline:** after the platform's ruleset is recorded, the seed script's
  `drift` step edits it, and 9.2 compares the edit with the platform's last known fingerprint.
- **Not built yet:**
  - **Doc 10's other reads** (issue types, projects, org hooks, app installations) come with
    their domains. The trial org answers 403 for issue types.
  - **Outside collaborators and team invitations** are not read.
- **Replay:** history set `2026-12-09-snapshot`.
- **The live run** reads the planted org through the gateway, about one call per team, repository
  and ruleset, on the GitHub read budget.
