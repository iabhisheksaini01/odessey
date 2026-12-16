---
entity: identity.member
provider: github
domain: identity
version: 0.1.0
tools: tools.yaml
# Source identities become members (doc 10, 8.3 and 9.1; ADR-053, ADR-055).
carries: [identity]
similarity:
  identity_key: [login]
  ignore_fields: [id]
---
# Organization members (GitHub)

## What exists
An organization member is a GitHub account with an organization role: `admin` (an owner) or
`member`. GitHub returns logins, never addresses.

## How to read
`github.orgs.list_members` with the organization returns every member with its role.

## Gotchas
- On a non-EMU organization a member is a personal account the person keeps after leaving.
- An outside collaborator is not a member; it holds repository roles only.

## Output contract
No records. The snapshot stores each member with its fingerprint.
