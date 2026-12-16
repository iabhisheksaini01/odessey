# ADR-031: Agent catalog, skill extractors and the entity agent

## Status
Accepted

Amended by [ADR-032](adr-032-prompt-registry.md) and [ADR-036](adr-036-retries-by-error-class.md).

## Context
Doc 10, 4.3 lists the POC's agents. For each it gives the node that runs it, the model alias,
the tools it reads, its output and its deterministic fallback. Most of them need inputs that do
not exist yet: probe counts, identity and GitHub read tools, the plan, the ledger query and
verification diffs. Their output contracts are specified in later phases (6.2, 7.2, 8.2, 8.3,
9.1, 10 and 13).

So 4.3 builds two things:

- the catalog for every agent;
- one agent end to end, the entity sub-agent, on the one source skill that exists:
  `azure-devops/code.repo`.

Doc 10, 7.1 gives the entity sub-agent's fallback: the skill's deterministic extractor, "an
extractor function declared in the skill (no LLM)", or `extraction_failed` when the skill has
none. The skill contract (ADR-024) had no way to declare one.

ADR-027 left one point open: an agent's records carry an entity id and a source, and nothing
told the model how to form them.

## Decision
- **Catalog** (`urmp_control.agents.catalog`). One entry per agent type, in doc 10's order:
  - agent name and node;
  - model alias and tool access;
  - output contract name and fallback;
  - the doc section that specifies its contract, and what one invocation covers (`per`);
  - a status: `built` (`entity_agent`), `planned`, `track_b` (pipeline translation) or
    `optional` (onboarding chat).

  Agent names follow the `{role}_agent` / `{role}_supervisor` form, since they double as prompt
  folder names (doc 10, 4.4). Agents read their model alias from the catalog. Each agent's
  contract and fallback are built in its own phase.
- **The extractor is data, not code.** A skill names `extractor: extract.yaml` in its front
  matter, and `deterministic` skills must have one. The file holds:
  - `inputs`: the task scope keys it needs;
  - `calls`: read tool calls, each with an id, mapping DSL expressions for its arguments over
    the task scope, and the path to its rows;
  - `tables`: lookup tables built from a call's rows (`index_rows`);
  - `records`: which call's rows go through which source map.

  A Python function per skill would have put provider knowledge in code (coding standards).
- **Checks.**
  - The loader checks every call is one of the skill's read grants.
  - `check_skills` checks the arguments are ones the tool takes.
  - `check_extractors`, part of `validate_skill_pack`, checks four things: arguments read only
    inputs; expressions compile; the map is in the pack and reads the tool of the call it maps;
    and every table the map joins is built.
- **Ids are declared once.** A source skill with canonical records declares
  `ids: {scope, source_id}` in its front matter. These are expressions over one provider object
  as a tool returns it. The id is `make_entity_id(tenant, skill provider, scope, canonical
  entity, source_id)`, and the source is `(skill provider, source_id, skill ref)`.
  - The extractor computes ids with this rule.
  - The entity agent's task message states it.
  - The agent's validator checks a submitted record's tenant, provider, entity and source id
    against it, and its source against the skill.
  - The repo skill scopes ids by project id, which survives a project rename.
- **Runner** (`urmp_control.extraction.extract_with_skill`):
  - It makes the calls through the gateway with the caller's token, builds the tables, and
    maps each row with the call's arguments as `$.call`.
  - It returns the skill's output model.
  - A retryable tool error raises `GATEWAY_TOOL_FAILED` for the activity retry.
  - It fails with `EXTRACTION_FAILED` (new, not retryable) in these cases:
    - a refused call;
    - a response returned as an artifact (that volume belongs to the bulk mode);
    - rows that are not a list of objects;
    - an item that does not map, reported by source signature only, since reasons can quote
      values.
  - It is both the `deterministic` mode of doc 10, 7.1 and the entity agent's fallback.
- **Entity agent** (`urmp_control.agents.entity`):
  - `entity_agent_spec(skill, map, tenant, pack_version)` uses the agent template (ADR-030).
  - The task is `{skill, scope}`. It must name the spec's skill.
  - The task message holds only the entity, the scope and the id rule. The skill's
    instructions are in the system prompt (ADR-027).
  - Its fallback runs the skill's extractor. With no extractor, it raises `EXTRACTION_FAILED`
    with the agent's failure reason.
- **Template changes** (amends ADR-030):
  - A fallback is now `async (run, task, reason)`, so it can read through the agent's gateway
    tools.
  - The per-call output cap moves from `AgentSpec` to settings: `agents.max_output_tokens`,
    default 8192, which some models refuse to exceed. The settings schema is now 5.2.0. The
    LLM gateway still lowers it to what the invocation budget has left.
  - `ToolCaller` and `raise_if_retryable` move to `urmp_control.gateway_client`, where the
    extractor uses them too.
- **Schema compatibility** (amends ADR-010). Annotation keywords (`default`, `title`,
  `description`, `examples`) no longer count as breaking, because they do not change which
  documents a schema accepts. A changed annotation still needs a version bump. Adding a field
  to a model with a default changed the parent's `default`, and the check had called that
  breaking.
- **Versions.** The repo skill is 0.2.0 (it gained an extractor and ids), and the skill pack is
  0.2.0.

## Consequences
- **Verified:**
  - **Live, against the seeded org:** the repo extractor through the whole gateway, built from
    a profile, with an agent token. GET only. It finds every golden repository in every
    project.
  - **Unit:** the entity agent through the real gateway, real ADO tools and responses recorded
    from the seeded org, the real skill pack and the real context compiler. Only the model is
    scripted.
- **Not verified with a real model.** `tests/live/test_entity_agent_live.py` runs the agent
  with the profile's Gemini models on the seeded org. It needs `GEMINI_API_KEY`. Whether a
  model forms ids correctly from the stated rule is unknown until then. If it does not, the
  validator sends the error back once and the fallback gives the extractor's records.
- **One budget for all entities.** `entity_agent` is one agent type across all skills, so
  `per_agent_type_calls` covers every entity in a run. A real org will need a per-agent override
  (`per_agent_type_calls_by_agent`) sized to its skill count.
- **The spec's tenant and the run's tenant are separate inputs.** `AgentRun.check` compares the
  run with the agent context, but not with the spec. The caller builds both from the same run.
- **Not built:**
  - every other agent's contract and fallback (in their phases);
  - the Temporal activity that runs an agent, which needs the prompt registry (4.4);
  - checklist items for unreadable entities (7.4);
  - choosing the extraction mode by volume (7.1).
