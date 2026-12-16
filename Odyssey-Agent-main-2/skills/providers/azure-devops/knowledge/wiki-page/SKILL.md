---
entity: knowledge.wiki-page
provider: azure-devops
domain: knowledge
version: 0.1.0
extract_mode: deterministic
volume_hint: "per project: 0-500 pages across its wikis; one read per wiki"
unreadable_policy: checklist
canonical: wiki_page
schema: schema.json
tools: tools.yaml
extractor: extract.yaml
# A page is unique by its path within its wiki.
ids:
  scope: $.wiki_id
  source_id: $.path
checklist:
  - key: inventory
    when: unreadable
    question: >-
      The wiki pages API refused the run's credential, so the wikis' pages are not inventoried
      and the move cannot be checked page by page. A project administrator exports the page list
      and attaches it to the run before plan approval.
    choices: [exported, not_applicable]
    blocking: false
---
# Wiki pages (Azure DevOps)

## What exists
Each wiki's pages as a tree: a page's path (`/Runbooks/Deploy`), its order among its siblings,
whether it has sub-pages, and the file in the wiki's repository that holds it
(`/Runbooks/Deploy.md`). `ado.wiki.list_pages` reads every wiki of a project, one tree per wiki.

## How to extract
1. Call `ado.wiki.list_pages(project)` once per project.
2. Map each page with `mappings/ado__canonical/wiki-page.map.yaml`.

## Gotchas
- The tree is read without page text (`includeContent=false`): page text is untrusted and moves
  only as files, in the bulk job.
- The root page (`/`) is the wiki itself, not a page.
- A page's file name replaces spaces with `-` and escapes other characters; read the file path,
  never build it from the page path.

## Output contract
`records`: one canonical `wiki_page` per page, matching `schema.json`. Every value comes from a
tool response.
