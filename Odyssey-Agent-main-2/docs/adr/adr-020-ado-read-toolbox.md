# ADR-020: ADO read toolbox

## Status
Accepted

Amended by [ADR-040](adr-040-provider-resolution.md).

## Context
Doc 10 (2.10) lists the toolboxes and pins an api-version per tool. Appendix A names the ADO
read tools. This change builds the first slice, the reads the repo vertical slice needs:

| Tool | Endpoint |
|---|---|
| `ado.core.get_connection_data` | `/_apis/connectionData` |
| `ado.core.list_projects` | `/_apis/projects` |
| `ado.git.list_repos`, `get_repository`, `list_refs` | `/{p}/_apis/git/repositories…` |
| `ado.policy.list_configurations`, `get_type` | `/{p}/_apis/policy/configurations`, `/types` |

The doc does not say:
- where tool contracts live or what shape they take;
- whether tools take names or ids;
- what a tool does when the provider response changes shape;
- how disabled repositories behave;
- which provider fields count as untrusted text;
- how the tools are tested without a live org.

## Decision
- **Layout.** One package per provider, one module per API area:
  `urmp_gateway/toolboxes/ado/{core,git,policy}.py`. `ado/__init__.py` exports `ADO_TOOLS`, the
  specs the composition root (2.11) registers. ADO helpers (path segments, paged `value` lists,
  untrusted wrapping) live in `ado/base.py`. Provider-neutral parsing lives in
  `toolboxes/records.py`, which the GitHub toolbox will also use.
- **Contracts.** Inputs and outputs are `ContractModel`s in `urmp_contracts/tools/ado.py`, so
  skills and agents can use them without importing the gateway. They are not added to the
  `schemas/` export: the MCP tool list (2.11) carries each tool's input and output schema.
- **Source-shaped outputs.** A tool returns what the provider said, with snake_case names and
  nested identities reduced to their ids (`creator_id`, `created_by_id`). Mapping to the
  canonical model is the mapper's job, not the toolbox's. Policy `settings` stay a JSON object
  because each policy type has its own schema.
- **Names, not ids.** Tool arguments are project and repository names (`AdoName`: 1 to 256
  characters, no `/`, not a GUID). Scope deny rules match names, so an id would bypass them.
  Names are percent-encoded as one path segment each.
- **Parsing.** Each tool picks the fields it returns by name. A field the provider adds is
  ignored. A field it drops or retypes fails the call as `UNREADABLE`, and the message names the
  field and the rule but not the value, which is provider data. A list response without a
  `value` array, or with an item that is not an object, is also `UNREADABLE`.
- **Disabled repositories.** ADO answers 404 for a disabled repository's GET and refs, the same
  as for a missing one, but still lists it with `isDisabled: true`. On a 404 the tool lists the
  project's repositories and matches the name case-insensitively:

  | Tool | Disabled repo | Missing repo |
  |---|---|---|
  | `get_repository` | the listed record | `NOT_FOUND` |
  | `list_refs` | `UNREADABLE`, "repository is disabled" | `NOT_FOUND` |

  Errors other than 404 are raised without the extra lookup. A disabled repo needs a person's
  decision before migration; the checklist (2.12) picks that up.
- **Hidden repositories.** `list_repos` sends `includeHidden=true`, so the git repos behind
  project wikis, and the policies ADO created on them, are visible.
- **Untrusted text.** Project descriptions and a policy's `settings.message` are free text that
  people typed. They are wrapped as `UntrustedText` with an origin built from ids, not names:
  `ado:project/{id}#description` and `ado:policy/{id}#message`. An empty or missing description
  is `None`. Response shaping (ADR-018) withholds them from agents whose skill is not trusted.
- **api-version.** Every tool pins `7.1`, except `connectionData`, which answers 400 to `7.1`
  and pins `7.1-preview`.
- **Domains.** Appendix A files `get_connection_data` under "resolve", which is not a `Domain`.
  It is filed under `GOVERNANCE`, with org settings. Projects are `PROJECT`. Repos, refs and
  policies are `CODE`.
- **Recorded fixtures.** `scripts/record_ado_fixtures.py` records the responses the tests
  replay. It makes GET requests only. It scrubs in two passes: first it collects every identity
  (name, email, descriptor), then it replaces those values wherever they appear, URLs included.
  GUIDs are remapped with uuid5 under a fixed namespace, so cross-references between fixtures
  still line up. The org becomes `contoso-source`, the tenant domains become `example.invalid`
  and continuation tokens are numbered. If any sensitive string survives scrubbing, it writes
  nothing.
- **Live check.** `tests/live/test_ado_golden.py` (marker `live`, off by default) calls the
  tools against the seeded org and compares projects, repositories, branch and tag counts and
  policies with the inventory `poc-seed/99-inventory.sh` took. It reads both files from paths
  in `URMP_LIVE_ADO_ENV` and `URMP_LIVE_GOLDEN`, so neither is copied into this repo.

## Consequences
- Adding an ADO tool means a contract in `urmp_contracts/tools/ado.py`, a function in the
  matching module, an entry in `ADO_TOOLS` and fixtures from the recorder.
- A `get_repository` or `list_refs` 404 costs one extra list call. That only happens for
  disabled or missing repos.
- Recording needs a PAT for the seeded org in a git-ignored env file. Re-recording changes the
  fixtures only where the org's data changed, because the scrubbing is deterministic.
- The live check compares counts and names, not ref targets or policy settings. PRs, teams and
  the rest of the inventory get checked when their tools exist.
