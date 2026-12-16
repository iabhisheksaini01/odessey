import logging
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import JsonValue
from temporalio import activity
from urmp_contracts.bulk import BulkJob, is_bulk
from urmp_contracts.envelopes import CallerContext, Role, ToolError
from urmp_contracts.errors import ConfigError
from urmp_contracts.execution import (
    ExecOperation,
    ExecuteInput,
    ExecutionPlan,
    KeptOperation,
    OpOutcome,
    RollbackInput,
    RollbackPrepared,
    RunOperation,
    SettleOperation,
    StagedOp,
)
from urmp_contracts.manifests import RollbackContext

from urmp_control.engines.rollback import rollback_plan
from urmp_control.gateway_client import raise_if_retryable
from urmp_control.snapshots import POLL_SECONDS, wait_for_job
from urmp_control.temporal.activities import DiscoveryActivities, _reported

# Execution's activities (doc 10, 12.2; ADR-068). Each operation is one gateway call as the
# executor, under the approved manifest and the operation's own id, so the gateway admits only
# the approved arguments and body and writes at most once (ADR-016, ADR-067).
logger = logging.getLogger(__name__)
EXECUTOR = "worker:execute"
# Reads a bulk operation's job until it ends (ADR-070).
JOB_READER = "service:execute"


# rerun_failed: a human chose to run this failed operation again (ADR-070).
def executor(
    tenant: str,
    run_id: str,
    manifest_hash: str,
    operation_id: str,
    *,
    role: Role = Role.EXECUTE,
    rerun_failed: bool = False,
) -> CallerContext:
    return CallerContext(run_id=run_id, tenant=tenant, principal=EXECUTOR, role=role,
                         manifest_hash=manifest_hash, operation_id=operation_id,
                         rerun_failed=rerun_failed)  # fmt: skip


