# ADR-075: The source token's scopes, checked before discovery

## Status
Accepted

## Context
On 2026-12-13 the ADO token used for discovery was narrowed for GitHub Enterprise Importer, to
Code and Work Items. Every other area answered 401: graph, identities, wikis, build
definitions, installed extensions and analytics (96 of 605 calls). Each 401 was a recoverable
extraction failure, and the run asked retry or exclude for each. With the excludes taken, the
plan sealed with 1 write instead of 59 and passed the plan gate. Nothing said the token was the
cause.

A missing scope is a configuration fact about the run, known before anything is read. Doc 10,
6.1 already turns such facts into hard stops (ADR-040).

## Decision
- **One read tool, `ado.core.check_token_scopes`.** It makes one small request per PAT scope
  area: project, graph, identity, code, build, wiki, work, analytics, extensions, security,
  token administration. Most probes ask for a name that does not exist (`urmp-scope-probe`), so
  a granted scope answers 404 or 400 and nothing is listed. Project-level probes run in the
  first project; with no readable project they are not run (`granted: None`).
  - **401 or 403 means the scope is missing.** Any other answer proves it; a 5xx fails the
    call as before. Observed on the live org with a full token and with the narrowed one.
  - **Each area names the read tools that call it.** A unit test fails when an ADO read tool
    is in no area.
- **Provider resolution probes the token.** `ProviderProbes.scopes`; the resolver calls the
  tool after the GitHub probes. A run resolved before this has no scopes and no check.
- **A missing area is a hard stop only when the pack needs it.** `source_tools(pack)` maps each
  `ado.*` tool the pack's skills are granted (read and bulk) to the entities that use it, from
  skill data. Constraint `source-token-scopes` names the missing scopes in the words of the PAT
  screen and the entities they leave unread. It waits as `dec:constraint:source-token-scopes`
  with stop as the default; accepting lets the run go on and those reads fail as before. A
  profile can accept it up front with `control.accepted_constraints`, like any hard stop.

## Consequences
- A short token stops the run before any read, with one line that says what to add. The demo
  script no longer accepts every hard stop, only the known residency and region ones.
- One more resolver call per run (11 requests). No workflow change: the activity's result is
  recorded, so older histories replay.
- Write scopes (`ado.git.set_disabled`) and the GEI token are not checked here. GEI checks its
  own token when a migration starts.
- The 401-to-exclude path during discovery is unchanged; with the check in place it is reached
  only when a human accepts a missing scope.
