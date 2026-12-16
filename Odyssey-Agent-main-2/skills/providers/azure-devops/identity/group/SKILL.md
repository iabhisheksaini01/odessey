---
entity: identity.group
provider: azure-devops
domain: identity
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: 8-50 groups"
unreadable_policy: checklist
canonical: group
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# Scoped by project id; a group's origin id survives a rename.
ids:
  scope: $.project_id
  source_id: $.origin_id
---
# Groups (Azure DevOps)

## What exists
Each project has its own security groups. `ado.graph.list_groups` returns every group in the
project's scope with its name, `[project]\group` principal name, description, origin and origin
id. Members are the membership skill's, not this one's.

- **Built-in groups** ADO creates in every project: Project Administrators, Build
  Administrators, Contributors, Readers, Project Valid Users, and service groups such as
  Endpoint Administrators, Endpoint Creators and Release Administrators.
- **Team groups:** each team is also a group, named after the team.
- **Custom groups** the organization made, such as a leads group.
- **Origin:** `vsts` for a group ADO holds, `aad` for an Entra group added to the project.

## How to extract
1. Call `ado.graph.list_groups(project)` once per project. It reads the project's id, the
   project's Graph scope descriptor, then the groups in that scope.
2. Map each group with `mappings/ado__canonical/group.map.yaml`. A built-in group is marked
   `well_known` by its ADO name; an Entra group has origin `directory`.

## Gotchas
- Team groups are listed here and teams by the team skill; both are kept. The GitHub plan
  merges a team with its team group.
- Built-in group names are ADO product constants, so `well_known` keys on them. Every other
  group is classified by its origin only, never by its name.
- Org-level groups (Project Collection Administrators and the like) are not in a project's scope;
  the governance skills read them.
- Descriptions are free text from the source org; they reach a model only as quoted data.

## Output contract
`records`: one canonical `group` per group, matching `schema.json`. Every value comes from a
tool response.
