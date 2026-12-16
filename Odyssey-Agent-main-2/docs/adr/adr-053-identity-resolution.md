# ADR-053: Identity resolution on a non-EMU target

## Status
Accepted

## Context
Doc 10, 8.3 (`resolve_identities`) gives every source identity a defined fate on the target with
a resolution ladder whose first hit wins and records its method:
1. an existing link from a previous run;
2. the target org's SAML identities;
3. an attested mapping file from the platform lead;
4. an email invitation, linked when accepted;
5. a no-account author, who stays a mannequin;
6. an ambiguous identity, which the Identity Agent proposes for and a human decides.

The doc names five sources: ADO users, commit authors, PR reviewers, ACE subjects and work item
assignees.

What existed:
- `identity.user` (the 6 people), and access entries and required reviewers that name those
  records;
- no commit, PR or work item skill;
- no GitHub member, SAML or invitation tool;
- no identity map.

Probing the POC target (GHEC trial, non-EMU): it has one member (the owner), and its
`samlIdentityProvider` is null, so there is no SSO. GitHub returns logins, never addresses.

The team chose (8.3 questions):
- users plus commit authors now; PR reviewers and assignees with their skills;
- probe SAML, read members, plan invites (an invite is a write at execution, L2, never in
  discovery);
- the attested file is a local CSV the gateway reads;
- rules flag ambiguity, the Identity Agent proposes, a human decides; a guest always gets a
  decision.

## Decision
- **`identity.commit-author`** (per project, deterministic):
  - `ado.git.list_commit_authors` reads each enabled repository's default branch (`$top`/`$skip`;
    a disabled repository answers 404 and is skipped);
  - it returns each lowercased address with its newest name, commit count, repositories, and
    whether a Graph user has that address;
  - the skill keeps the authors with no account as `no_account_author` identities. The id holds a
    hash of the address, never the address;
  - canonical `identity` gains an optional `commit_count` (1.2.0).

  `git/commits` moves from code evidence to an identity entity group feeding `identity`.
- **GitHub reads:**
  - `github.orgs.list_members`: login, id, role; admins become org owners;
  - `github.orgs.list_saml_identities`: GraphQL, `available: false` with no SSO;
  - `identity.attested.lookup`: the attested CSV (`ado_email,github_login`). Its path is
    `gateway.attested_identities` (settings 6.5.0), outside every repository; the gateway loads
    it at start. It returns only the asked addresses; errors name line numbers, never values.
    With no file configured it is not available.

  A GraphQL query is a POST that reads, on the `github.graphql` budget.
- **The ladder** (`engines/identity.py`, pure), in order, per identity:
  1. a settled link from the tenant's identity map;
  2. ambiguity: two identities attested or SAML-linked to one login, a service account, or a
     member whose address or name looks like a shared mailbox or automation. These go to the
     Identity Agent;
  3. a login from SAML (confidence 1.0, wins over an attestation) or the attested file (0.99).
     A guest with a login still waits for a human. A member of the target is `auto` with its
     role; anyone else is a planned invitation by login. An attested no-account author is
     reclaimed by that login;
  4. no login:
     - a guest waits for a human as an outside collaborator on the repositories it holds a
       direct allow entry on;
     - a no-account author is `excluded` and stays a mannequin with its commits;
     - an inactive account is `excluded`;
     - a member with an address is a planned email invitation;
     - an unknown kind waits for a human.
- **The Identity Agent** (`identity_agent@1`, fast model, no tools):
  - It sees the minimum: kind, display name, the address's local part and domain (never whole),
    the candidate logins, the reasons and the commit count.
  - It proposes link (only to a candidate login), invite or exclude, with confidence at most
    0.95. Its proposal is saved once per identity.
  - Fallback: no proposal, so a human decides with exclude as the default.
- **The workflow** (patched step `identity-resolution`, after the mapping proposals):
  - each waiting link becomes decision `dec:identity:<hash>`:
    - a guest: outside collaborator (default) or exclude;
    - an unknown kind: invite (default) or exclude;
    - a proposal: accept (default) or exclude;
  - an answer settles the link, using the target's members to choose between linking now and
    inviting;
  - the settled links go into `control.identity_map` (per tenant; a later run's settled link
    replaces it). Saved: rule links with a login, exclusions, and every human answer. Not
    saved: a rule's email invitation, which the next run looks at again, since the person may
    have accepted it;
  - the story names each identity's fate and method, the steps skipped (no SSO, no attested
    file), and the human's answers. `DiscoveryResult.identities` holds the links.
- **The map holds logins, roles, repositories and display names, never an address.**
- **Recorder:**
  - a commit's author and committer (`{name, email, date}`) are aliased as people;
  - an identity's own addresses (`principalName`, `mailAddress`) are learned in the first pass,
    in list order. Without that, a skill that recorded commits first numbered the users list
    differently, and the rig served two snapshots of one org.

## Consequences
- **Verified with the full pack on the seeded recordings:**
  - three members are planned email invitations;
  - two users ADO does not mark member or guest are invited after a human's default answer;
  - the guest contractor becomes an outside collaborator on `cart-service`, its one direct
    grant;
  - the no-account author (`rahul.verma@example.invalid`, 23 commits on default branches) stays a
    mannequin.

  Four links are kept in the identity map.
- **Not built yet:**
  - **Teams on an invitation:** memberships are not extracted yet.
  - **Other sources:** PR reviewers and work item assignees.
  - **Sending invitations and reclaiming mannequins:** execution, L2.
  - **The attribution acceptance kit item.**
- **Ladder order:** a guest or no-account author found by SAML or attestation is still handled
  as a guest or a reclaimed mannequin, as the doc's identity map shows.
- **Replay:** history set `2026-12-08-identities`.
- **Run behaviour:** a run that finds identities needing a human waits for those decisions, as
  for any decision in WF1.
- **Test rig:** source-read checks exclude the identity reads, because, like the foundation
  check, they judge the target as it is now.
