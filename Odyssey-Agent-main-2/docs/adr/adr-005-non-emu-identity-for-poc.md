# ADR-005: Non-EMU identity strategy for the POC

## Status
Accepted

## Context
The POC target is a GitHub Enterprise Cloud trial org without Enterprise Managed Users. The
platform cannot create GitHub accounts in that setup. Users have their own GitHub accounts, which
must join the org and be linked to their source identities. Some commit authors in the source have
no account at all.

## Decision
- Identity uses the invite-and-link strategy: match source users to GitHub accounts, invite them
  to the org by email, and record the link when they accept.
- Each match records its method and confidence. Low-confidence or missing matches become decision
  records for a human.
- Authors with no account become mannequins during repo import. Mannequins can be reclaimed later
  when the user joins.
- Team memberships and permission grants for a user are applied only after the link exists.
  Until then they stay pending in the plan.
- The EMU strategy (SCIM provisioning) is a separate identity adapter, chosen per target. It is
  not built for the POC.

## Consequences
- Identity can't finish until users accept invites, so the identity level has a waiting state and
  a reminder flow.
- Permission parity checks must treat pending users as pending, not as missing.
- Moving to an EMU target later means adding an adapter, not changing the planner.
