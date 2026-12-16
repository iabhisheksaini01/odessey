---
entity: knowledge.wiki
provider: azure-devops
domain: knowledge
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: one project wiki, 0-5 code wikis; one read"
unreadable_policy: checklist
canonical: wiki
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A wiki is unique by its id within its project.
ids:
  scope: $.project_id
  source_id: $.id
checklist:
  - key: inventory
    when: unreadable
    question: >-
      The wiki API refused the run's credential, so the project's wikis are not inventoried and
      will not move. A project administrator lists them under Overview > Wiki and attaches the
      list to the run before plan approval.
    choices: [exported, not_applicable]
    blocking: false
---
# Wikis (Azure DevOps)

## What exists
A project wiki keeps its pages as Markdown files in a hidden Git repository of its own. A code
wiki publishes a folder of an ordinary repository. `ado.wiki.list_wikis` returns each wiki of a
project with its type, name and the id of the repository behind it.

- **Project wiki** (`projectWiki`): moves at L8 (ADR-077).
- **Code wiki** (`codeWiki`): its pages are files of a repository that moves at L3, so they move
  with it; the record says which folder.

## How to extract
1. Call `ado.wiki.list_wikis(project)` once per project.
2. Map each wiki with `mappings/ado__canonical/wiki.map.yaml`.

## Gotchas
- A project wiki's repository is hidden from the repository list but has policies of its own
  (the auto-created ones); the plan leaves them out.
- A wiki type ADO adds later has no rule: it goes to the mapping queue.

## Output contract
`records`: one canonical `wiki` per wiki, matching `schema.json`. Every value comes from a tool
response.
