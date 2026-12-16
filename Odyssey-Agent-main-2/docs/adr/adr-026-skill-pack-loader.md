# ADR-026: Skill pack loader, hash, index and validation

## Status
Accepted

## Context
Doc 10 (3.3) asks for `load_skill_pack`, `build_skills_index` and `validate_skill_pack`. The
validation runs in CI and at startup: front matter, schema files, tools against the gateway
registry, fixture replay, mapping tests and parents. The pack hash goes into manifests and
receipts. The index is what the Org Supervisor is told exists.

Three things in the doc do not fit the code as it stands:

- The checks cross deployables. Tools live in the gateway registry and maps run in the control
  plane's mapping engine, and neither may import the other (ADR-001, ADR-002).
- The index example is a fixed list of every entity the platform may one day support. A fixed
  list would claim skills the pack does not hold. It also lists target entities by bare name,
  and bare names collide: `pat` and `notification-subscription` appear under two domains.
- Fixtures had no expected output and no record of which tool call they answer (ADR-024).

## Decision
- **Loader** (`urmp_contracts.skill_pack.load_skill_pack`). It reads `VERSION` (semver), loads
  every `providers/*/*/*` skill folder with `load_skill`, and lists `mappings/*/*.map.yaml`. It
  reports every broken skill in one error. Skills are keyed by ref (`{provider}/{entity}@{version}`),
  as caller tokens name them. The pack's ref is `urmp-skills@{VERSION}`.
- **Hash.** It is sha256 over one line per file, `<sha256 of the file>  <path>\n`, in path
  order. This gives the same value as
  `find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256` run in
  the pack folder, so anyone can check it without our code. Every file counts, so the README
  does too; empty folders do not. A link anywhere in the pack is refused, because it could pull
  outside content into the pack.
- **Index** (`build_skills_index(pack, source_provider, target_provider)`). It is built only
  from the pack. The source and target providers come from the run's profile. The source side
  lists that provider's skills that extract (`extract_mode`). The target side lists that
  provider's skills that reconcile (`similarity`). Both are grouped by domain, with names in
  order, and the index carries the pack ref and hash. A provider with no skills gets an empty
  side; nothing is listed that the pack does not hold.
- **Validation is split by owner.**
  - `check_skills(pack, tools)` is in `urmp-contracts`. It checks that:
    - every tool a skill grants exists with the role of the list it is under (read, execute,
      bulk);
    - argument limits and fixture arguments name arguments the tool takes;
    - every `parent` is a skill of the same provider.
  - `ToolInfo` describes a tool as these checks need it. `ToolRegistry.infos()` builds it, with
    arguments named as callers send them.
  - `check_mappings(pack, tools)` is in `urmp_control.engines.mapping.pack`. It checks that:
    - every map loads;
    - every rule has an inline test, and the tests pass;
    - a map in `{source}__canonical` reads a read tool of that provider and produces canonical;
    - a map in `canonical__{target}` reads canonical and produces that target.
  - `validate_skill_pack` there runs both. The gateway runs `check_skills` at startup, the
    control plane gets `validate_skill_pack`, and the repo tests run it against the real gateway
    registry.
- **Fixture cases.** `fixtures/cases.yaml` lists tool calls:
  - `tool` and `args`;
  - `responses` (recorded files, served by their recorded request path, in order);
  - exactly one of `output` (a file with the expected tool output) or `error` (a tool error
    code).
  The loader refuses a case for a tool the skill does not grant, a file that is missing or
  outside `fixtures/`, and a recording no case uses. A repo test replays every case through the
  real tool. It checks that every recording was requested with its recorded parameters and that
  the output or error matches. Expected outputs are generated once from the real tool, then
  checked field by field against the raw recordings before they are committed.
- **Gateway startup.** The profile gets a required `skills.path` (the pack folder; a relative
  path is taken from the working directory). The settings schema goes to 4.0.0, because a new
  required field is breaking (ADR-010). `gateway_from_settings` loads the pack and refuses to
  start if `check_skills` reports anything. Agents then get the read grants of their skill. The
  log line names the pack ref, hash and skill count.

## Consequences
- Agent callers work end to end for the first time: an agent token for a skill in the pack lists
  exactly that skill's read tools (integration test). Before this, every agent was refused.
- Adding an entity is adding files to the pack. The index, the gateway grants and the checks
  pick it up with no code change. A pack that names a tool the gateway does not have stops
  startup instead of failing at the first agent call.
- The repo skill has five fixture cases: list, get, get of a disabled repository (404, then the
  listing), get of a missing one (`NOT_FOUND`), and the wiki list. They use recorded names,
  which stay inside `fixtures/`; the guard test from ADR-025 still covers everything else.
- **Not done here:**
  - Signed releases (`skills-pack@x.y.z.tar.zst` with a cosign signature) wait for the
    release pipeline, which is out of POC scope. The gateway loads a folder.
  - The meta-schema check of `schema.json` stays a repo test, because `jsonschema` is a dev
    dependency only. Startup checks `$id`, `version` and whether a generated schema is current.
  - Schema version compatibility is met by the exact match for generated schemas, since the
    pack and the runtime ship from one repo. When packs ship apart, the loader should compare
    the canonical schema version with `check_schema_ref` (ADR-010).
  - No control-plane service starts yet, so nothing calls `validate_skill_pack` at startup
    outside tests. WF0 (`resolve_and_load`) will call it and `build_skills_index`.
- `skills/VERSION` stays 0.1.0: no pack has been released.
