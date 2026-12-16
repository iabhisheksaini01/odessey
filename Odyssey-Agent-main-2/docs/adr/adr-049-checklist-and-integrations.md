# ADR-049: Checklist items, integrations types and personal access tokens

## Status
Accepted

## Context
Doc 10, 7.4 covers what discovery cannot read. Its examples:
- three org policies (third-party OAuth, SSH, public projects) the REST API does not expose;
- a blocking PAT inventory, which the doc expected to need an Entra admin token;
- an unknown status policy and an unknown pipeline task, for an investigator.

`UNREADABLE` already escalated to the checklist (ADR-036), the `answer_checklist` update and the
operator role existed, and every source skill declared `unreadable_policy: checklist`. Nothing
created a checklist item: an unreadable read became a retry or exclude decision, which cannot
help, since reading again fails the same way.

Live probes (GET only, 2026-12-07):
- `_apis/OrganizationPolicy/Policies` answers 404 and `.../Policy.DisallowOAuthAuthentication`
  answers 405, so there is no read for org policies.
- `tokens/pats` answers 403: it lists the caller's own tokens only.
- `tokenadmin/personalaccesstokens/{user descriptor}` (7.1-preview.1) answers 200 for every user
  to a PAT of a Project Collection Administrator. Its `token` and `alternateToken` are empty.

The team chose (7.4 questions):
- checklist items plus the investigator;
- the run records items and goes on; plan approval enforces the blocking ones;
- the investigator classifies with evidence and a human confirms (ADR-050);
- PATs as a real entity, with a checklist item only when the API refuses.

## Decision
- **Checklist questions are skill data.** A skill's front matter may declare `checklist`
  questions: key, question, choices, blocking, and `when`:
  - `always`: asked whenever the skill is planned, for settings no API exposes. A skill of
    always questions alone reads nothing (no tools, extractor or canonical type), so the planner
    asks it and makes no invocation;
  - `unreadable`: asked when the skill's read fails with UNREADABLE, at most one per skill. A
    skill without one gets a generic item that blocks, since records are missing.
- **Items:** `ChecklistItem` (id, skill, key, question, reason, choices, blocking, and the
  invocation for a failed read). The id is `check:<entity>:<key>` for an always question and
  `check:<invocation>:<key>` for a failed read, unique within the run.
- **Where items come from:** a domain's plan carries its skills' questions; `DomainResult.collect`
  turns the always questions, and each failure whose escalation is the checklist, into items.
  Pure, so the workflow stays deterministic.
- **The workflow** (patched step `checklist-items`):
  - after each discovery round it opens new items in the human gate, records them
    (`record_checklist`, table `control.checklist_items`) and queues one operator notification in
    the outbox;
  - it asks no retry or exclude decision for a checklist failure, and does not wait for answers;
  - an item raised again in a later round keeps its first raising;
  - operators answer with `answer_checklist` while the run is open; the answer goes into the
    story and the result's answers;
  - query `pending_checklist`, and CLI `urmp-control checklist` and `urmp-control answer`.
- **Catalog:** an entity may list no API group: no API exposes it, and its skill asks a human.
  `governance.org-policies` is the first, with the three org policy questions (not blocking: the
  target foundation has a default for each).
- **Integrations types** (canonical, 1.0.0), grounded in the live responses. Every integrations
  entity API group names its type (ADR-008). None of them holds a secret:
  - `personal_access_token`: owner (a principal reference to the `identity.user` record), name,
    scopes, whether it reaches every organization, valid, expiry day;
  - `service_hook`: project, publisher, event type, consumer, action, enabled, target host, and the
    names of the consumer inputs that are set. Never their values or the URL's path and query:
    ADO marks only `basicAuthPassword` confidential, yet headers and some URLs (a Slack webhook,
    for one) are credentials too;
  - `github_connection`: project, the GitHub organization or user, authorization type, valid.
- **`integrations.pat`** (org-level, deterministic). `ado.tokens.list_personal_access_tokens`
  reads the Graph users, then each user's tokens through the token admin API:
  - it pages by the body's `continuationToken` (a repeated token is unreadable);
  - a 401 or 403 is UNREADABLE, so the skill's blocking `inventory` question is raised instead;
  - the output model has no secret field.

  The lowering is gap: no token moves, its owner replaces it before cutover.
- **Recorder:** credential fields are redacted: `password`, `accessToken`, `refreshToken` and
  `alternateToken` anywhere, and `token` in a session token object (one with `authorizationId`).
  In an ACL, `token` is the security token and is kept. Empty values keep their shape.

## Consequences
- **Verified against the seeded org:** one person (the org owner) holds one valid token. Its owner
  reference is the same id `identity.user` gives that person.
- **Answers are kept in the run's result, not yet in the table.** Plan approval (Phase 10) and the
  portal (Phase 15) read them; persisting answers to `control.checklist_items` comes with the
  portal.
- **A run that answers no checklist item still completes.** Blocking items are enforced at plan
  approval, which is not built yet.
- **A failed read is read again in a later round** when its domain re-runs for another failure's
  decision. The item is raised once.
- **Service hooks and GitHub connections have types, but no skills yet.** The seeded org has 6
  service hooks and no GitHub connection.
- **Replay:** history set `2026-12-08-checklist` holds the new step, including an item answered
  while a decision waits.
- **Pack guard:** the guard that keeps recorded names out of the pack no longer counts ADO's own
  `_apis` path segment as a project name.
