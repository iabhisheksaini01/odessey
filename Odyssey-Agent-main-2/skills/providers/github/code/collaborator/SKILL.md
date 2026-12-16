---
entity: code.collaborator
provider: github
domain: code
version: 0.1.0
tools: tools.yaml
# A person's direct access to a repository (doc 10, 12.3 L4; ADR-071).
carries: [access_grant]
similarity:
  identity_key: [repository, login]
  # An invitation not yet accepted holds the same permission as an accepted one.
  ignore_fields: [pending]
# Nothing is raised or lowered silently: a person who has another permission on GitHub keeps it
# unless a human chooses ADO's.
conflict_options:
  - { key: keep_theirs, text: "Keep the permission the person has on GitHub; ADO's is not set.", effect: none, default: true }
  - { key: set_ours, text: "Set the permission ADO gives them.", effect: update_existing }
operations:
  level: 4
  tools:
    create: github.repos.add_collaborator
    update: github.repos.add_collaborator
  references:
    - { path: repository, entity: code.repo }
---
# Direct collaborators (GitHub)

## What exists
A repository's direct collaborators, each with a permission (`pull`, `triage`, `push`,
`maintain` or `admin`), and its pending invitations, each with the permission it offers.

## How to read
`github.collaborators.list` with the organization reads every repository's direct
collaborators (`affiliation=direct`) and pending repository invitations. An invitation is listed
as `pending: true`.

## Gotchas
- Adding a person who is not yet a collaborator sends GitHub's repository invitation by email;
  the person is pending until they accept.
- An organization member reached only through a team or the base permission is not a direct
  collaborator and is not listed.

## Output contract
No records. The snapshot stores each collaborator with its fingerprint.
