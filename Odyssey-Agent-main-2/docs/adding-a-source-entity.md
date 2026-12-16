# Adding a source entity

One entity is one skill. The planner, the Org Supervisor, the workflow and the run's story pick up
a new skill with no code change; the work is the MCP read tool, the skill's data and its
recordings. ADR-046 and ADR-047 record why each step is there.

## 1. Check the catalog
- The entity is listed in `skills/providers/<provider>/domains.yaml` with the API groups it reads.
- If its domain has no canonical types yet, design all of the domain's types now: every entity
  API group of a domain with types must name one (ADR-008). Ground each type in a live response.

## 2. Look at the live API first
GET only, against the seeded org. Print shapes and keys, never values that name people. Note:
- the api-version actually served (some APIs answer 400 to 7.1 and need a preview version);
- how it pages (continuation token, or `$top`/`$skip`), and whether a single page can hide more;
- which fields are free text (untrusted), secrets (never read into a record) or personal data.

## 3. The MCP read tool (gateway)
- Output model in `urmp_contracts/tools/ado.py`: source-shaped, ADO's meaning kept. Free text is
  `UntrustedText`; secrets and unneeded personal fields are left out.
- The tool in `urmp_gateway/toolboxes/ado/<area>.py`, registered in `ADO_TOOLS`, and listed in
  `tests/unit/gateway/test_ado_tools.py`.
- Unit tests for what recordings cannot show: paging past one page, an unreadable response.
- A refusal (401 or 403) the caller cannot fix by retrying is UNREADABLE, so the run raises the
  skill's checklist item instead of a retry decision.
- Mind the ADO rate budget: name subjects from lists the tool already reads, and look up only
  the ones missing (ADR-054). Org-level security lists use well-known SIDs, which a batch
  identity lookup does not match; look those up one descriptor at a time.

## 4. The canonical type (when new)
Model, `canonical/catalog.py` registration, an example in `tests/canonical_examples.py`, its
domain in `tests/unit/contracts/canonical/test_catalog.py`, its API groups in
`api-coverage.yaml`, then `urmp-contracts export-schemas`. Making a field optional or removing
one is a major version.

## 5. The skill folder
`skills/providers/<provider>/<domain>/<entity>/`:
- `SKILL.md`: front matter (entity, domain, version, extract_mode, unreadable_policy, canonical,
  ids, and volume when a count decides the mode), then What exists, How to extract, Gotchas,
  Output contract.
- `checklist` questions in the front matter (ADR-049): a `when: unreadable` question if a human
  can supply what a refused read misses (`blocking: true` when the plan needs it). An entity no
  API exposes gets a skill of `when: always` questions alone, no tools, and `[]` as its API
  groups in the catalog.
- `unknowns` in the front matter (ADR-050) when some records need an investigation before they
  can be planned: match predicates over the canonical records and the question to answer. Add
  the read tools that answer it to `tools.yaml`, and say in SKILL.md (Unknowns) which read
  answers which classification.
- `tools.yaml`: only the tools the skill uses.
- `extract.yaml`: inputs (none for an org-level entity), calls, tables (`principal:` for a
  reference to a user or group record), `records.where` when two entities read one API.
- The mapping: `skills/mappings/ado__canonical/<entity>.map.yaml`, a test for every rule, and an
  `unmapped:` form if an unknown input should still be recorded. Without one, an input no rule
  maps goes to the mapping queue, and the Mapping Agent proposes for it from the target skills
  of the entity's domain (ADR-051, ADR-052). A domain with no target skill yet gets gaps. A rule's `when` may read the
  run's facts: `topology.topology`, `target.emu`, `target.flavor`, `decisions.<decision id>`.

## 6. Recordings, outputs and evals
1. Write `fixtures/cases.yaml` and `evals/evals.yaml`; create placeholders (`{}` for each
   output, `{"records": []}` for each eval case); run `urmp-contracts export-skill-schemas`.
2. Record: `scripts/record_ado_fixtures.py --env <config.env> --record-skill <skill folder>`.
   It runs the real tool live, GET only, and scrubs everything with one scrubber.
3. Inspect the new fixtures for personal data by field shape, not only with the leak check.
4. Write the expected outputs: `URMP_WRITE_FIXTURE_OUTPUTS=1` on `tests/unit/test_skill_pack.py`
   and `URMP_WRITE_EVAL_EXPECTED=1` on `tests/unit/test_skill_evals.py`. Review every diff and
   compare the counts with the golden inventory.
5. If another skill records the same request, re-record it too: all recordings must be one
   snapshot of the org. Descriptor placeholders are a stable hash of the real descriptor
   (ADR-054), so a new skill does not rename another's subjects; users lists and addresses are
   still numbered by order, so check the shared fixtures' diffs.

## Target skills
A target skill describes what the target can hold and how the reconciler compares it: front
matter with `similarity` and no `extract_mode`, and `carries` naming the canonical types it
lowers (ADR-055). For the snapshot it grants exactly one read tool, which takes the organization
alone and returns every object of its kind. Record its cases with
`scripts/record_github_fixtures.py --env <github.env> --record-skill <skill folder>`, then write
the expected outputs as for a source skill.

For the reconciler (ADR-056) it also gives `equivalent` rules and a `managed` marker under
`similarity`, and `conflict_options` with exactly one default that needs no reason. Its objects
reach the desired state through a `canonical__github` map whose output is shaped as its read
tool returns objects. For the org DAG (ADR-057) it declares `operations`: the object's level,
follow-up operations with their own level, how to rename it, and the references that make its
operations wait for others; each conflict option names its `effect` on the plan.

For the dry run (ADR-059), `operations.tools` names the execute tool for each operation kind,
and `tools.yaml` grants each as execute. Each tool has a read-back with the same output model
and a dry-run plan that reads the target. Add a builder for each tool to `BUILDERS` in
`urmp_control/plan_args.py`, which turns the desired object into the tool's input. A unit test
fails when a skill names a tool that has no builder.

## Records derived from other records
A type computed from other records (effective access, compiled grants) is not a skill: it is a
pure engine plus an activity that stores sets with source `derived` under a compiler skill ref
(ADR-054). Large outputs go to the artifact store; only the reference travels in Temporal.

## 7. Check and ship
- Unit suite; the full-pack flow test
  (`test_every_source_skill_stores_what_its_extractor_finds`, whose counts come from the eval
  files); the control worker test; a live run.
- Bump `skills/VERSION`, run `urmp-contracts lock-prompts`, the schema checks, an ADR, commit.
