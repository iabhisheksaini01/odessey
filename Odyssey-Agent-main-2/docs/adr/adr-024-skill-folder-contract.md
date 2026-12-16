# ADR-024: Skill folder contract and argument limits

## Status
Accepted

Amended by [ADR-031](adr-031-agent-catalog-and-entity-agent.md) and
[ADR-034](adr-034-agent-eval-harness.md).

## Context
Doc 10 (3.1) defines a skill as a folder (`SKILL.md`, `schema.json`, `tools.yaml`, `fixtures/`,
`evals/`), lists the front-matter fields and gives two examples: a source ACL skill and a GitHub
ruleset target skill. It leaves several things open:

- How a skill is named in a caller token (`CallerContext.skill`) and where its folder sits. The
  ruleset example puts the skill at `providers/github/ruleset` with `entity: ruleset`, while
  `skills/README.md` and the source examples use a domain folder and a dotted entity.
- How `schema.json` relates to the canonical catalog in `urmp-contracts`.
- Who enforces the argument limits in `tools.yaml`, and what an unset argument means.

The gateway already checks that an agent calls only tools in its skill (ADR-011, ADR-021), but
it is given an empty skill map at startup; loading the pack into the gateway is 3.3.

## Decision
- **Layout and names.** A skill lives at `skills/providers/{provider}/{domain}/{name}/`. Its
  `entity` is always `{domain}.{name}`, for source and target skills alike, so the ruleset skill
  is `providers/github/code/ruleset` with `entity: code.ruleset`. The loader rejects a folder
  that does not match its front matter. A skill's ref, as tokens carry it, is
  `{provider}/{entity}@{version}`, for example `azure-devops/code.repo@0.1.0`.
- **Front matter.** `urmp_contracts.skills.SkillFrontMatter` validates it with unknown fields
  refused. A skill needs `extract_mode` (source), `similarity` (target) or both. A skill with
  `extract_mode` needs `unreadable_policy`; `checklist` is the only value the plan defines, so
  it is the only one accepted. A source skill's body must have the four sections `What exists`,
  `How to extract`, `Gotchas` and `Output contract`. An `agentic` skill needs at least one file
  in `evals/`.
- **Generated schemas.** A new optional field, `canonical`, names the catalog entity the skill
  outputs. Its `schema.json` is then generated from that type, not written by hand:
  `{"$schema": draft 2020-12, "$id": "urmp:skills/{provider}/{entity}", "version", ...}` around
  `{"records": [...]}`. Records sit under one key because `submit_result` (3.4) takes an
  object. `urmp-contracts export-skill-schemas --skills skills` writes them, `--check` fails when
  one is out of date, and the loader refuses a stale one. A skill without `canonical` keeps a
  hand-written schema, which must be an object schema with the right `$id` and `version`.
- **Argument limits.** A `tools.yaml` grant may limit arguments with `enum` and/or `pattern`.
  `enum` matches type and value (`true` does not match `1`). `pattern` must be anchored with `^`
  and `$` and must compile. The gateway checks the limits after argument validation, before the
  scope check, on every call by an agent caller, using the read grants of the agent's skill.
  A limited argument that is missing or null is denied. A denial is `AUTHZ_DENIED`, is written
  to the ledger like any refusal, and does not echo the value. Workers and services are not
  checked: their authority is the approved plan hash and their role.
- **First skill.** `skills/providers/azure-devops/code/repo` (deterministic, `canonical:
  repository`, read tools `ado.git.list_repos` and `ado.git.get_repository`). Repo-level tests
  load every skill in the pack, check that each granted tool exists with the right role and that
  each limited argument is a real input of that tool, and check that generated schemas are
  current.

## Consequences
- The ACL skill from the plan waits for the security, identity and graph read tools. The GitHub
  ruleset skill waits for the GitHub toolbox. Both fit this contract unchanged.
- The repo skill has no `parent` until a project skill exists.
- The repo skill's fixtures are copies of `tests/fixtures/ado` until the 3.5 recorder writes
  fixtures per skill; a test keeps the copies byte-equal. Expected normalized output comes with
  the 3.2 mappings.
- The gateway still starts with an empty skill map (`app.py`), so agent callers are refused
  until 3.3 loads the pack at startup. The limits are enforced from that point with no further
  gateway change.
- If Gemini's structured output rejects `$id` or `version` in a schema, 3.4 strips them when it
  builds the request; the file keeps them.
- `skills/VERSION` stays 0.1.0: this is the first content of the pack.