class ExecutionActivities(DiscoveryActivities):
    def all(self) -> Sequence[Callable[..., Any]]:
        return (self.prepare_execution, self.execute_operation, self.settle_operation,
                self.prepare_rollback)  # fmt: skip

    # The approved plan's operations as the workflow schedules them, with where each stands;
    # a manifest not approved, or not this run's plan, cannot run.
    @activity.defn(name="prepare_execution")
    async def prepare_execution(self, task: ExecuteInput) -> ExecutionPlan:
        with _reported():
            deps = self.deps
            self._check(task.tenant, task.pack)

            def stopped(why: str) -> ExecutionPlan:
                return ExecutionPlan(manifest_hash=task.manifest_hash, cannot_run=why)

            found = await deps.runs.find_manifest(task.tenant, task.run_id, task.manifest_hash)
            if found is None:
                return stopped(f"run {task.run_id} has no manifest {task.manifest_hash}")
            manifest, approved_by = found
            if manifest.kind not in ("plan", "rollback"):
                return stopped(f"{task.manifest_hash} is a {manifest.kind} manifest, not a plan")
            if approved_by is None:
                return stopped(f"the {manifest.kind} {task.manifest_hash} is not approved")
            entities = {op.operation_id: op.entity for op in manifest.operations}
            targets = {op.operation_id: op.target for op in manifest.operations}
            if None in entities.values():
                return stopped("the plan names an operation without its entity")
            unknown = sorted(set(task.entities) - set(entities.values()))
            if unknown:
                return stopped(f"the plan has no operations of {', '.join(unknown)}")
            stored = await deps.execution.operations(task.manifest_hash)
            if {op.operation_id for op in stored} != set(entities):
                return stopped("the plan's operations were not stored when it was sealed")
            staged = tuple(
                StagedOp(
                    operation_id=op.operation_id,
                    level=op.level,
                    entity=str(entities[op.operation_id]),
                    tool=op.tool,
                    depends_on=op.depends_on,
                    status=op.status,
                    target=targets[op.operation_id],
                )
                for op in stored
            )
            logger.info("execution prepared run_id=%s operations=%d", task.run_id, len(staged))
            return ExecutionPlan(manifest_hash=task.manifest_hash, operations=staged,
                                 descending=manifest.kind == "rollback")  # fmt: skip

    # Doc 10, 12.4 (ADR-078): the rollback of an executed plan as a manifest of its own, saved
    # and approved by the approver who asked, with its operations stored to run. Asking again
    # with the same reason finds the same manifest.
    @activity.defn(name="prepare_rollback")
    async def prepare_rollback(self, task: RollbackInput) -> RollbackPrepared:
        with _reported():
            deps = self.deps
            run = task.execution
            self._check(run.tenant, run.pack)
            found = await deps.runs.find_manifest(run.tenant, run.run_id, run.manifest_hash)
            if found is None or found[0].kind != "plan" or found[1] is None:
                why = f"run {run.run_id} has no approved plan {run.manifest_hash}"
                return RollbackPrepared(cannot_run=why)
            context = RollbackContext(
                undoes=run.manifest_hash, from_level=task.from_level,
                requested_by=task.requested_by, reason=task.reason,
            )  # fmt: skip
            planned = rollback_plan(found[0], await deps.execution.operations(run.manifest_hash),
                                    context)  # fmt: skip
            kept = tuple(KeptOperation(operation_id=k.operation_id, why=k.why)
                         for k in planned.kept)  # fmt: skip
            if planned.manifest is None:
                return RollbackPrepared(kept=kept)
            manifest_hash = planned.manifest.manifest_hash()
            await deps.runs.save_manifest(planned.manifest)
            await deps.runs.approve_manifest(run.tenant, run.run_id, manifest_hash,
                                             task.requested_by)  # fmt: skip
            await deps.execution.save(planned.operations)
            logger.info("rollback prepared run_id=%s undo=%d kept=%d", run.run_id,
                        len(planned.operations), len(kept))  # fmt: skip
            return RollbackPrepared(manifest_hash=manifest_hash, undo=len(planned.operations),
                                    kept=kept)  # fmt: skip

    # One write. A retryable gateway error retries this activity by its code's rule; once the
    # retries are spent the workflow records the failure. A final one is recorded here.
    @activity.defn(name="execute_operation")
    async def execute_operation(self, task: RunOperation) -> OpOutcome:
        with _reported():
            deps = self.deps
            self._check(task.tenant)
            store = deps.execution
            op = await store.get(task.manifest_hash, task.operation_id)
            if op is None:
                raise ConfigError(f"{task.operation_id} is not stored under {task.manifest_hash}")
            if op.status == "succeeded":
                return OpOutcome(operation_id=op.operation_id, status="succeeded",
                                 ledger_id=op.ledger_id)  # fmt: skip
            # Failed before this attempt: the workflow runs it again only on a human's retry.
            rerun = op.status == "failed"
            await store.set_status(task.manifest_hash, op.operation_id, "running")
            bulk = is_bulk(op.tool)
            caller = executor(task.tenant, task.run_id, task.manifest_hash, op.operation_id,
                              role=Role.BULK if bulk else Role.EXECUTE,
                              rerun_failed=rerun)  # fmt: skip
            async with deps.sessions.session(caller) as tools:
                body = await tools.call(op.tool, dict(op.args))
            raise_if_retryable(op.tool, body)
            ledger = body.get("ledger_id")
            ledger_id = ledger if isinstance(ledger, str) else None
            created = body.get("created") is True
            if body.get("status") == "error":
                error = ToolError.model_validate(body.get("error"))
                return await self._failed(task, op, error, ledger_id)
            data = body.get("data")
            output: dict[str, JsonValue] = data if isinstance(data, dict) else {"result": data}
            if bulk:
                job = await self._job(task, op)
                if job.error is not None:
                    return await self._failed(task, op, job.error, ledger_id)
                output = job.model_dump(mode="json")
            # An import that can be undone made its repository: GEI refuses a target that
            # exists (ADR-070, ADR-078).
            made = created or (bulk and op.compensation is not None)
            await store.set_status(task.manifest_hash, op.operation_id, "succeeded",
                                   output=output, ledger_id=ledger_id, created=made)  # fmt: skip
            logger.info("operation succeeded run_id=%s op_id=%s tool=%s", task.run_id,
                        op.operation_id, op.tool)  # fmt: skip
            return OpOutcome(operation_id=op.operation_id, status="succeeded",
                             ledger_id=ledger_id)  # fmt: skip

    async def _failed(
        self, task: RunOperation, op: ExecOperation, error: ToolError, ledger_id: str | None
    ) -> OpOutcome:
        why = f"{error.code}: {error.message}"[:1000]
        await self.deps.execution.set_status(task.manifest_hash, op.operation_id, "failed",
                                             error=why, ledger_id=ledger_id)  # fmt: skip
        logger.info("operation failed run_id=%s op_id=%s tool=%s code=%s",
                    task.run_id, op.operation_id, op.tool, error.code)  # fmt: skip
        return OpOutcome(operation_id=op.operation_id, status="failed", error=why,
                         code=error.code, ledger_id=ledger_id)  # fmt: skip

    # A bulk operation's job, read until it ends, heartbeating between reads (ADR-070).
    async def _job(self, task: RunOperation, op: ExecOperation) -> BulkJob:
        reader = CallerContext(run_id=task.run_id, tenant=task.tenant, principal=JOB_READER,
                               role=Role.READ)  # fmt: skip
        poll = task.poll_seconds or POLL_SECONDS
        async with self.deps.sessions.session(reader) as reads:
            return await wait_for_job(reads, op.tool, dict(op.args), activity.heartbeat,
                                      poll_seconds=poll)  # fmt: skip

    # A status the workflow decides: a failure whose retries are spent, or a human's skip or
    # escalation. Setting a status an operation already holds changes nothing.
    @activity.defn(name="settle_operation")
    async def settle_operation(self, task: SettleOperation) -> None:
        with _reported():
            self._check(task.tenant)
            store = self.deps.execution
            op = await store.get(task.manifest_hash, task.operation_id)
            if op is None:
                raise ConfigError(f"{task.operation_id} is not stored under {task.manifest_hash}")
            if op.status == task.status:
                return
            # error holds why for any settled status: the failure, or the human's reason.
            await store.set_status(task.manifest_hash, task.operation_id, task.status,
                                   output=op.output, ledger_id=op.ledger_id,
                                   error=task.why)  # fmt: skip
            logger.info("operation settled run_id=%s op_id=%s status=%s", task.run_id,
                        task.operation_id, task.status)  # fmt: skip
