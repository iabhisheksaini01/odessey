# ADR-034: Agent eval harness: skill eval sets, graders and the gate

## Status
Accepted

## Context
Doc 10, 4.6 defines `run_agent_evals`:

- **Datasets** are built from the seeded org, recorded once and scrubbed. There is one each for
  the identity agent, unknowns, the mapping agent, plan review and remediation.
- **Graders:**
  - schema validity, which must be 100%;
  - field-level exact match;
  - evidence present;
  - an LLM judge (Bedrock, `reasoning` alias, fixed rubric), for free-text explanations only.
- **Gates,** per agent:
  - schema validity of 100%;
  - field accuracy at or above a target, for example 0.9;
  - no "widens access" errors.

  The gates run on every prompt, model or skill change.
- **Phase 4 exit criteria:**
  - every catalog agent has a template instance, a prompt v1, an eval set and a fallback;
  - a run with Bedrock disabled completes discovery and planning through fallbacks.

Only the entity agent exists (ADR-031). The agents those five datasets are for, their output
contracts and the discovery and planning workflows come in later phases. ADR-024 required an
agentic skill to have files in `evals/` but gave them no format.

## Decision
- **The harness plus the entity agent's eval set.** This is the same scope as 4.3: one agent
  end to end. Each other agent gets its dataset in the phase that builds it.
- **A skill's eval set is data in the pack** (`urmp_contracts.skills`, amends ADR-024).
  - **`evals/evals.yaml` holds:**
    - `min_field_accuracy`, the gate. It lives in the pack, so changing it is a reviewed pack
      change;
    - `cases`, each with an `id`, a task `scope` and an `expected` output file.
  - **The loader refuses:**
    - eval cases on a skill without a canonical output;
    - a missing or unparsable expected file;
    - an expected file the skill's output contract rejects;
    - a repeated case id;
    - a scope missing an extractor input;
    - a file in `evals/` that no case uses.
  - **Agentic skills** need an eval set.
- **Expected outputs are the extractor's, on the same recordings.** For a skill with an
  extractor, `tests/unit/test_skill_evals.py` checks each expected file against the extractor
  run on the skill's fixtures through the real gateway. `URMP_WRITE_EVAL_EXPECTED=1` rewrites
  them for review, like fixture outputs (ADR-028). The extractor is held to the recordings by
  the fixture cases and to the seeded org by the live golden test, so an expected file that
  drifts from it is stale. Ids carry a tenant, so evals run as `EVAL_TENANT` (`eval`).
- **Graders and gate** (`urmp_control.evals`, provider- and model-neutral):
  - **Field score.** Output and expected output are flattened to leaf paths. Lists of objects
    with unique ids are keyed by id, so record order does not matter; other lists are keyed by
    position. A missing field, an invented field and a wrong value each count once.
    Accuracy is the matched leaves divided by all leaves.
  - **Schema validity.** A case is valid only when the agent's own submission was accepted
    (the output schema plus the agent's validators). A fallback output is the extractor's work,
    so it scores zero.
  - **Report.** One report per agent:
    - schema validity over the cases;
    - field accuracy pooled over every field of every case;
    - the gate (validity 1.0 and accuracy at or above the target);
    - one problem line per failing case.
  - **What a raised error means.** Model failures already end in the agent's fallback. The only
    agent outcome that raises is a fallback that cannot produce an output (`EXTRACTION_FAILED`),
    and that fails its case. Anything else stops the run rather than being graded as a
    regression: an outage, a missing key, a broken setup. An early version graded a missing
    API key as three failed cases, which the eval run showed.
- **Running the eval set** (`tests/eval_rig.py`):
  - The real gateway and the real ADO tools serve the skill's own recordings. A request nobody
    recorded gets a 404, which the agent sees as `NOT_FOUND`. Looking for more than exists is
    part of what is evaluated.
  - The agent runs on the pack's prompt. Each case gets its own run, so cases do not share a
    budget.
  - Unit tests run the harness with a scripted model.
  - `tests/evals/` runs it with the profile's real model, under a new `eval` pytest marker that
    is skipped unless `URMP_EVALS=1`:
    `URMP_EVALS=1 GEMINI_API_KEY=... uv run pytest -m eval`. `URMP_EVAL_PROFILE` picks another
    profile.
- **The repo skill's eval set.** Three projects of the seeded org, chosen for their differences:
  - a disabled repository with both a project wiki and a code wiki;
  - a project wiki only;
  - no wiki.

  The last two projects' recordings move into the skill's fixtures, with reviewed outputs. The
  skill pack is now 0.4.0, so `entity_agent@1` is released (ADR-032).
- **The pack name check** (`test_mapping_pack`) skips `evals/` as it skips `fixtures/`, since
  both hold data from the seeded org. Eval files get the same no-real-email check as fixtures.

## Consequences
- **Not verified with a real model.** Whether `entity_agent@1` on the profile's `fast` model
  passes the gate is unknown until the eval suite runs with a key. Without one, it stops at the
  first model call with `SECRET_NOT_FOUND`. Everything before that call was run.
- **Not built, each with its agent:**
  - the identity, unknowns, mapping, plan-review and remediation datasets;
  - the evidence grader (no output contract has evidence yet);
  - the LLM judge (no output has free-text explanations yet);
  - the "widens access" gate (it needs the Phase 8 access engine).

  The harness has a place for each: a grader adds to a case result, and a gate condition adds
  to the report.
- **No CI.** "Runs on every prompt, model or skill change" needs CI, which is outside POC scope.
  The suite is run by hand.
- **Phase 4 exit criteria are not met.**
  - Only the entity agent has a template instance, a prompt v1, an eval set and a fallback.
  - A run with Bedrock disabled needs the discovery and planning workflows (Phase 5 on).
  - What is proven for the entity agent: when the model is blocked, invalid or over budget, the
    fallback gives the extractor's records, flagged `fallback` with its reason.
- **Agent-level datasets need a home.** Datasets for agents that do not work on one skill (plan
  review, remediation) do not fit a skill folder. Where they live is decided with the first one.
