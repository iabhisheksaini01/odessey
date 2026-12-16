---
entity: identity.team
provider: github
domain: identity
version: 0.4.0
tools: tools.yaml
# ADO groups become teams, their memberships team members, and compiled grants team roles on
# repositories (doc 10, 8.4 and 9.1; ADR-054, ADR-055).
carries: [group, membership, access_grant]
similarity:
  identity_key: [slug]
  ignore_fields: [id]
  normalize:
    - sort: members[*].login
    - sort: repos[*].name
  equivalent_when: ["the name differs only in case, with the same members and repositories"]
  equivalent:
    - { kind: case_insensitive, path: name }
# Doc 10, 9.2's options when a team of the slug exists and is not ours (ADR-056).
conflict_options:
  - { key: rename_ours, text: "Create our team as <slug>-ado; leave the existing one.", effect: create_renamed, default: true }
  - { key: merge_members, text: "Use the existing team and add our members and repository roles.", effect: update_existing }
  - { key: adopt_existing, text: "Use the existing team as it is.", effect: reuse }
# Doc 10, 10.1's levels (ADR-057): the team at L2, its repository roles at L4.
operations:
  level: 2
  tools:
    create: github.teams.put
    update: github.teams.put
    delete: github.teams.delete
    grant_repos: github.teams.grant_repos
  # A team this run created is deleted by a rollback, before cutover only (ADR-078).
  compensation: delete
  follow:
    - { kind: grant_repos, level: 4, when: repos }
  rename: { paths: [slug, name], suffix: -ado }
  references:
    - { path: parent, entity: identity.team, type: containment }
    - { path: "repos[*].name", entity: code.repo, applies_to: grant_repos }
---
# Teams (GitHub)

## What exists
A team belongs to one organization. It has a name, a slug made from the name, a privacy
(`closed`, visible to the organization, or `secret`), an optional parent team, members with a
team role (`maintainer` or `member`), and a role on each repository it is granted
(`read`, `triage`, `write`, `maintain`, `admin`, or a custom role).

## How to read
`github.teams.list` with the organization returns every team with its members and repositories.

## Gotchas
- Whoever creates a team through the API or the web joins it as a maintainer, so a team made by
  hand has at least its creator as a member.
- A child team's members inherit its parent's repository roles, and a bypass actor that is a
  team reaches its child teams' members too.
- The slug, not the name, is the key: renaming a team changes its slug.

## Output contract
No records. The snapshot (doc 10, 9.1) stores each team with its fingerprint for the reconciler.
