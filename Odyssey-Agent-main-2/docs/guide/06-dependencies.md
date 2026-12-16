# 06: Dependencies

Who may depend on whom inside the repo, and which outside services each part needs.

---

## 1. Inside the repo

```
 urmp-contracts              ← every package may import this
     ▲       ▲       ▲      ▲
     │       │       │      │
 gateway  control  worker  cli   ← deployable; never import each other
     │       │       │
     └──► urmp-secrets ◄─┘       ← gateway, worker and the LLM gateway resolve secrets
```

| Rule | Why |
|---|---|
| Deployable packages share code only through `urmp-contracts` | they talk over MCP, Temporal or HTTP, so each deploys alone (ADR-001, ADR-002) |
| Only the gateway, worker and control import `urmp-secrets` | secrets are resolved in the gateway, the worker and the LLM gateway only (ADR-007, ADR-022) |
| `urmp-cli` imports only `urmp-contracts` | it is a thin client |

`tests/unit/test_dependency_boundaries.py` fails the build if any import breaks these rules.
| Engines import no I/O library (httpx, Temporal, LangGraph, provider SDKs) | domain logic stays pure and testable |
| Every model call goes through `urmp_control.llm` | budgets, structured output and the call log live in one place |
| Every provider call goes through the gateway | one door, one ledger |

Each concern has one home, never copied:

| Concern | Home |
|---|---|
| ids, canonical JSON, hashing, plan hash | `urmp_contracts` |
| error codes | `urmp_contracts.errors`, `tool_errors` |
| retry, pagination, rate headers | the gateway toolbox base (`toolboxes/http.py`) |
| secret resolution | the gateway credentials broker, the worker, the LLM gateway |
| authorization, scopes, idempotency, dry run, ledger | the gateway pipeline |

---

## 2. Outside services

| Service | Used by | For | Started by |
|---|---|---|---|
| Postgres (+ pgvector) | gateway, control | `gateway.*` and `control.*` tables; rule search | Docker (`deploy/local`) |
| Temporal | control, API, CLI | workflow state and history | Docker |
| Redis | gateway | rate budgets, idempotency cache | Docker |
| S3-compatible object store | gateway, worker | bulk snapshots, large results | Docker |
| OTel collector + Jaeger | all | traces | Docker |
| Azure DevOps | gateway | the source org, read only | none |
| GitHub (App) | gateway | the target and sandbox orgs | none |
| Model provider | `urmp_control.llm` | agents (named in the profile's `llm:`) | none |

### The tables

| Schema | Tables |
|---|---|
| `gateway` | `tool_calls` (the ledger), `operations` (writes and what they created), `bulk_jobs` |
| `control` | `runs`, `entities`, `entity_sets`, `agent_outputs`, `topology_reads`, `manifests`, `manifest_approvals`, `checklist_items`, `mapping_queue`, `identity_map`, `target_fingerprints`, `reconcile_items`, `plan_operations`, `execution_operations`, `scope_exclusions`, `rules`, `rule_validations`, `rule_validation_runs`, `rule_embeddings`, `llm_calls`, `notifications` |

Migrations run when the gateway and worker start: `packages/urmp-gateway/src/urmp_gateway/storage/sql/`
and `packages/urmp-control/src/urmp_control/storage/sql/`.

---

## 3. Third-party libraries

Pinned in `uv.lock`. A new dependency needs a stated reason in its commit or ADR.

| Library | Where | For |
|---|---|---|
| Pydantic v2 | all | every model at a trust boundary (`extra="forbid"`) |
| temporalio | control | workflows and activities |
| LangGraph | control (agents) | agent graphs |
| FastAPI + uvicorn | control (API) | the run API and its docs |
| MCP SDK | gateway | the MCP server |
| httpx | gateway | provider calls |
| psycopg | gateway, control | Postgres |
