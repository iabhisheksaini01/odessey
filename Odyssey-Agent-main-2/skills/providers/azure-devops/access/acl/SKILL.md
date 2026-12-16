---
entity: access.acl
provider: azure-devops
domain: access
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: 10-500 Git permission entries"
unreadable_policy: checklist
canonical: access_control_entry
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# An entry is one subject at one token; ace_id stands for the pair.
ids:
  scope: $.call.project
  source_id: $.ace_id
---
# Git permissions (Azure DevOps)

## What exists
Who may do what in a project's Git repositories: read, contribute, create branches and tags,
force push, bypass policies, manage permissions, and the namespace's other actions. ADO keeps
them as access control lists in the Git repositories security namespace, one list per token:
- `repoV2/<project>`: every repository of the project;
- `repoV2/<project>/<repository>`: one repository;
- `repoV2/<project>/<repository>/refs/heads/<branch>`: one branch, its name hex-encoded.

`ado.security.list_git_acls` returns each explicit entry at its token, already decoded: level,
repository id, branch, the subject's key, and the allowed and denied actions by name.
`ado.security.list_git_acl_subjects` resolves each subject key to the user or group record its
own skill extracts.

- **Explicit only:** an entry is recorded where it is set. What a person can do in the end
  (inheritance, group nesting, deny over allow) is the access engine's effective access, not
  this skill's.
- **Direct grants:** an entry whose subject is a user, not a group, grants that person directly;
  the user's record says whether they are a guest.

## How to extract
1. Call `ado.security.list_git_acls(project)`, `ado.security.list_git_acl_subjects(project)` and
   `ado.git.list_repos(project)` once per project.
2. Map each entry with `mappings/ado__canonical/acl.map.yaml`: the resource from its level, the
   subject from the subjects, the actions to canonical permissions.

## Gotchas
- A deny wins over an allow in ADO; both are kept as set, neither is resolved here.
- Build service identities are subjects too; no skill extracts them yet, so their entries name a
  record in scope `service`. An identity ADO cannot resolve any more is in scope `unresolved`.
- Groups outside every project (Project Collection Administrators and the like) are in scope
  `org`; the governance skills will read them.
- ADO keeps a deleted repository's ACL while the repository is in the recycle bin.
  `ado.security.list_git_acls` marks such entries `deleted_repository`, and they are left out:
  a deleted repository is not migrated. Restore the repository first to migrate it.
- The permission names are the namespace's own; the mapping lists them all, and a test fails
  when the recorded namespace has an action the mapping does not name.

## Output contract
`records`: one canonical `access_control_entry` per explicit entry, matching `schema.json`. Every
value comes from a tool response.
