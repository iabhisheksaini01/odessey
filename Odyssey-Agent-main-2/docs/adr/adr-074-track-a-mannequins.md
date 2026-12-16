# ADR-074: Track A at L6: mannequin claims

## Status
Proposed

## Context
Built while the user was away; each choice below is the recommended default, open to review.

Doc 10, 12.3 (L6, Track A without the pipeline rewire) lists three operations:
- `bulk.gei.lock_ado_repo`: cutover only (doc 10, Phase 14);
- `bulk.gei.integrate_boards`: AB# links and the Boards app, through ADO endpoints `gh ado2gh`
  calls that ADO does not document;
- `bulk.gei.reclaim_mannequins`: each person claims the mannequin GEI made for them.

GitHub's GraphQL documents mannequins (`organization.mannequins`: id, login, `email` "on the
source instance", claimant) and `createAttributionInvitation(ownerId, sourceId, targetId)`, which
gh-gei sends; GEI makes the mannequins when it imports.

## Decision
- **Only the mannequin claims are built here.** Locking the source is a cutover write and comes
  with Phase 14. Boards integration waits for a live session, since its endpoints are not
  documented and a guess at them should not reach a client.
- **Target skill `github/identity.mannequin`, at L6:** one claim per person with a GitHub account
  now (an automatic link with a login) and an address; a person still to be invited claims
  after accepting, in a later plan.
- **No address in the plan:** a claim names the person by `email_digest` (the address's
  trimmed, lower-case SHA-256, now one function in `urmp_contracts.digest`, used by invitations
  too) and their login.
- **`bulk.gei.reclaim_mannequin`:** an action job under the GEI token. It reads the
  organization's mannequins, finds the person's by the hash of its source email, looks up the
  account and sends the attribution invitation once (checkpointed). No mannequin: nothing to
  claim, done. Claimed by that account: done. Claimed by another account: fails for a human.
- **Nothing is read before the plan:** the mannequins exist only after the imports, so the skill
  carries no canonical type, takes no snapshot, and each claim's dry run waits ("mannequin
  exists") and sends nothing. A run without the GEI token therefore still plans.

## Consequences
- Each claim reads every mannequin page; an organization with many people and mannequins makes
  many reads. One job for all claims of a run is the follow-up when that matters.
- Outside an Enterprise Managed Users enterprise each person accepts the invitation; the
  platform does not track the acceptance yet.
- Not verified live: mannequins exist only after a live GEI import.
