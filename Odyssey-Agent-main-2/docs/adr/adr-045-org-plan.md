# ADR-045: Org plan, domain catalog and the run's story

## Status
Accepted

## Context
Doc 10, 7.2 gives the Org Supervisor's output for our org: eleven domains in four orders, the
entities of each, `depends_on`, and a `skipped` list with reasons (an unused domain, an entity
the POC's auth cannot read, a project the topology decision excluded). Until now `plan_domains`
was a catalog fallback: every source skill's domain in one order, no AI, no skips.

`skills/providers/azure-devops/api-coverage.yaml` already classifies every ADO REST API group
(372): 84 entity, 73 evidence, 35 bulk, 10 GEI, 42 gap and 128 not needed.

The team chose (7.2 questions):
- **Domains:** all eleven are planned. Skills are added domain by domain after this section.
- **Hierarchy:** comes from the pack's data and from the agent, and a human approves it.
- **Org Supervisor:** decides the flow of the migration and asks for approval.
- **Skips:** each skip the agent proposes is a decision.

The team also asked to see the agents' reasoning: their reasons were stored but shown nowhere.

## Decision
- **Domain catalog as data:** `skills/providers/{provider}/domains.yaml` lists each domain's
  order, `depends_on` and entities, and each entity the API groups it reads. A dependency must
  run in an earlier order.
  - `catalog_problems` checks the catalog against `api-coverage.yaml`. Every source group is an
    entity, bulk or evidence group of the same domain, and every entity group is read by some
    catalog entity. A unit test runs it on the real pack, so nothing worth migrating can be left
    out of the plan.
  - The Azure DevOps catalog has 12 domains (doc 10's eleven plus quality) and 57 entities.
    Names follow the POC's golden coverage (`knowledge.wiki`, not project-wiki and code-wiki).
  - Org policies have no REST group, and LFS objects move with the repository, so neither is a
    catalog entity.
  - The control worker refuses to start when a source skill's entity is not in the catalog.
- **Coverage:** an entity is covered once the pack has a source skill `{domain}.{entity}`. Only
  domains with a covered entity are planned. Uncovered domains and entities are listed in the
  plan's `skipped` with "no skill in the pack yet", next to the projects the topology decision
  excluded.
- **Org Supervisor:** on the reasoning model, prompt `org_supervisor@1`.
  - **Input:** `OrgEvidence`: the catalog's coverage, the run's project facts from the topology
    reads (with their ledger refs), and the excluded projects.
  - **Output:** `OrgProposal` (schema `discovery.org_proposal`): an order and reason per planned
    domain, the skips it proposes, each citing evidence, and a summary.
  - **Checks:** they refuse a missing or extra order, an order that puts a domain before a
    planned dependency, a skip of something not planned, and a cited ref the evidence does not
    hold. A refused proposal is sent back once.
  - **Fallback:** the catalog's order, with no skips.
- **Plan contract:** `DomainPlan` keeps its shape and gains optional fields, so stored plans and
  recorded payloads still load:
  - each task's `entities`, `depends_on` and `reason`;
  - the plan's `catalog_order`, `proposed` skips, `skipped` and `summary`.
  - `decide(use_catalog, skips)` applies the answers. It is pure and lives in the contract.
- **Workflow (patched `domain-hierarchy`, after `plan_domains`):** decisions are asked together:
  - `dec:domains`: `approve` (the proposed hierarchy, the default) or `catalog`. Its question
    is the plan's story.
  - `dec:domains:skip:{kind}:{target}` for each proposed skip: `keep` (the default) or `skip`.
    Keeping is the default because a skip leaves part of the org undiscovered.

  `record_domain_plan` stores the decided plan under `org-decided`, beside the proposal under
  `org`. An abort while the decisions wait ends the run with its plan and no domains.
- **The run's story:** each step adds plain lines naming who decided and why: a rule, an agent
  (AI) with the reason it gave, a fallback with its reason, or a human with the answer.
  - The lines are built from step outputs only (`temporal/story.py`), so the workflow stays
    deterministic.
  - They are the run's current details in the Temporal UI, the `story` query, and
    `urmp-control explain`.
  - Each activity and child workflow also has a summary, so the UI's timeline names each step
    and whether AI is involved.
  - Summaries and current details are metadata. Every recorded history still replays.

## Consequences
- **Verified live on 2026-12-07** on the seeded org with Gemini. The Org Supervisor kept the
  catalog order for `code`, proposed no skips, and explained why. The story showed every step's
  reasoning, including the Topology Agent's counts and the domain supervisor's reason per project.
- **Every run asks one more decision.** `dec:domains` comes after the target foundation. The
  local demo script takes each decision's default.
- **The plan now orders one domain.** The pack covers only `code.repo`. Each new skill is planned
  without code changes, and the catalog says which entities are still missing. Doc 10's hierarchy
  appears as skills are added domain by domain, starting with the POC's 16 golden entities.
- **No probes for skips yet.** The agent can only cite the topology facts: repositories, commits,
  pipelines, work items and people. A skip such as "quality: 0 test plans" needs a probe the
  catalog does not declare yet, so the agent cannot propose it.
- **History set `2026-12-07-org-plan`** (20 scenarios) records the new step. Every older set
  still replays.
