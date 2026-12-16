---
entity: project.project
provider: azure-devops
domain: project
version: 0.1.0
extract_mode: deterministic
volume_hint: "one project per scope"
unreadable_policy: checklist
canonical: project
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A project is its own scope; its id survives a rename.
ids:
  scope: $.id
  source_id: $.id
---
# Projects (Azure DevOps)

## What exists
A project groups repositories, pipelines, boards, wikis, feeds and teams, and holds its own
groups and permissions. `ado.core.get_project` returns one project by name with: id, name,
description, state, visibility, the process it was created from, its version control and its
default team.

- **Process:** the work item process the project uses, by name. A name other than Agile, Scrum,
  CMMI or Basic is an inherited process the organization made; its definition is read by the
  work-tracking skills.
- **Visibility:** `private` or `public`. Public projects are visible to anyone on the internet.
- **Version control:** `Git` or `Tfvc`. TFVC history needs conversion before GEI (ADR-008).
- **Default team:** every project has one; it is read by the team skill.

## How to extract
1. Call `ado.core.get_project(project)` once per project in scope. Projects a human excluded in
   the topology decision are not in scope and are not read.
2. Map the project with `mappings/ado__canonical/project.map.yaml`.

## Gotchas
- Which services are on (Boards, Repos, Pipelines, Test Plans, Artifacts) is not in the public
  REST API. Leave `services` unset; do not infer it from what the project contains.
- The description is free text from the source org. It reaches a model only as quoted data.
- Names are compared without regard to case.
- Never classify a project by its name.

## Output contract
`records`: one canonical `project` per project, matching `schema.json`. Every value comes from
a tool response.
