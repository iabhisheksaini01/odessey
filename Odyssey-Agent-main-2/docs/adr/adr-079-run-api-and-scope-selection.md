# ADR-079: Run API for a browser, and scope selection before the plan

## Status
Proposed

## Context
Doc 10, Phase 15 plans an API, a CLI and a portal. Until now every step of a run is driven from
`urmp-control` commands. A client demo on 2026-12-14 needs a browser to drive the same run:
connect the orgs, start discovery, answer decisions, choose what moves, approve the plan,
execute, and roll back.

Today a user can leave out a whole project (ADR-041) or a whole domain, and execute only some
entities or targets of an approved plan (ADR-068). They cannot leave out one repository, team,
grant, ruleset or webhook before the plan is sealed. A migration of a whole organization still
has to let its owner choose what moves, and the approver has to see what was left out.

The user decided on 2026-12-13:
- Pause 13.1 (verification) and build this first; the backend matters most.
- A small, plain web UI in a separate repository (`Odyssey-UI`) calls the API.

## Decision
- **Run API.** `urmp-control api --profile <p>` serves JSON over HTTP on the loopback address.
  Each endpoint calls the same functions as the matching CLI command; neither holds logic the
  other does not. The CLI and the API share one module of run operations that return models.
  Endpoints start workflows and return at once; the browser polls for progress. The API is
  built on FastAPI (on the Starlette the lock already had), so it publishes its own OpenAPI
  description at `/openapi.json`, Swagger at `/docs` and ReDoc at `/redoc`. Request bodies are
  the Pydantic models the routes check, so the docs cannot drift from the code. An invalid
  body is a 400 with the field path, as before; FastAPI's default 422 is not used.
- **Who acts.** Every write names its principal (`as`), checked by the same gate rules as the
  CLI (roles from the profile, four eyes on the plan). There is no sign-in yet: the API listens
  on 127.0.0.1 only, as the CLI runs on the operator's machine. Phase 15 adds Entra OIDC and
  takes the principal from the token.
- **Scope selection.** With `plan.scope_selection: true` in the profile, the run stops after
  reconcile and before the org DAG, and lists every desired object: entity, name, what the
  reconcile found, and what the plan would do. A human with the operator role submits the
  objects to leave out, with a reason. Left-out objects go to the org DAG the way a "skip"
  answer does: dependents that cannot run without them are dropped with that reason, and a
  list that names them (a team's repository grants) loses that element. The sealed plan's
  `excluded` lists each left-out object as `<entity>:<key>`, so the approver sees it. The
  setting is off by default, and a run without it does not stop.
- **Nothing the platform knows is written into the UI.** The pack's `plan/catalog.yaml` names
  each execution level, says what each reconcile class means, and says what each decision
  kind's options do, matched by the longest prefix of the decision id. A conflict or source
  decision takes its option texts from the entity's own skill. The API serves decisions with
  their title and option texts, and `/api/catalog` serves the levels, classes, each target
  skill's title and level, and which role answers which request. A unit test fails when a
  workflow raises a decision kind the catalog does not explain.
- **Branches.** GitHub Enterprise Importer moves a repository with all its refs. Branches cannot
  be chosen; branch policies (rulesets) can.
- **Connecting orgs.** Onboarding stores the ADO token in the platform's secret store and writes
  a profile for the new orgs (ADR-073). A secret ref may name a file in that store
  (`secret://file/...`). The gateway and worker load a profile when they start, so a new
  connection takes effect after they restart with it.

## Consequences
- The browser and the CLI drive the same workflows; a run started in one can be finished in the
  other.
- An approver sees every object a human left out, and why.
- Until Phase 15, anyone who can reach the loopback port can act as any principal in the
  profile. The API must not be exposed beyond the machine.
- Switching orgs needs a service restart until the gateway loads connections at run time.
- Swagger's page loads its script and stylesheet from a CDN, so `/docs` needs internet access
  in the browser; `/openapi.json` does not.
