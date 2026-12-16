# ADR-052: Mapping Agent

## Status
Accepted

## Context
Doc 10, 8.2 (`propose_mapping`): for an item no deterministic rule maps, the Mapping Agent
proposes a canonical form and a GitHub lowering, with caveats, confidence and evidence; the
proposal is unverified. A proposal under 0.85 confidence, or emulated, must pass sandbox
validation (Phase 11) before a plan may use it, and until then the plan shows a pending rule.

The doc's example is Platform's reserved-names push policy. Our pack has had a deterministic
rule for it since batch 2 (ADR-047), and a live run of the seeded org leaves the mapping queue
empty. Unmapped items also live in two places:
- the 8.1 queue (ADR-051);
- records a map's unmapped form makes (branch policies whose type no rule knows).

The team chose (8.2 questions):
- test and demonstrate on a copy of the pack without that rule, the doc's case;
- the agent takes queued items and unmapped records;
- the canonical model validates each proposal, it is stored, and a human decides;
- GitHub's capabilities come from a GitHub ruleset target skill, not from the prompt.

## Decision
- **One input, the queue:**
  - an item a map's unmapped form records is now queued too, with its record's id;
  - every queued item carries the arguments of the call that returned it (its project) and what
    the rules that matched built (its scope, its enforcement), so the agent proposes from the
    same facts the maps had;
  - `find_unmapped` reads the `unmapped` items still `queued`. `mapping_failed` items are bugs in
    a map and do not go to the agent;
  - the entity sub-agent's fallback fails only on an item no record holds.
- **Target skill `github/code.ruleset` 0.1.0:**
  - what rulesets carry: levels, branch, metadata and push rules;
  - how canonical policies lower;
  - what GitHub cannot carry: reserved names only by emulation, case enforcement not at all;
  - its similarity spec for the reconciler.

  It grants no tools yet; the Target Supervisor (9.1) adds the ruleset reads.
- **The Mapping Agent** (`mapping_agent@1`, reasoning model, one per unmapped item):
  - It holds no tools. Its context is its prompt plus the target skills of the item's domain.
  - The task gives the item's canonical type and JSON schema, and quotes the source item, call
    and emitted fields as untrusted data.
  - It submits a `MappingProposal`: signature, proposed canonical fields, GitHub lowering (rule,
    level, target), lowering kind, caveats, confidence, evidence, reason.
  - The proposed form must validate as the item's canonical type, with a stand-in id. A form the
    model refuses is sent back once.
  - Fallback: a gap with no form, which leaves the item to the human.
- **Activity `propose_mapping`:** saves each proposal once, keyed by the item's id. The queue
  item moves to `proposed`; a retry returns the saved proposal, even on a worker whose
  checkpointer never saw the first attempt.
- **Source data stays in the store.** The workflow carries an `UnmappedRef` (id, invocation,
  item key, skill, canonical type, signature), never the source item. The activity reads the
  item from the queue. This keeps Temporal payloads small and source data out of the recorded
  histories, whose guard caught a repository's SSH URL in the first design.
- **The workflow** (patched step `mapping-proposals`, after the unknowns):
  - it proposes for every unmapped item in parallel and tells the story (lowering, GitHub rule,
    confidence, who proposed, caveats);
  - each proposal becomes decision `dec:mapping:<id>`, approve or reject. Approve is the default
    when a form was proposed; reject is the default for a gap;
  - an approved proposal that is emulated or under 0.85 confidence is a `pending_rule`, waiting
    for the sandbox; otherwise it is `approved`. `DiscoveryResult.mappings` holds each with its
    status.
- **Never written back:** an approved proposal does not change a map. Turning it into a rule is
  the rule library's learning loop (sandbox, then human approval), Phase 11.

## Consequences
- **Verified with the scripted model** on the pack without `push_policy#reserved_names`:
  - Platform's policy is queued with its project scope;
  - the agent proposes the doc's path restriction globs (emulated, 0.78), reading the GitHub
    skill of the code domain;
  - the human approves, and it becomes a pending rule.
- **A proposal for the wrong type falls back:** with the disabled-repository test pack, the
  scripted form does not fit a repository, so the fallback leaves a gap that is rejected by
  default.
- **The catalog's fallback** is now "lowering gap; a human decides". The earlier "and a
  checklist item" waits until a gap needs an operator's input.
- **Replay:** history set `2026-12-08-proposals` holds an approved mapping and a rejected gap.
- **The run waits** for the mapping decisions, as for any decision in WF1. A seeded-org run asks
  none, since every item maps.
