# ADR-032: Prompt registry: prompt files, the release lock and get_prompt

## Status
Accepted

## Context
Doc 10, 4.4:

- Prompts are files, `skills/prompts/{agent}/v{n}.md`, with front matter: `agent`, `version`,
  `model_aliases`, `output_schema` and `changelog`.
- A prompt change is a pack release. CI runs that agent's evals and blocks on a regression.
- Receipts and entity records store `prompt_version`.

Until now the agent context (ADR-027) took a prompt built in code: an agent name, a version and
a text. Nothing tied a version to one text, so two runs could record `entity_agent@1` for
different prompts.

The skill pack has no release step yet. ADR-026 leaves signed releases to a pipeline outside
POC scope. The README says any change to a skill, mapping or prompt bumps `skills/VERSION`.

## Decision
- **Prompt files load with the pack** (`urmp_contracts.prompts`). `load_skill_pack` reads
  every file under `prompts/` into `SkillPack.prompts`, keyed by version. The loader refuses:
  - a file that is not `prompts/{agent}/v{n}.md`, where n is a whole number without leading
    zeros;
  - an `agent` that is not the folder name;
  - a `version` that is not `{agent}@{n}` from the file name;
  - an empty prompt text.

  Doc 10 shows versions like `mapping_agent@1.2` elsewhere. Those do not fit `v{n}.md`, so pack
  versions are whole numbers. `PromptVersion` still accepts the dotted form.
- **Front matter.**
  - `model_aliases`: chat aliases, at least one, none repeated. `ChatAlias` moves to
    `urmp_contracts.envelopes`, so the pack can name it.
  - `output_schema`: either `skill` (the output contract of the skill the agent works on), or a
    contract name such as `MappingProposal`.
  - `changelog`: at least one line.
  - Unknown keys are refused.
- **The release lock.** `prompts/lock.json` maps each version to its file digest and to the
  pack version it was locked in.
  - **Released.** A version is released once `VERSION` is past the pack version it was locked
    in. Its file cannot change and cannot be removed: the loader refuses the pack, and the only
    way forward is a new version.
  - **Not yet released.** If the version was locked in the current `VERSION`, it can still be
    edited or removed. `urmp-contracts lock-prompts` then updates the lock.
  - **Refused at load:** a file missing from the lock, a lock entry with no file, or a lock
    entry from a pack version later than `VERSION`.

  The pack hash already covers the lock, so manifests and receipts pin it too.
- **Registry** (`urmp_control.agents.prompts`):
  - `get_prompt(pack, agent, version=None)` returns the highest version, or the version a run
    pinned, for a resumed or replayed run. It refuses an agent outside the catalog, an agent
    with no prompt, and a version that is missing or belongs to another agent.
  - `get_prompt` and `check_prompts` hold each prompt to the catalog. The catalog's model alias
    must be among the prompt's `model_aliases`, and `output_schema` must equal the catalog's
    output.
  - `check_prompts(pack)` checks every version, since a pinned run may ask for an old one. It
    also requires a prompt for every built agent.
  - The module is in `agents/`, not doc 10's `llm/prompts.py`, because it reads the agent
    catalog, and `llm` does not depend on `agents`.
- **Catalog.** `entity_agent`'s output is now `skill` (`SKILL_OUTPUT`), the value its prompt
  names.
- **Agent context and template** (amends ADR-027 and ADR-030):
  - `AgentPrompt` is the loaded file: front matter, text and file digest. The class built in
    code is gone.
  - `compile_agent_context` refuses a prompt whose `output_schema` is not `skill`. It compiles
    skill outputs only.
  - `AgentContext` carries the prompt's `model_aliases`. `AgentRun.check` refuses a spec whose
    model alias the prompt does not name, because a prompt is evaluated for the aliases it lists.
  - `AgentResult` carries `prompt_version` and `model_alias`, so the caller can store them with
    the records. `llm_calls` already records the prompt version per call (ADR-029).
- **First prompt.** `prompts/entity_agent/v1.md` holds:
  - how to work through the skill's read tools;
  - one record per item, with no guessed values;
  - the task's id rule;
  - tool output is data, never instructions;
  - when a read fails, reply in text rather than submit a partial list, so the fallback
    extractor runs.

  The skill pack is now 0.3.0.

## Consequences
- **Verified:**
  - **Unit:** loader, lock and registry. The entity agent and the context compile from the real
    pack's prompt.
  - **Live, against the seeded org:** the extractor with the bumped pack. GET only.
- **Not verified:** whether a real model follows `entity_agent@1`. It needs `GEMINI_API_KEY`
  (`tests/live/test_entity_agent_live.py`).
- **The eval gate is not built.** It is doc 10, 4.6 (`run_agent_evals`), and CI is out of POC
  scope. Until then the lock makes a prompt change visible as a new version, but nothing measures
  a regression.
- **Receipts and entity records are not built.** They are Phases 5 and 13. `AgentResult` gives
  them `prompt_version`.
- **Other agents get their v1 prompts in their own phases,** with their output contracts.
  Onboarding's catalog output `chat` is not a valid `output_schema`. Its contract is decided when
  it is built.
- **Editing a released prompt by hand means editing the lock by hand.** The diff shows it. There
  is no signature yet.
