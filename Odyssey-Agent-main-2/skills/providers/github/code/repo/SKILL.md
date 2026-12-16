---
entity: code.repo
provider: github
domain: code
version: 0.6.0
tools: tools.yaml
# ADO repositories become GitHub repositories (doc 10, 9.1; ADR-055).
carries: [repository]
similarity:
  identity_key: [name]
  # GitHub does not say whether a repository uses LFS; the plan pushes its objects (ADR-070).
  ignore_fields: [id, uses_lfs]
  equivalent_when: ["custom properties hold values the desired repository does not set"]
  equivalent:
    - { kind: extra_keys, path: custom_properties }
# Doc 10, 9.2's options when a repository of the name exists and is not ours (ADR-056).
conflict_options:
  - { key: rename_ours, text: "Import into a new repository named <name>-ado; leave the existing one.", effect: create_renamed, default: true }
  - { key: delete_existing, text: "Delete the existing repository, then import (needs a reason).", effect: replace, needs_reason: true }
  - { key: skip, text: "Do not migrate this repository.", effect: none }
# Doc 10, 12.3 (ADR-070): GitHub Enterprise Importer cannot read a repository disabled in ADO.
source_options:
  when: archived
  question: "is disabled in Azure DevOps, so GitHub Enterprise Importer cannot read it."
  options:
    - { key: metadata_only, text: "Create an archived repository whose README names the ADO repository; import no history.", sets: { placeholder: true }, default: true }
    - { key: enable_import, text: "Enable the ADO repository, import it, then disable it again (a write to the source; needs a reason).", sets: { enable_source: true }, needs_reason: true }
# Doc 10, 10.1's levels (ADR-057) and 12.3 L3 (ADR-070): the import at L3 with GitHub Enterprise
# Importer, then its LFS objects, default branch and property values; a repository whose source
# is disabled is archived at L6, after its rulesets, since GitHub refuses changes to an archived
# repository.
operations:
  level: 3
  tools:
    create: bulk.gei.migrate_repo
    create_placeholder: github.repos.create_placeholder
    update: github.repos.update
    delete: github.repos.delete
    push_lfs: bulk.lfs.push
    set_default_branch: github.repos.update
    set_properties: github.repos.set_properties
    archive: github.repos.update
    enable_source: ado.git.set_disabled
    disable_source: ado.git.set_disabled
  # A create is undone by deleting what it made, before cutover only (ADR-067).
  compensation: delete
  # A source the importer cannot read gets a placeholder instead (ADR-070).
  variants:
    - { when: placeholder, kind: create_placeholder }
  follow:
    - { kind: enable_source, level: 3, when: enable_source, before: true }
    - { kind: push_lfs, level: 3, when: uses_lfs, unless: placeholder }
    - { kind: set_default_branch, level: 3, when: default_branch, unless: placeholder }
    - { kind: set_properties, level: 3, when: custom_properties }
    - { kind: disable_source, level: 3, when: enable_source, after: [push_lfs] }
    - { kind: archive, level: 6, when: archived }
  rename: { paths: [name], suffix: -ado }
  references:
    - { path: "custom_properties.*", entity: governance.custom-property, applies_to: set_properties }
---
# Repositories (GitHub)

## What exists
A repository belongs to one organization. It has a name, a visibility (`public`, `private` or
`internal`), whether it is archived, a default branch, and the organization's custom property
values set on it.

## How to read
`github.repos.list` with the organization returns every repository with its custom property
values, and whether it is empty (has no branch).

## Gotchas
- GitHub Enterprise Importer imports only into an empty repository. A repository with a README
  or any commit cannot receive an import: that is a conflict, never a merge.
- `size` stays 0 for minutes after the first push, so emptiness comes from the branches.
- A repository name is unique in the organization regardless of case.

## Output contract
No records. The snapshot stores each repository with its fingerprint.
