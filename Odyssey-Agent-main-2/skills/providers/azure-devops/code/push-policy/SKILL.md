---
entity: code.push-policy
provider: azure-devops
domain: code
parent: code.repo
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: 0-50 push policies"
unreadable_policy: checklist
canonical: push_policy
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# ADO numbers policy configurations per project; one record per scope entry of a policy.
ids:
  scope: $.call.project
  source_id: $.id
---
# Push policies (Azure DevOps)

## What exists
Push policies restrict what a push may contain, whatever the branch: maximum file size, path
length, reserved or blocked file names, commit author email patterns, and secrets. They are
policy configurations like branch policies; `ado.policy.list_configurations` lists both, and
this skill keeps the push policy types.

- **Scope:** a repository, or the whole project (`repositoryId: null`). Push policies name no
  branch. Each scope entry is one record.
- In GitHub they become push rulesets, which need GitHub Enterprise.
- **Project wiki repositories:** recorded with lowering `gap`, as for branch policies.

## How to extract
1. Call `ado.policy.list_configurations(project)`, `ado.git.list_repos(project)` and
   `ado.wiki.list_wikis(project)` once per project.
2. Keep the policies whose type is a push policy type.
3. Map each scope entry with `mappings/ado__canonical/push-policy.map.yaml`.

## Gotchas
- The push policy types are ADO's built-in type ids, the same in every organization; a type
  this skill does not know is a branch policy for the repo-policy skill.
- File size limits may apply before or after compression; `max_file_size_uncompressed` keeps
  which.
- `isBlocking: false` is advisory; `isEnabled: false` is disabled. Keep all of them.

## Output contract
`records`: one canonical `push_policy` per scope entry of a push policy, matching `schema.json`.
Every value comes from a tool response.
