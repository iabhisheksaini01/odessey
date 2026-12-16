# ADR-077: Wikis, read for L8

## Status
Proposed

## Context
The source side is built; the GitHub side waits on the decisions under "Open" below.
Doc 10, 12.3 L8 moves each project's wiki. A project wiki keeps its pages as Markdown files in a
hidden Git repository; a code wiki publishes a folder of an ordinary repository, which GEI
already moves at L3. The seeded org has two project wikis (three pages each) and one code wiki
(three pages, one of them a folder page with no file of its own).

The knowledge domain had no canonical types, so both of its entity groups get theirs now
(ADR-008).

## Decision
- **Canonical types** `wiki` (project, name, kind project or code, the repository id behind it,
  a code wiki's folder) and `wiki_page` (project, wiki, path, order among siblings, file, has
  children). Page text is never a record: it is untrusted and moves only as files.
- **Tool** `ado.wiki.list_pages(project)`: every wiki's page tree in one read per wiki, with
  `includeContent=false`, flattened parents first; the root (`/`) is the wiki, not a page. A
  code wiki's folder page has no file (`git_item_path` None), observed live. The `wiki` scope
  area of the token check (ADR-075) covers it.
- **Skills** `azure-devops/knowledge.wiki` and `knowledge.wiki-page`, deterministic, per
  project; maps lower both natively. A wiki type ADO adds later has no rule and goes to the
  mapping queue. API coverage names `wiki` for `wiki/wikis` and `wiki_page` for `wiki/pages`;
  attachments stay a bulk group (they move as files).

## Consequences
- Discovery inventories every wiki and page of the org; the plan can count them, but nothing
  is written to the target until the GitHub side below is decided.
- One read per wiki, so a large wiki costs one call, not one per page.
- Page text never reaches a model or a record; the target side moves it as Git files.

## Open: the GitHub side
The user chose the GitHub wiki of a repository as the target. Two facts, checked on the live
target on 2026-12-13:
- A repository's wiki Git repository does not exist until someone creates the first page in
  the web UI (`<repo>.wiki.git` answers "Repository not found" with `has_wiki: true`). No API
  creates it. Each target repository therefore needs a human step before the platform can push:
  a blocking checklist item, and the L8 operation waits on it.
- GitHub Apps cannot push to a wiki; the push uses a user token with `repo` scope (the GEI token
  is one).

Decided with the user on 2026-12-13: the repository whose wiki receives a project wiki is a
decision per project, defaulting to the project's main repository. Still to decide: how links and
attachments are rewritten.
