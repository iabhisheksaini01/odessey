# 05: Execution and rollback

How an approved plan is written to GitHub, what happens when a write fails, and how it is undone.

- **Code:** `packages/urmp-control/src/urmp_control/temporal/execution_workflow.py`,
  `engines/execution.py`, `engines/rollback.py`.

---

## 1. The levels

Every operation has a level. A level starts only when the level before it is done, because later
objects need earlier ones (a team must exist before it gets access).

| Level | Name | Writes |
|---|---|---|
| 0 | Organization settings | settings of the GitHub org itself |
| 1 | Organization properties | custom properties repositories are tagged with |
| 2 | Teams and people | teams, members, invitations |
| 3 | Repositories | repositories with history, branches, tags (through GitHub Enterprise Importer) |
| 4 | Team access | which team may do what on each repository |
| 5 | Branch and push rules | rulesets that carry the branch policies |
| 6 | Commit authors | mannequins claimed by the people they stand for |
| 7 | Boards | work items as issues |
| 8 | Wikis | project wikis as repository wikis |
| 9 | Webhooks | webhooks replacing service hooks, created inactive |
| 10 | Pipelines | pipelines moved to GitHub Actions |
| 11 | Decommission | the source made read-only after cutover |

The names come from `skills/plan/catalog.yaml`.

---

## 2. One execution, step by step

```
 POST /api/runs/{id}/execute   (operator)
        │
        ▼
 WF2_ExecuteLevels
 1  prepare_execution: load the approved manifest and its operations
 2  for level in 0..11:
 3     repeat in rounds until every operation of the level is settled:
 4        take the operations whose dependencies have all succeeded
 5        split them into ApplyEntityBatch children (batch_size each, max_batches at once;
          a bulk import gets a batch of its own)
 6        each batch, one write after another:
 7           send it to the gateway with manifest_hash + operation_id
 8           gateway: same arguments as approved? already done? → write once
 9           read the object back; record the outcome
 10 report per level: succeeded, skipped, failed, waiting
```

Each outcome is a row in `control.execution_operations`. The gateway records every call in
`gateway.tool_calls`, and every created object in `gateway.operations` with `created = true`.

### Why a write cannot happen twice

The gateway keys each write by run, operation, target and an arguments hash (idempotency). Sent
again after a restart, it returns the first result instead of writing again.

### Why a write cannot go off plan

The gateway compares each write's arguments with the approved manifest line. A difference is
`MANIFEST_MISMATCH`, and that decision has no retry.

---

## 3. When a write fails

```
 write fails
    │
    ├── retryable (rate limit, 5xx) ──► the activity retries with backoff
    │
    └── not retryable ──► decision dec:exec:<operation>
                              ├── retry     run it again
                              ├── skip      skip it, and everything that needs it
                              └── escalate  hand it to a person outside the run; dependents wait
```

Other levels and independent operations go on; only the failed path waits.

---

## 4. Rollback

`POST /api/runs/{id}/rollback` (approver, with a reason) starts `WF2_RollbackExecution`:

1. `prepare_rollback` takes every operation that succeeded, from `from_level` up,
2. it keeps (does not undo) any operation whose object was there before the run, or whose tool
   has no undo step, and records why,
3. the rest each get an **undo operation** (the compensation written when the operation ran),
   ordered so an object is undone only after everything that needed it,
4. these are sealed into a rollback manifest with its own hash,
5. the same level runner executes it from the **highest level down**, with the same
   retry, skip or escalate decisions on a failure.

Only what Odyssey **created** is undone. Objects that already existed (adopted, or identical)
are left as they are. The source org is never touched.
