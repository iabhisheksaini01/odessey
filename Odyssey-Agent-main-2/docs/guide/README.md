# Odyssey: Documentation

Odyssey moves a whole organization from one version-control platform to another: people, teams,
permissions, repositories with their history, branch rules, webhooks and organization settings.
Azure DevOps to GitHub is the first pair.

It does this in two halves. First it **reads** everything and builds a **plan**: an exact list of
writes. A person approves that list. Then it **executes** the list, one level at a time, and
checks each write after it is made. Nothing is written to the target before a person approves,
and the source is only ever read.

This folder explains every part of that, in small steps. Each file can be read on its own.

---

## Read in this order

**Start with [00-flow.md](00-flow.md)**: one migration from start to finish, step by step.

| # | File | What it answers |
|---|---|---|
| 00 | [flow.md](00-flow.md) | One migration, end to end: every step, who acts, what is stored |
| 01 | [architecture.md](01-architecture.md) | What runs, where, and which package owns it |
| 02 | [api-contracts.md](02-api-contracts.md) | The run API, the CLI, and a gateway tool call |
| 03 | [skills.md](03-skills.md) | The skill pack: how Odyssey knows each kind of object |
| 04 | [decisions-and-approvals.md](04-decisions-and-approvals.md) | Where people come in: decisions, roles, plan approval |
| 05 | [execution-and-rollback.md](05-execution-and-rollback.md) | How approved writes run, fail, and are undone |
| 06 | [dependencies.md](06-dependencies.md) | Who may import whom, and the outside services |
| 30 | [operations.md](30-operations.md) | Running it on a laptop, logs, tests, known gaps |
| none | [glossary.md](glossary.md) | Every term, in one line |

Deeper material lives next to this folder:

- [`../adr/`](../adr/): why each decision was made (80 records)
- [`../adding-a-source-entity.md`](../adding-a-source-entity.md): the steps to teach Odyssey a new kind of object
- [`../connect-to-the-gateway.md`](../connect-to-the-gateway.md): calling the gateway from an MCP client

---

## The 30-second version

```
                 person starts a run (browser or CLI)
                               │
                               ▼
 ┌──────────────────────── WF1  DiscoverPlanOrg ─────────────────────────┐
 │                                                                        │
 │  check access ─► choose topology ─► read source ─► understand ─► plan  │
 │                                     (per domain)    (unknowns,    (DAG,│
 │                                                      mappings,   waves,│
 │                                                      people,    dry run│
 │                                                      access)    seal)  │
 │         ▲ a person answers each decision the rules cannot settle      │
 └────────────────────────────────┬───────────────────────────────────────┘
                                  │  sealed plan (a hash)
                                  ▼
                     a SECOND person approves the plan
                                  │
                                  ▼
 ┌──────────────────────── WF2  ExecuteLevels ───────────────────────────┐
 │  level 0 ─► level 1 ─► … ─► level 11, each write read back            │
 │  a failed write asks: retry, skip, or hand over                        │
 └────────────────────────────────┬───────────────────────────────────────┘
                                  │
                                  ▼
                 GitHub matches the plan  (or WF2_RollbackExecution undoes it)
```

Every call to Azure DevOps or GitHub, read or write, goes through one door: the **MCP gateway**.

| Part | Package | Does |
|---|---|---|
| Contracts | `urmp-contracts` | The shared models: settings, plans, decisions, errors, ids |
| Gateway | `urmp-gateway` | The only door to the providers: auth, scopes, rate limits, idempotency, ledger |
| Control | `urmp-control` | The workflows, the engines that decide, the agents, the run API |
| Secrets | `urmp-secrets` | Turns `secret://` references into values, for the gateway, the worker and the LLM gateway only |
| Skill pack | `skills/` | Files that describe each kind of object, its tools and its mappings |

---

## Three rules that explain most of the design

**Agents look and propose; tools do the I/O; schemas judge; people approve.** An agent never
holds a tool that writes. Everything an agent proposes is checked against a schema, and every
write needs an approved plan.

**One door.** Only the gateway talks to Azure DevOps and GitHub. It checks who is calling, what
they may call, and that a write is in an approved plan with the same arguments. It records every
call in a ledger.

**Knowledge is files, not code.** A new kind of object is a skill folder (description, schema,
tools, mappings). If adding one needs a change inside an engine, the engine is missing an
extension point.
