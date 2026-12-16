---
entity: code.repo
provider: azure-devops
domain: code
version: 0.4.0
extract_mode: deterministic
volume_hint: "per project: 1-100 repositories"
# The extractor reads ado.git.list_repos in one response, which the gateway keeps inline up to
# 200 items or 64 KiB: about 90 repositories at ~700 bytes each. Past inline_max only the bulk
# snapshot reads them all; past agentic_max the agent's mode gives way to the extractor (ADR-044).
volume:
  probe:
    tool: ado.git.list_repos
    args: { project: $.project }
    count: $.items
  agentic_max: 25
  inline_max: 80
unreadable_policy: checklist
canonical: repository
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# Scoped by project id, which survives a project rename.
ids:
  scope: $.project_id
  source_id: $.id
---
# Git repositories (Azure DevOps)

## What exists
Each project has zero or more Git repositories. `ado.git.list_repos` returns all of them,
hidden ones included, with: id, name, project id and name, default branch, size, disabled and
maintenance flags, and clone and web URLs.

- **Project wiki repositories** are hidden Git repositories behind a project wiki. ADO creates
  branch policies on them by itself, so the repo-policy skill must include them.
- **Code wikis** publish a folder of an ordinary repository; the repository is still code.
- `ado.wiki.list_wikis` is ADO's own record of both: each wiki's type (`projectWiki` or
  `codeWiki`) and the id of the repository behind it.
- **Disabled repositories** are listed with `is_disabled: true`.
- An **empty repository** has no default branch.

## How to extract
1. Call `ado.git.list_repos(project)` once per project. Listing is enough for discovery. A
   project with more repositories than `volume.inline_max` is read by the bulk snapshot
   `bulk.code.repos.snapshot` instead, which writes the same items to the artifact store.
2. Call `ado.git.get_repository(project, repository)` only to refresh one repository.
3. Call `ado.wiki.list_wikis(project)` once per project.
4. Set `purpose` to `project_wiki` when a `projectWiki` names the repository's id, otherwise
   `code`. The mapping `mappings/ado__canonical/repo.map.yaml` does this deterministically.

## Gotchas
- ADO answers 404 to a GET on a disabled repository, the same as for a missing one, but still
  lists it. `get_repository` returns the listed record. Its refs cannot be read: `list_refs`
  fails with `UNREADABLE`, which becomes a checklist item. Someone decides whether to enable,
  archive or skip it.
- `is_in_maintenance: true` means ADO is running maintenance on the repository; migrating it
  should wait.
- `size` is the size ADO reports, in bytes. It is not the size of a clone.
- These tools cannot tell whether a repository is a fork or uses Git LFS. Do not infer
  `is_fork` or `uses_lfs` from names or sizes.
- Names are compared without regard to case.
- Never classify a repository by its name or branch names: any customer may use any name.

## Output contract
`records`: one canonical `repository` per repository, matching `schema.json`. Every value
comes from a tool response.
