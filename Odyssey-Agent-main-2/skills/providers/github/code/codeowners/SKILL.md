---
entity: code.codeowners
provider: github
domain: code
version: 0.1.0
tools: tools.yaml
# A repository's .github/CODEOWNERS, from ADO's path-scoped required reviewers (doc 10, 12.3 L4;
# ADR-071).
carries: [policy]
similarity:
  identity_key: [repository]
  # The platform's file starts with its header line.
  managed: { path: header, prefix: "# Generated from Azure DevOps required reviewers" }
# A CODEOWNERS someone else wrote is kept unless a human chooses ours.
conflict_options:
  - { key: leave_theirs, text: "Keep the existing CODEOWNERS.", effect: none, default: true }
  - { key: propose_ours, text: "Replace it with ours through a pull request the platform merges.", effect: update_existing }
operations:
  level: 4
  tools:
    create: github.codeowners.propose
    update: github.codeowners.propose
  references:
    - { path: repository, entity: code.repo }
---
# CODEOWNERS (GitHub)

## What exists
A repository's `.github/CODEOWNERS` on its default branch: lines of a path pattern and its
owners (`@team` or `@login`). GitHub takes the last line that matches a path.

## How to read
`github.codeowners.list` with the organization reads each repository's `.github/CODEOWNERS` on
its default branch, line by line, without blank lines. The first line is its `header`.

## Gotchas
- The write goes through a pull request from the branch `urmp/codeowners`, merged with a squash;
  a repository whose protection refuses the merge fails the operation for a human.
- A CODEOWNERS in the root or in `docs/` is not read; GitHub reads `.github/` first.

## Output contract
No records. The snapshot stores each file with its fingerprint.
