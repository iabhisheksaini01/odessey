# ADR-078: Failure handling and rollback during execution

## Status
Proposed

## Context
Doc 10, 12.4 lists how execution handles failures. Several rows were already in place:
- A failed operation waits for a human: run it again, skip it or escalate it (ADR-068).
- An ambiguous write is read back by the gateway before anything is sent again (ADR-016).
- A failed GEI import keeps its log and failure reason, and a human's retry starts a new
  migration (ADR-070).
- The LFS push compares the object ids and sizes on both sides and names what is missing, and
  pushing again is safe (ADR-070).

Three rows were not:
- A manifest mismatch offered "run it again", which cannot help: the arguments are rebuilt the
  same way each time.
- Rollback before cutover: each create stores its compensation (ADR-067), but nothing runs it.
- A GEI retry finds the repository the failed import left behind.

The user decided on 2026-12-13:
- One approver starts a rollback, with a reason.
- A rollback covers the whole execution, or every level from N up.
- Teams and invitations get delete tools, so their creates can be undone. Custom property
  definitions stay and are listed.
- A GEI retry deletes the repository the failed import left, then imports again under the same
  name.

## Decision
- **Manifest mismatch:** the failure decision offers skip or escalate only, and says that a fix
  needs a new plan. The operation outcome carries the tool error code, so the workflow decides
  from the code, not from the message text. Other critical codes (`AUTHZ_DENIED`,
  `SCOPE_DENIED`) can still be run again: a human may fix a permission in between.
- **Only what this run created is undone.** A write that found its object already there
  updates it, and a rollback must never delete it. The gateway records, per operation, whether
  the provider answered `201 Created` during the write. The rollback undoes an operation only
  when that record says it created the object.
- **Rollback is a plan of its own.** The gateway accepts writes only from an approved manifest,
  so the rollback is one too, of kind `rollback`:
  - one operation per succeeded create in scope that has a compensation and created its object;
  - the compensation's tool and arguments, as sealed with the plan;
  - dependencies reversed: undoing A waits for undoing every operation that needed A;
  - executed by `ExecuteLevels` from the highest level down, with the same failure decisions,
    idempotency, read-back and audit.
  The approver who starts it is its approver; their reason is recorded on it.
- **Before cutover only.** Compensations are allowed before cutover. Cutover is not built yet;
  once it is, a rollback of a run that has cut over is refused.
- **Delete tools** `github.teams.delete`, `github.orgs.cancel_invitation` and
  `github.hooks.delete`, each with a dry run and a read-back, each a no-op when the object is
  already gone. The team, invitation and webhook skills name them as their compensation.
- **GEI retry:** on a human's retry, when the migration this job started ended in failure, the
  job deletes the repository now under that name, then starts a new migration under the
  approved name. The job's start refuses a name that exists, so what is there was made by the
  failed import. A successful migration is never replaced.
- **Operator commands:** `urmp-control rollback --run-id <run> --from-level <n> --reason <why>
  --as <approver>`; `execution --rollback` and `decide --rollback` show and answer the
  rollback's own execution.

## Consequences
- An object someone else made, or one that existed before the run, survives any rollback.
- A rollback is audited and resumable like any execution; a delete that fails waits for a
  human.
- Custom property definitions and the org settings changed at L1 are not undone; the rollback
  report lists them.
- One more column on the gateway's operation record.
