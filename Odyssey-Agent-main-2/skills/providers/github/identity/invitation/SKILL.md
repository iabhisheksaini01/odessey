---
entity: identity.invitation
provider: github
domain: identity
version: 0.4.0
tools: tools.yaml
# Planned email and login invitations (doc 10, 8.3 and 9.1; ADR-053, ADR-055).
carries: [identity]
similarity:
  identity_key: [login, email_sha256]
  ignore_fields: [id]
# Doc 10, 10.1's levels (ADR-057): invitations at L2, with the teams.
operations:
  level: 2
  tools:
    invite: github.orgs.invite
    delete: github.orgs.cancel_invitation
  # A rollback cancels an invitation still pending; an accepted one stays (ADR-078).
  compensation: delete
  # An invitation names the teams the person joins on acceptance, so it waits for them, under
  # the names they are created with (doc 10, 12.3; ADR-069).
  references:
    - { path: "teams[*]", entity: identity.team }
---
# Organization invitations (GitHub)

## What exists
A pending invitation names a login or an address, the organization role it offers and the teams
it adds the person to once accepted.

## How to read
`github.orgs.list_invitations` with the organization returns every pending invitation. An address
leaves the gateway only as the SHA-256 of its lowercase form.

## Gotchas
- An invitation expires after 7 days; an expired one is no longer listed.
- Inviting an address already invited fails, so the reconciler matches a planned invitation by
  the address's hash before sending one.

## Output contract
No records. The snapshot stores each invitation with its fingerprint.
