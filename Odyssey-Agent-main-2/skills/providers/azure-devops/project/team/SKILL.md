---
entity: project.team
provider: azure-devops
domain: project
parent: project.project
version: 0.2.0
extract_mode: deterministic
volume_hint: "per project: 1-50 teams"
unreadable_policy: checklist
canonical: team
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# Scoped by project id, which survives a project rename.
ids:
  scope: $.project_id
  source_id: $.id
---
# Teams (Azure DevOps)

## What exists
A team is a group of people inside one project, with its own backlog, boards, area paths and
iterations. Every project has at least one team, its default team. `ado.core.list_teams`
returns each team's id, name, description and project; `ado.core.get_project` says which team
is the project's default.

- In GitHub a team becomes a team under the project's parent team (topology A) or in the
  project's org (B, or own_org under C).
- A team is also a group: its members are read by the membership skill, not here.
- Team settings (working days, backlog levels, area paths, iterations) are the team-settings
  skill's.

## How to extract
1. Call `ado.core.list_teams(project)` once per project. It pages with `$top` and `$skip` until
   a short page.
2. Call `ado.core.get_project(project)` once per project, for its default team.
3. Call `ado.core.list_team_admins(project)` once per project, for each team's admins, named as
   their own user or group records are. A team admin becomes a maintainer of the GitHub team
   when the person is already an organization member (ADR-069).
4. Map each team with `mappings/ado__canonical/team.map.yaml`; a team whose id is the project's
   default team id is the default team.

## Gotchas
- The default team is named after the project when ADO creates the project, but it can be
  renamed. Never tell the default team by its name; use the project's default team id.
- Descriptions are free text from the source org; they reach a model only as quoted data.
- Team names are unique within a project, compared without regard to case.

## Output contract
`records`: one canonical `team` per team, matching `schema.json`. Every value comes from a tool
response.
