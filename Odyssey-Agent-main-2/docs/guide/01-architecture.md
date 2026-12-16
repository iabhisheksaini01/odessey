# 01: Architecture

What runs, where it runs, and which package owns it.

---

## The processes

On a laptop, six processes and five containers make up Odyssey.

```
  browser (Odyssey UI, :5173)           operator terminal (urmp-control CLI)
        │  HTTP JSON                              │
        ▼                                         ▼
  ┌──────────────┐                        ┌──────────────┐
  │  run API     │  urmp-control api      │  CLI         │
  │  :8710       │                        │              │
  └──────┬───────┘                        └──────┬───────┘
         │  start / signal / query workflows      │
         ▼                                        ▼
  ┌───────────────────────────── Temporal :7233 ──────────────────────────────┐
  │   workflows: WF1_DiscoverPlanOrg · DiscoverDomain · WF2_ExecuteLevels ·    │
  │              ApplyEntityBatch · WF2_RollbackExecution · rule workflows     │
  └──────────────────────────────┬─────────────────────────────────────────────┘
                                 │  tasks on the profile's queue
                                 ▼
                       ┌────────────────────┐        ┌───────────────┐
                       │  control worker    │───────►│ model provider│  (agents only,
                       │  urmp-control      │        │ via LLM gateway│   through urmp_control.llm)
                       │  worker            │        └───────────────┘
                       └─────────┬──────────┘
                                 │  MCP tool calls, with a caller token
                                 ▼
                       ┌────────────────────┐   bulk jobs   ┌───────────────────┐
                       │  MCP gateway :8700 │──────────────►│ job runner        │
                       │  urmp-gateway serve│               │ urmp-gateway jobs │
                       └─────────┬──────────┘               └─────────┬─────────┘
                                 │  the only door                     │
                    ┌────────────┴────────────┐                       │
                    ▼                         ▼                       ▼
             Azure DevOps (read)        GitHub (read + write)     object store
```

| Process | Command | Port | Job |
|---|---|---|---|
| Run API | `urmp-control api` | 8710 | JSON for the browser; same operations as the CLI |
| Control worker | `urmp-control worker` | none | runs workflows, activities, engines and agents |
| MCP gateway | `urmp-gateway serve` | 8700 (`/mcp`) | every provider call |
| Job runner | `urmp-gateway jobs` | none | bulk reads and imports |
| UI server | `Odyssey-UI/serve.sh` | 5173 | static files for the browser |
| CLI | `urmp-control <command>` | none | the operator's terminal |

| Container | Port | Holds |
|---|---|---|
| Postgres | 5432 | `control.*` and `gateway.*` tables; pgvector for rule search |
| Temporal (+ UI) | 7233 (+ 8233) | workflow state and history |
| Redis | 6379 | rate budgets and the idempotency cache |
| Object store | 9000 | bulk snapshots and large tool results |
| OTel collector + Jaeger | 4317 / 16686 | traces |

---

## The packages

```
                    ┌────────────────────┐
                    │  urmp-contracts    │   models, settings, ids, errors, hashing
                    └─────────┬──────────┘
          ┌───────────────────┼────────────────────┐
          ▼                   ▼                    ▼
  ┌───────────────┐   ┌───────────────┐    ┌───────────────┐
  │ urmp-gateway  │   │ urmp-control  │    │ urmp-worker   │
  └───────┬───────┘   └───────┬───────┘    └───────┬───────┘
          │                   │                    │
          └────────────► urmp-secrets ◄────────────┘
```

Deployable packages never import each other. They share code only through `urmp-contracts`
(and the gateway, the worker and the control plane's LLM gateway also through `urmp-secrets`). See [06-dependencies.md](06-dependencies.md).

### urmp-control, inside

| Folder | Layer | What is in it |
|---|---|---|
| `temporal/` | workflow | `workflows.py` (WF1), `execution_workflow.py` (WF2), `rule_workflow.py`, activities, `worker.py` |
| `engines/` | domain | pure decisions, no I/O: `dag.py`, `reconcile.py`, `access.py`, `identity.py`, `waves.py`, `seal.py`, `rollback.py`, `mapping/` |
| `agents/` | agent | LangGraph agents: topology, org and domain supervisors, entity, investigator, mapping, identity, plan reviewer, scenario writer |
| `llm/` | gateway | the only place a model is called; budgets and structured output |
| `storage/` | adapter | Postgres stores and SQL migrations (`storage/sql/0001…0030`) |
| `runs.py` | application | run operations shared by the CLI and the API |
| `api.py` | interface | the FastAPI run API |
| `cli.py` | interface | the `urmp-control` command |

Dependencies point inward: interface → application → engines. **Engines never import httpx,
Temporal, LangGraph or a provider SDK.** That is what makes them testable without services.

### urmp-gateway, inside

| Folder | What |
|---|---|
| `pipeline/` | the steps every call passes: authn, authz, scope, idempotency, credentials, rates, shaping, ledger, redaction |
| `toolboxes/ado/`, `toolboxes/github/` | the tools: one function per provider call |
| `registry.py` | which tools exist, read or execute, from the skill pack's `tools.yaml` |
| `jobs.py`, `runner.py` | bulk jobs |
| `mcp_server.py`, `app.py` | the MCP server over Streamable HTTP |

---

## Where knowledge lives

Code holds **how** to do things. The skill pack holds **what** each object is.

| Kind of knowledge | Where |
|---|---|
| What a repository, team or ruleset is, and how to read it | `skills/providers/<provider>/<domain>/<entity>/` |
| How a source object maps to the canonical model, and on to the target | `skills/mappings/ado__canonical/`, `skills/mappings/canonical__github/` |
| Reusable fixes learned from past runs | `skills/rules/` |
| Agent prompts, versioned | `skills/prompts/<agent>/v<n>.md` |
| Level names, class names, decision option texts | `skills/plan/catalog.yaml` |
| Which org, which people, which limits | a profile, `config/profiles/<name>.yaml` |

Details in [03-skills.md](03-skills.md).

---

## Who may do what

Every caller of the gateway has a **principal**. The gateway checks it on every call.

| Principal | Example | May call |
|---|---|---|
| agent | the entity agent for `code.repo` | only the read tools its skill grants |
| `service:` | `service:resolver`, `service:identity` | read tools |
| `worker:` | `worker:execute`, `worker:foundation` | execute tools, only with an approved manifest hash |
| `user:` | `user:poc-operator` | through the run API or CLI, by role |

People get roles in the profile: `operator` (starts runs, chooses scope, executes), `approver`
(answers decisions, approves plans), `rule_approver` (approves learned rules). See
[04-decisions-and-approvals.md](04-decisions-and-approvals.md).
