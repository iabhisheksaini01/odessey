---
entity: identity.mannequin
provider: github
domain: identity
version: 0.1.0
tools: tools.yaml
# A person's claim on the mannequin GEI makes for them (doc 10, 12.3 L6; ADR-074). GEI makes the
# mannequins when it imports, after the plan is made, so there is nothing to read before: each
# claim is planned and finds its mannequin when it runs.
similarity:
  identity_key: [email_sha256]
operations:
  level: 6
  tools:
    create: bulk.gei.reclaim_mannequin
---
# Mannequin claims (GitHub)

## What exists
GEI attributes imported pull requests, reviews and comments to a mannequin for each source person
it cannot place. A mannequin keeps the person's source email; a GitHub account may claim it, and
the history is attributed to that account once the claim is accepted.

## How to read
Nothing is read before the plan: the mannequins exist only after the imports.
`bulk.gei.reclaim_mannequin` reads the organization's mannequins when it runs and finds the
person's by the hash of the source email.

## Gotchas
- GitHub sends the person an attribution invitation; outside an Enterprise Managed Users
  enterprise the person must accept it.
- A person with no pull requests, reviews or comments in the imported repositories has no
  mannequin; the claim then does nothing.
- A mannequin another account claimed is left for a human.

## Output contract
No records and no snapshot.
