# 02: API contracts

Three ways in: the **run API** (for the browser), the **CLI** (for the terminal), and the
**gateway** (for code that talks to providers). The run API and the CLI call the same functions
in `urmp_control/runs.py`, so a run started in one can be finished in the other.

---

## 1. The run API

- **Code:** `packages/urmp-control/src/urmp_control/api.py` (FastAPI).
- **Start:** `urmp-control api --profile <profile> --origin http://localhost:5173`
- **Address:** `127.0.0.1:8710`, the loopback address only. There is no sign-in yet (ADR-079), so
  it must not be exposed beyond the machine.
- **Docs:** Swagger at `/docs`, ReDoc at `/redoc`, the OpenAPI file at `/openapi.json`.

### Endpoints

| Group | Method | Path | Does |
|---|---|---|---|
| setup | GET | `/api/profile` | source, target and roles of the profile (never a secret) |
| setup | GET | `/api/catalog` | names of levels, classes, entities, and what each decision option does |
| runs | POST | `/api/runs` | start WF1; returns `run_id` (202) |
| runs | GET | `/api/runs/{run_id}` | status, progress, story, result |
| decisions | GET | `/api/runs/{run_id}/decisions` | open decisions, each with its title and option texts |
| decisions | POST | `/api/runs/{run_id}/decisions/{decision_id}` | answer one decision |
| decisions | GET | `/api/runs/{run_id}/checklist` | checklist items for the operator |
| scope | GET | `/api/runs/{run_id}/scope` | what can move, and what is left out |
| scope | PUT | `/api/runs/{run_id}/scope` | leave objects out (operator, while `dec:scope` is open) |
| plan | GET | `/api/runs/{run_id}/plan` | the sealed plan waiting for approval |
| plan | GET | `/api/runs/{run_id}/operations` | every planned write, by level |
| plan | POST | `/api/runs/{run_id}/plan/approve` | approve or send back (approver) |
| execution | POST | `/api/runs/{run_id}/execute` | start WF2 (202) |
| execution | GET | `/api/runs/{run_id}/execution` | status and waiting decisions; `?rollback=true` for the rollback |
| execution | POST | `/api/runs/{run_id}/rollback` | undo what the execution created (202) |

### Request bodies

Every body is a Pydantic model that refuses unknown fields. Every write names who acts in `by`.

```jsonc
// POST /api/runs
{ "by": "user:poc-operator", "run_id": null }            // run_id empty → run_MMDDhhmmss

// POST /api/runs/{run_id}/decisions/{decision_id}
{ "choice": "invite", "by": "user:poc-approver", "reason": null, "rollback": false }

// PUT /api/runs/{run_id}/scope
{ "by": "user:poc-operator", "reason": "phase two",
  "left_out": [ { "entity": "code.repo", "key": "[\"legacy-billing\"]" } ] }

// POST /api/runs/{run_id}/plan/approve
{ "manifest_hash": "sha256:…", "by": "user:poc-approver",
  "choice": "approve", "reason": null, "acknowledged": [] }

// POST /api/runs/{run_id}/execute
{ "by": "user:poc-operator", "entities": [], "targets": [] }   // empty → everything

// POST /api/runs/{run_id}/rollback
{ "by": "user:poc-approver", "reason": "wrong org", "from_level": 0 }
```

### Errors

Every error is `{"error": "<one sentence>"}`.

| Status | When |
|---|---|
| 400 | invalid body (names the field), or a rule refuses (for example, no approved plan) |
| 404 | Temporal does not know the run or execution |
| 409 | the workflow refused the update, or failed |
| 502 | Temporal did not answer |

---

## 2. The CLI

`urmp-control <command> --profile <profile> …` runs the same operations as the API, plus the rule
library and worker commands. `urmp-control --help` lists them all.

| Stage | Commands |
|---|---|
| Run | `discover`, `pending`, `explain`, `decide`, `checklist`, `answer`, `pause`, `resume`, `abort` |
| Plan | `plan`, `approve-plan` |
| Execute | `execute`, `execution`, `rollback` |
| Rules | `validate-rule`, `scenario`, `approve-scenario`, `validation`, `rule`, `approve-rule`, `seed-rules`, `promote-rule`, `revalidate-rule` |
| Services | `api`, `worker`, `profile` |

---

## 3. A gateway tool call

Code never calls Azure DevOps or GitHub directly. It sends a **tool call** to the MCP gateway
(`urmp-gateway serve`, `http://127.0.0.1:8700/mcp`) with a caller token.

### The request

```jsonc
ToolCall = {
  "tool": "github.repos.create",          // provider.area.action
  "args": { "org": "…", "name": "…" },
  "caller": {
    "run_id": "run_1214090507",
    "tenant": "urmp-poc",
    "principal": "worker:execute",        // who is calling
    "role": "execute",                    // read | execute
    "skill": null,                        // set for agents: which skill they act for
    "manifest_hash": "sha256:…",          // writes: the approved plan
    "operation_id": "op_…",               // writes: which line of that plan
    "dry_run": false
  }
}
```

### The answer

```jsonc
ToolResult = {
  "status": "ok",                         // ok | error
  "data": { … },                          // small results inline
  "artifact": null,                       // large results: a reference into the object store
  "error": null,                          // { code, message, retryable, retry_after_seconds }
  "rate": { … },                          // remaining provider budget
  "ledger_id": "…",                       // the row in gateway.tool_calls
  "created": true                         // a write made a new object (rollback may undo it)
}
```

### What the gateway does with each call

`packages/urmp-gateway/src/urmp_gateway/pipeline/handler.py`, in order:

```
 1-2  authenticate the caller token
 3    authorize: is this principal allowed this tool? (agents: only their skill's read tools;
      writes: only with a manifest hash whose operation has these exact arguments)
 4    validate the arguments against the tool's schema
 5    scope: is the org / project inside the profile's allowed scopes?
 6    idempotency: a write already done returns its first result, not a second write
 7-8  per provider request: rate budget and credentials (resolved only here)
 9    dry run: return the exact request instead of sending it
 10   call the provider
 11   shape the response: inline, or into the object store if large
 12   ledger: a row in gateway.tool_calls; a "started" row before each write is sent
```

### Error codes

`AUTHZ_DENIED`, `SCOPE_DENIED`, `SCHEMA_INVALID`, `MANIFEST_MISMATCH`, `NOT_FOUND`, `CONFLICT`,
`PRECONDITION_FAILED`, `PROVIDER_REJECTED`, `RATE_LIMITED`, `AMBIGUOUS_WRITE`,
`CRITICAL_PARTIAL_WRITE`, `UNREADABLE`, `ACTIVITY_TIMEOUT`. Each says whether it is
**retryable**; a retryable one may carry `retry_after_seconds`.
