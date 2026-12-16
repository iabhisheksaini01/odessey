---
entity: access.org-acl
provider: azure-devops
domain: access
version: 0.1.0
extract_mode: deterministic
volume_hint: "per organization: 2-20 entries on the namespace root"
unreadable_policy: checklist
canonical: access_control_entry
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
ids:
  scope: org
  source_id: $.ace_id
---
# Organization-wide Git permissions (Azure DevOps)

## What exists
Explicit entries on the Git repositories namespace's root token (`repoV2`). They apply to every
repository of the organization unless a project or repository entry overrides them.
Project Collection Administrators hold their access to every repository here, which is the
doc's "PCA is implicit admin" rule as an ordinary entry. `ado.security.list_git_root_acl`
returns each entry with its subject resolved to the user or group record that names it.

## How to extract
1. Call `ado.security.list_git_root_acl()` once per run.
2. Map each entry with `mappings/ado__canonical/org-acl.map.yaml`, as an entry on the
   organization.

## Gotchas
- A subject no record names (a service identity ADO cannot resolve) is left out by the tool.
- Project and repository entries are `access.acl`'s; the access engine applies org entries
  first, then project, repository and branch entries over them.

## Output contract
`records`: one canonical `access_control_entry` per root entry, resource kind `org`, matching
`schema.json`.
