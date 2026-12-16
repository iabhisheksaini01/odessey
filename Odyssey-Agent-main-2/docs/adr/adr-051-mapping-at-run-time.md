# ADR-051: Mapping at run time

## Status
Accepted

## Context
Doc 10, 8.1 (`apply_mapping_rules`):
- load each entity's map;
- evaluate `match` and `when` against the entity and the run context (topology, decisions,
  target plan);
- attach `rules_applied` (`id@pack_version`);
- queue an item no rule maps for the Mapping Agent;
- mark a record that fails its canonical model `mapping_failed`, never silently dropped.

The engine from Phase 3 (ADR-025) already evaluates `when`, records the rules applied, and
returns UNMAPPED and FAILED. Discovery (ADR-031, ADR-046) maps every item as it extracts it.
Four things were missing:
- discovery gave `when` an empty context;
- the rules applied were dropped;
- an unmapped item (outside a map's unmapped form) failed the whole invocation;
- so did one record that failed its model.

The team chose (8.1 questions):
- keep mapping inside extraction;
- record a bad item and keep the rest;
- the run context is the topology, the resolved target and the answered decisions.

## Decision
- **Mapping stays in extraction.** Records are stored canonical, as before. `extract_mapped`
  returns the skill's output, the rules each record came from, and the items the maps did not
  record.
- **Run context** (`MappingContext`): `topology` (A, B or C and the excluded and own-org project
  names), `target` (flavor, plan, EMU), and `decisions` (each answered decision's choice, by
  id).
  - The workflow builds it before discovery (patched step `mapping-context`).
  - Activity `record_mapping_context` saves it once on the run (`control.runs.mapping_context`);
    saving another one is a conflict.
  - Every deterministic or bulk extraction reads it, so `when: { target.emu: true }` or
    `when: { topology.topology: C }` work in any map.
  - `when` paths split on dots, so a decision id that holds a dot cannot be named.
- **rules_applied** is provenance, kept in a column beside each record
  (`control.entities.rules_applied`), not in the canonical record. Putting it in `SourceRef`
  would have changed all 26 canonical schemas and every record's hash and eval set, for data
  that describes the pipeline, not the source.
- **The mapping queue** (`control.mapping_queue`): one row per item the maps did not record, with
  the source item, its signature, its kind and, for a failure, the rule or check that failed:
  - `unmapped`: no rule decides it and the map has no unmapped form. It waits for the Mapping
    Agent (8.2);
  - `mapping_failed`: a rule could not render, the id could not be built, or the output is not a
    valid canonical record. It is a bug in the map.

  The skill's other records are stored. Each set counts its queued items (`unmapped`,
  `mapping_failed` on `entity_sets` and `EntitySetRef`), and each domain sums them. The story
  names them: "mapping queue: 1 unmapped (for the Mapping Agent), 0 mapping_failed (a bug in the
  map)". An item's key is a hash of the row, the call's arguments and its position in the row,
  so a row that yields several records queues each one.
- **The entity sub-agent's fallback** still fails on any item the maps cannot record. Its output
  is records only, so dropping the item there would be the silent loss the doc forbids.

## Consequences
- **Verified** with a pack whose test rule leaves disabled repositories unmapped under topology A
  (it reads the saved context): the seeded org's one disabled repository is queued with its
  source item, every other record is stored with its rules, and the run completes with no
  decision.
- **No real map uses `when` yet.** The context is there for the first rule that needs it.
- **A mapping_failed item does not stop the run.** It is reported in the result and the story.
  Plan approval (Phase 10) decides whether a plan may go ahead with any.
- **Replay:** history set `2026-12-08-mapping` holds the new step and an unmapped item.
- **The doc's payments-api example** has the Phase 3 canonical shape (ADR-025). Its
  `restrict_updates` and `bypass_pull_request_rules` entries come from access entries; the access
  compiler derives them (8.4), not the source maps.
