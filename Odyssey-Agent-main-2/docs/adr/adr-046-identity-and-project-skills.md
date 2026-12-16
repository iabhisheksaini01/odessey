# ADR-046: Identity and project skills, live fixture recording

## Status
Accepted

## Context
After 7.2 (ADR-045) the plan could order every domain, but only `code.repo` had a skill. The POC
must discover the 16 entity types the seeded org holds (`scripts/golden_coverage.yaml`). The
team chose to add them in four batches, one skill per entity as for `code.repo`:
deterministic extractors with eval sets, secrets recorded by name only, and work items read
through Analytics as a bulk snapshot. Batch 1 is identity and project: users, groups, teams and
projects.

## Decision
- **One skill per entity**, each with `SKILL.md`, `tools.yaml`, `extract.yaml`, a mapping,
  `schema.json`, recorded fixtures and an eval set. Each skill is limited to the MCP read tools
  its `tools.yaml` lists:

  | Skill | MCP read tool | Reads |
  |---|---|---|
  | `project.project` | `ado.core.get_project` | the project with its capabilities |
  | `project.team` | `ado.core.list_teams` | teams, paged by `$top` and `$skip` |
  | `identity.group` | `ado.graph.list_groups` | project, Graph scope descriptor, groups |
  | `identity.user` | `ado.graph.list_users` | Entra and Microsoft account users |

  `project.team` also reads `get_project`, for the project's default team.
- **Projects are per scope:** one record per project in the run's scopes, so projects the
  topology decision excluded are never inventoried.
- **Project process and services:** the process template comes from the project's
  capabilities. Which services are on is not in the public REST API, so `Project.services` is
  optional. Canonical `project` goes to 2.0.0, because a reader can no longer count on the field.
- **Default team by id:** the default team is the team whose id is the project's default team
  id, found through an extractor table and a join. It is never found by name: the default team
  can be renamed.
- **Groups:** every group in the project's scope, team groups included.
  - `well_known` is set from ADO's built-in group names, which are product constants, and
    only for ADO-held groups (origin `vsts`).
  - Origin `vsts` maps to `platform`, and `aad` to `directory`.
- **Users are org-level:** an extractor may now have no inputs. Such a skill runs once per run,
  with an empty scope.
  - Graph's `metaType` gives member or guest. When Graph leaves it out (two of the seeded org's
    six users), the entitlements API does not say either. The new identity kind `unknown` keeps
    that visible for a human, instead of a guess.
  - Canonical `identity` goes to 1.1.0.
- **One object, one row:** an extractor call's `rows` may be `$`, the whole response, so a read
  of one object (one project) maps as one row.
- **Live fixture recording:** `scripts/record_ado_fixtures.py --record-skill <folder>` runs each
  fixture case's real gateway tool against the live org, GET only, with the production
  `PatSource`.
  - It captures every request in order, so chained reads record as they run.
  - Each case's `responses` names the captured exchanges in order; a count that differs is
    reported.
  - All responses of a skill go through one scrubber, and nothing is written if a sensitive
    string survives.
  - It reads only the skill's `fixtures/cases.yaml`, because a skill without recordings does
    not load in the pack.
- **Scrubber fixes:**
  - Graph's `directoryAlias` (a person's mailbox alias, a guest's home address) is aliased as
    `contoso-user-N`.
  - Emails are replaced before names. An alias is often an email's local part, and replacing
    it inside the address would leave the rest of the real address.
  - A test covers each fix. One recording that held real aliases was deleted before any commit.
- **Recorded responses are found by host, path and parameters** in the eval replay. One path can
  hold several recordings: each project's Graph groups differ only in `scopeDescriptor`. A path
  with one recording still answers whatever its parameters.

## Consequences
- **Verified on the seeded org:**
  - In tests: the full pack runs as one workflow, identity (order 1), project (2), then code
    (3), and stores the 61 records the eval files hold: 6 users, 34 groups, 3 projects,
    8 teams and 10 repositories. The production control worker runs the same flow.
  - Live on 2026-12-07 with Gemini: the Org Supervisor ordered the three domains by the
    catalog and proposed no skips. The counts matched the golden inventory: groups 12, 13 and
    9, and teams 3, 3 and 2.
- **Workflow-mechanics tests stay on one skill.** Decision rounds, retries, aborts and kills run
  on a pack whose only source skill is `code.repo` (`REPO_PACK`, or a copy on disk for a worker
  that loads its pack from a path). With every skill, the test gateway's denied project makes
  each project-scoped skill fail there. The coverage tests run the whole pack.
- **Coverage:** `scripts/skills_coverage.py` counts an entity only when its source and target
  sides both exist. The source side now covers 5 of the 16 golden entities; the GitHub side
  comes with the target skills.
- **Not done:** identity memberships, entitlements (access levels) and service accounts. They are
  catalog entities that still have no skill.
