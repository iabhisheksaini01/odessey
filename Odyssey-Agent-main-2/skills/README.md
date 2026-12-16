# Skill pack

Provider knowledge as data. Agents read skills to learn what exists, how to extract it, what the
output must look like and which gateway tools they may call. The pack is versioned as a whole in
`VERSION`; any change to a skill, mapping or prompt bumps it.

```
skills/
├── VERSION
├── providers/{provider}/{domain}/{name}/
│   ├── SKILL.md       front matter, then what exists, how to extract it, gotchas, output contract
│   ├── schema.json    output schema; generated when the front matter names a canonical type
│   ├── tools.yaml     read, execute and bulk tool allow-lists with argument limits
│   ├── extract.yaml   the deterministic extractor (required for deterministic skills)
│   ├── fixtures/      recorded, scrubbed API responses, expected output and cases.yaml
│   └── evals/         evals.yaml and expected outputs (required for agentic skills)
├── mappings/{source}__canonical/ and canonical__{target}/   *.map.yaml
├── runbooks/{expected,recoverable,critical}/                *.md
└── prompts/{agent}/v{n}.md
```

A skill's entity is `{domain}.{name}` and its ref is `{provider}/{entity}@{version}`, for example
`azure-devops/code.repo@0.1.0`. The contract, and how the gateway enforces argument limits, is in
[ADR-024](../docs/adr/adr-024-skill-folder-contract.md).

A deterministic skill declares its extractor in `extract.yaml`: the read calls to make with the
task's scope, the lookup tables to build from their rows, and the source map that turns one
call's rows into records. A call may name the `bulk` tool that reads the same items as a job, and
the front matter's `volume` names a probe (a read tool and the count in its answer) with an
`agentic_max` and an `inline_max`: past them the mode the domain supervisor proposes gives way to
the extractor or the bulk snapshot ([ADR-044](../docs/adr/adr-044-extraction-modes.md)). A
source skill with canonical records also declares `ids` in its front
matter: how a record's entity id is read from the provider object. The extractor and the entity
agent use the same rule ([ADR-031](../docs/adr/adr-031-agent-catalog-and-entity-agent.md)).

A mapping file (`*.map.yaml`) turns tool output into canonical entities, or canonical entities
into GitHub state. Rules key only on provider product constants and API field names, never on an
org, project, repository or person; anything no rule covers is UNMAPPED and goes to the Mapping
Agent. The grammar is in [ADR-025](../docs/adr/adr-025-mapping-dsl.md).

`fixtures/cases.yaml` lists the tool calls the recordings answer and the output or error each
must give; tests replay every case through the real tool. Refresh a skill's recordings from the
live org (GET only, scrubbed), then rewrite and review the expected outputs if the data changed
([ADR-028](../docs/adr/adr-028-skill-coverage-and-fixture-refresh.md)):

```
uv run python scripts/record_ado_fixtures.py --env <config.env> --skill azure-devops/code.repo
URMP_WRITE_FIXTURE_OUTPUTS=1 uv run pytest tests/unit/test_skill_pack.py -k replays
```

Coverage of a golden inventory (read in place, never copied):

```
uv run python scripts/skills_coverage.py --golden <golden-inventory.json>
```

The pack is loaded and checked as a whole ([ADR-026](../docs/adr/adr-026-skill-pack-loader.md)):
the gateway refuses to start when a skill grants a tool it does not have, and the index the
Org Supervisor gets lists only what the pack holds. The pack hash in manifests and receipts is:

```
cd skills && find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256
```

Regenerate schemas after a catalog change:

```
uv run urmp-contracts export-skill-schemas --skills skills          # write
uv run urmp-contracts export-skill-schemas --skills skills --check  # fail if stale
```

`evals/evals.yaml` is the entity agent's eval set for the skill: the gate (`min_field_accuracy`)
and cases, each a task scope answered from `fixtures/` and an expected output file. For a skill
with an extractor the expected outputs are the extractor's on the same recordings; rewrite them
after a fixture refresh and review the diff. Run the eval sets with the profile's model after a
prompt, model or skill change ([ADR-034](../docs/adr/adr-034-agent-eval-harness.md)):

```
URMP_WRITE_EVAL_EXPECTED=1 uv run pytest tests/unit/test_skill_evals.py
URMP_EVALS=1 GEMINI_API_KEY=... uv run pytest -m eval
```

An agent's prompt is `prompts/{agent}/v{n}.md`: front matter (`agent`, `version`,
`model_aliases`, `output_schema`, `changelog`), then the prompt text. `prompts/lock.json` pins
each version's digest to the pack version it was locked in. Once `VERSION` moves past that, the
version is released and cannot change; write `v{n+1}` instead. After adding or editing an
unreleased prompt ([ADR-032](../docs/adr/adr-032-prompt-registry.md)):

```
uv run urmp-contracts lock-prompts --skills skills
```

Folders are added with their first skill.
