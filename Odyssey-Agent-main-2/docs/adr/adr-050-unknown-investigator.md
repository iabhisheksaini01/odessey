# ADR-050: Unknown Investigator

## Status
Accepted

## Context
Doc 10, 7.4 names two unknowns in the seeded org:
- a status policy, `sonarcloud/quality-gate` on Payments, whose producer nobody recorded;
- a pipeline task, `SonarCloudPrepare@1`, which waits for the CI/CD skills.

A required check that nothing posts on GitHub blocks every pull request, so the producer must be
known before the policy is lowered. Canonical `required_check` names its producer;
`external_status` has a genre and a name, but no producer.

The team chose (7.4 questions):
- the investigator classifies with evidence, and a human confirms;
- it runs before 8.1, and shares the agent-under-a-skill wiring the Mapping Agent (8.2) needs.

## Decision
- **Unknowns are skill data.** A skill's front matter may declare `unknowns`: a kind, match
  predicates over the skill's canonical records (as in a map rule's match), and the question the
  investigator must answer. The pack check validates the predicates. Only a skill with canonical
  records may declare them.
  - `code.repo-policy` 0.2.0 flags `rule.kind: external_status` as `status-producer`.
  - Its SKILL.md gains an Unknowns section: which read answers which classification.
- **Finding unknowns** (activity `find_unknowns`, rule, no AI): every source skill with rules
  reads its stored records back (`find_records`) and matches them. The unknown's id is a hash of
  record id and kind, so a retry finds the same ones.
- **The Unknown Investigator** (`unknown_investigator@1`, fast model, catalog node
  `investigate_unknown`, one per unknown):
  - It runs with the read grants of the unknown's skill: an agent token is minted for that
    skill, as for the entity sub-agent. `code.repo-policy` grants `ado.extensions.list_installed`
    as evidence; its extractor does not call it.
  - The record reaches the model as quoted data.
  - It submits an `UnknownFinding`: a classification (extension, pipeline, external service, no
    producer, unclear), the producer for the first three, evidence lines, and a reason.
    Every classification but unclear cites evidence.
  - Each evidence line must start with one of the skill's read tools. A line naming any other
    source is sent back once.
  - Fallback: unclear, which leaves the question to the human.
  - It never writes and never maps.
- **Agent context:** `compile_agent_context` takes an optional named output. The agent then
  holds the skill's tools and instructions but submits that contract, and its prompt must name
  it.
- **The workflow** (patched step `unknown-investigation`, after the discovery rounds):
  - it finds the unknowns, investigates them in parallel, and tells the story: each
    classification, its producer, who classified it (AI or fallback), and the evidence;
  - each finding becomes decision `dec:unknown:<id>`, confirm or reject. Confirm is the default
    for a classified finding; reject is the default for an unclear one, since it has nothing to
    confirm;
  - the run waits for the answers, as for any decision. `DiscoveryResult.unknowns` holds the
    findings; the decisions are among the answers.
- **Saved once:** each investigation is saved as the agent's output, keyed by the unknown's id.
  A retried activity returns it and asks the model nothing again, even on a worker whose
  checkpointer never saw the first attempt.

## Consequences
- **Verified with the scripted model:** the full pack's run finds the seeded status policy, and
  the investigator reads the installed extensions through the real gateway tool and names
  `SonarSource.sonarcloud`. With the model refused, the finding is unclear and the decision
  defaults to reject (`test_control_worker`).
- **Test LLM guard:** the fakes' input limit went from 10,000 to the profiles' 200,000
  characters. An agent with a skill's tools and instructions needs more.
- **Replay:** history set `2026-12-08-unknowns` holds the new step, with a confirmed finding.
- **What a confirmed finding changes comes later.** The Mapping Agent (8.2) and the policy
  lowering read it. Until then, it is recorded with the human's answer.
- **The pipeline task case** needs the CI/CD skills (batch 3). A pipeline skill declares its own
  unknown rule then; no engine change is needed.
