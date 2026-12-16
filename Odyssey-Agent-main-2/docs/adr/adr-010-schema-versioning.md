# ADR-010: Schema versions, export and compatibility

## Status
Accepted

Amended by [ADR-031](adr-031-agent-catalog-and-entity-agent.md).

## Context
Skills, stored records and non-Python consumers depend on the shape of the contracts. Doc 10
(Phase 1.4) asks for a semver per model, exported JSON schemas that CI keeps in step with the
code, a skill loader that refuses a schema major it was not written for, and schemas that validate
the JSON examples in docs 6 and 7. Two points need a decision: CI is out of scope for the POC, and
the doc examples predate the contracts, so none of them validates as written.

## Decision
- **Versions.** Each exported model sets its own `schema_version` class variable (semver, starting
  at 1.0.0). The registry in `urmp_contracts.schemas` refuses a model without one.
- **Export.** `urmp-contracts export-schemas` writes `schemas/{name}.json` with `$id`
  `urn:urmp:schema:{name}`, the 2020-12 dialect and the version under `x-urmp-schema-version`.
  Exported now: the 19 canonical types, `ArtifactRef`, `CallerContext`, `ToolCall`, `ToolError`,
  the settings profile, and the API snapshot and coverage files. The generic `ToolResult` and
  `AgentOutput` are exported per tool once tools exist.
- **Drift check.** `--check` writes nothing and fails on any difference. With no CI in the POC, a
  unit test runs the same check, so `pytest` fails when the committed schemas are stale.
- **Bump rules.** Export compares each new schema with the committed file and refuses to write
  when the schema changed but the version did not, when the version went down, or when the
  change is breaking and the major did not move. A change is additive only if every document the
  old schema accepted, the new one accepts too: new optional properties, new definitions, new enum
  values, fewer required fields. Anything else counts as breaking, including changes the check
  cannot prove additive. A version bump with no schema change is allowed, because a tightened
  validator does not show in the JSON schema but can still break stored records.
- **Skill references.** A skill names a schema by `$id` and `version`. `check_schema_ref` accepts
  it when the major matches the runtime and the runtime's version is at least the one the skill
  names. Doc 10 only asks for the major check; the lower bound is added because a skill written
  for 1.4 may use fields that 1.3 does not have.
- **Portable patterns.** Schema regexes avoid Python-only syntax such as named groups, and secret
  references export as strings, so the schemas work outside Python.
- **Doc examples.** Docs 6 and 7 hold 35 JSON blocks. The 34 that parse are kept unchanged in
  `tests/fixtures/docs/`. `index.yaml` marks each one `validates`, `pending` or `not_a_contract`.
  A `validates` example has a rendering in the contract's shape, with a note on what changed,
  and the rendering must pass the committed schema and round-trip through its model. A `pending`
  example names the model and phase that will cover it. A test fails if a doc example starts
  validating as written, so a stale rendering is noticed.

## Consequences
- The Phase 1 exit criterion is met for every modelled contract: 5 doc examples validate after
  rendering, 28 wait for models in later phases, and 2 are provider payloads (one of them is not
  valid JSON and is listed under `not_json`).
- Stored records will need their schema version saved next to them, so that a major bump can
  migrate them. That arrives with storage in Phase 2.
- Removing a schema file is breaking and is left to a person: export reports it and does not
  delete it.
