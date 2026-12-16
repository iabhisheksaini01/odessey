# ADR-048: Git permissions (access.acl)

## Status
Accepted

## Context
Doc 10, 7.3 walks through the access domain on `payments-api`. An agent reads the Git ACLs,
decodes a branch token, resolves descriptors to identities, and outputs entries such as
Contributors denied contribute on `release/1.0`, Payments-Leads allowed to bypass PR policies, and
a guest contractor's direct grant.

The team chose (7.3 questions):
- a deterministic extractor with an eval set, so the entity agent can run it too and the domain
  supervisor picks the mode;
- the Git repositories namespace only;
- every Git action ADO defines as a canonical permission.

Canonical `access_control_entry` existed (resource, subject as a principal reference, allow, deny).
Effective access, roles and bypass grants are derived from entries and memberships later (doc 7).

## Decision
- **Explicit entries only:** each entry is recorded at the token it is set on. Its level is the
  project (`repoV2/<project>`), a repository (`…/<repository>`) or a branch (`…/refs/heads/<hex>`,
  ADO's hex of UTF-16LE per segment, decoded). Inheritance and deny-over-allow are the access
  engine's.
- **MCP read tools:**
  - `ado.security.list_git_acls(project)`. It reads the project, the namespace's actions (so bits
    are named from the namespace itself, not from a table in code), the project's repositories
    (hidden ones included) and the ACLs below the project. It returns each non-empty entry with
    its level, repository id, decoded branch, `subject_key`, `deleted_repository`, and the
    allowed and denied actions by ADO's name. A bit the namespace does not define is unreadable.
    This is the doc's `decode_token`, done inside the read.
  - `ado.security.list_git_acl_subjects(project)` resolves each subject key to the user or group
    record its own skill extracts.
- **No personal data in tool output:** a descriptor can hold a person's UPN, so both tools key
  subjects by a hash of the lower-cased descriptor. Nothing personal reaches records, ids, logs,
  or a model in agentic mode.
- **One home for identity resolution:** `toolboxes/ado/identities.py` reads identities by id or
  descriptor in batches, and resolves each to (kind, scope, source id):
  - a user, by its identity provider and origin id;
  - a project group, by its project id and origin id;
  - a group outside every project, in scope `org`;
  - a build or service identity, in scope `service`;
  - an identity ADO cannot resolve, in scope `unresolved`.

  `ado.policy.list_reviewers` uses it too.
- **Canonical permissions:** `Permission` gains the Git namespace's other 11 actions:
  - manage notes;
  - create, delete and rename repository;
  - remove others' locks;
  - bypass PR policies, and bypass PR reviewers;
  - view and dismiss security alerts, and manage security scanning;
  - manage live migrations.

  `access_control_entry` and `effective_access` go to 1.1.0. The map names every action, and a
  test fails when the recorded namespace has one it does not name.
- **Deleted repositories:** ADO keeps a deleted repository's ACL while the repository is in the
  recycle bin. Each seeded project has one: its first default repository, whose creator still has
  full permissions there. The tool marks these entries `deleted_repository`, and the skill's
  `where` leaves them out, since a deleted repository is not migrated.
- **Recorder:**
  - security namespace ids are product constants, kept like policy type ids;
  - object keys are scrubbed too, since ACLs key their entries by descriptor.

## Consequences
- **Verified against the seeded org.** Recordings and a live run on 2026-12-07 hold the doc's
  entries:
  - Payments: Contributors denied contribute on `release/1.0`, Payments-Leads allowed contribute
    there and allowed to bypass PR policies on `payments-api`;
  - Checkout: Checkout-Contractors denied create branch on `checkout-web`, and a guest user's
    direct grant on `cart-service` (contribute, create branch, PR contribute, manage
    permissions). That is a user subject whose `identity.user` record is a guest.

  The live run of all nine skills stored 140 records with no failure; access was 31 entries.
- **References to records no skill extracts yet:** entries naming build service identities or
  org-level groups name such records (scopes `service` and `org`). The service-account and
  governance group skills will fill them.
- **Other namespaces** (project, build, release, service endpoints, environments) are separate
  skills, one each.
