---
entity: identity.membership
provider: azure-devops
domain: identity
version: 0.1.0
extract_mode: deterministic
volume_hint: "per organization: 50-5000 memberships; one read per group"
unreadable_policy: checklist
canonical: membership
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# One membership per group and member; the key is a hash of the pair.
ids:
  scope: $.group_scope
  source_id: $.key
---
# Group memberships (Azure DevOps)

## What exists
Who is directly in which group. `ado.graph.list_group_memberships` reads every group of the
organization (project groups, team groups, and organization groups such as Project Collection
Administrators) with its direct members. Each group and member is named as the record its own
skill extracts: a user by identity provider and origin id (`identity.user`), a group by project
id and origin id (`identity.group`), or `org` for an organization group.

- **Nested groups** are members too. The access engine expands them transitively (doc 10, 8.4);
  this skill records only direct membership.
- **Service identities** (build services and the like) are not listed: no skill extracts them
  as identities.

## How to extract
1. Call `ado.graph.list_group_memberships()` once per run. Memberships are org-level.
2. Map each membership with `mappings/ado__canonical/membership.map.yaml`.

## Gotchas
- An Entra group's members are only those ADO has materialized; ADO cannot list the rest.
- Project Collection Valid Users holds every project's valid users group: expanding it names
  everyone. It grants nothing by itself unless an entry names it.
- Memberships of a project the topology decision excluded are recorded too, as org-level
  identity data; nothing is planned for them.

## Output contract
`records`: one canonical `membership` per direct member, matching `schema.json`.
