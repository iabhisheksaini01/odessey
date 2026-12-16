# ADR-028: Skill coverage and fixture refresh

## Status
Accepted

## Context
Doc 10 (3.5) asks for two tools:

- **Coverage** (`skills coverage --golden poc-seed/golden-inventory.json`): every entity type in
  the golden inventory needs a source skill, a mapping and a target skill, or an explicit
  `lowering: gap` rule.
- **Fixture refresh** (`urmp record --skill ...`): re-records a skill's responses, scrubbed, for
  its contract tests.

The Phase 3 exit criteria ask for a pack that covers every entity type in the golden inventory,
and mapping tests for all 17 policy configurations.

Four constraints shape the tools:

- The golden inventory holds real names and emails. It must never be copied into this repo.
- The inventory uses the seed's own words for entity types (`repos`, `agent_pools`), not pack
  entities. Nothing in the pack or the inventory links a source entity to a target skill.
- The fixture scrubber numbers people in the order it meets them (`user1@example.invalid`). A
  skill refreshed on its own would number them differently from the full recorder, so the
  byte-equal copy rule of ADR-024 would fail on every refresh. Hashing emails instead would make
  the numbering stable, but anyone who guesses an email could then confirm it.
- Expected outputs (ADR-026) change when the recordings they come from change.

## Decision
- **Coverage engine** (`urmp_control.engines.mapping.coverage.check_coverage`). It takes a
  requirement (label, source entity, target entity) and checks the pack for:
  - the source skill, from the profile's source provider;
  - source maps: maps in a `*__canonical` folder that read one of that skill's read tools;
  - the target side: the target skill, from the profile's target provider, plus a target map in
    `canonical__{target}` with the same file name as a source map. Alternatively, an explicit
    gap: an ending rule in a source map with `lowering: gap` and no `match` or `when`, so every
    input that earlier rules leave unmapped becomes a recorded gap.

  Target maps and gap rules are found only through source maps, so "covered" means the target
  side is there. The engine reads only the pack.
- **Requirements file** (`scripts/golden_coverage.yaml`). It maps each golden inventory key to
  the source and target entity that must cover it. It is POC data, outside the pack and the
  product, and is reviewed like code. The targets follow doc 7's domain mapping. Entity names
  must be `{domain}.{name}` with a known domain.
- **Coverage script** (`scripts/skills_coverage.py --golden <path>`). It reads the inventory
  where it lies and prints only key names and counts. Lists and numbers are entity types; text
  and flags are not. A mapping of scopes is an entity type counted by its scopes, and the
  scopes' keys are entity types too. A key with no requirement fails (exit 2), so a new
  inventory key cannot be skipped. A key that is present (count above zero) and not covered
  fails (exit 1). The script prints the pack ref and hash.
- **Fixture refresh** (`scripts/record_ado_fixtures.py --env <config.env> --skill
  <provider>/<entity>`). It reads the skill's fixture cases and replays each recorded response's
  own request (path and parameters): once per file, in case order, GET only. The scrubber
  keeps the policy type ids of the projects in those paths. A path that holds a scrubbed id
  cannot be replayed and is refused. One scrubber runs over the whole skill, so unchanged data
  re-records byte for byte. The script prints each file as changed or unchanged and writes
  nothing if any sensitive string survives scrubbing.
- **Skill fixtures stand on their own.** Skill fixtures no longer have to equal the toolbox
  recordings in `tests/fixtures/ado`, which ends ADR-024's interim rule. A test now checks
  every skill fixture for real emails instead.
- **Expected outputs after a refresh.** `URMP_WRITE_FIXTURE_OUTPUTS=1 pytest
  tests/unit/test_skill_pack.py -k replays` rewrites them from the real tool and skips. The
  next normal run checks them; the diff is the review.

## Consequences
- **Coverage today** (pack `0.1.0`, golden inventory of 2026-12-03): 0 of 16 entity types.
  `repos` has its source skill and map but no GitHub target. Every other type has no source
  skill. **The first Phase 3 exit criterion is not met.** Meeting it needs about 15 more source
  skills, each with ADO read tools in the gateway; GitHub target skills, which need the GitHub
  toolbox; and maps. That is Phase 7 to 9 work in doc 10's own order.
- **The second exit criterion is met.** All 17 policy configurations recorded across the three
  projects map without failure in the unit tests. The live test maps every policy in the live
  org.
- The repo skill's fixtures were refreshed once. Only the pseudonym numbering changed, from
  full-session to skill-session numbers. A second refresh changed nothing.
- **Not done:** recording "keyed by role". There is one read PAT, so all recordings use it.
  Role-keyed recordings come with the worker credentials. The command name stays a script, not
  `urmp record`, because `urmp-cli` is still empty.
