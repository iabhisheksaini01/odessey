import asyncio
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from urmp_contracts.bulk import is_bulk
    from urmp_contracts.execution import (
        SETTLED,
        BatchInput,
        BatchResult,
        BulkTimeouts,
        ExecuteInput,
        ExecutionPlan,
        ExecutionReport,
        LevelResult,
        OperationStatus,
        OpOutcome,
        RollbackInput,
        RollbackPrepared,
        RollbackReport,
        RunOperation,
        SettleOperation,
        StagedOp,
    )
    from urmp_contracts.human import Abort, AnswerDecision, Decision, HumanAnswer, Reminder
    from urmp_contracts.tool_errors import ToolErrorCode

    from urmp_control.temporal.errors import ACTIVITY_RETRY_POLICY, tool_error_of
    from urmp_control.temporal.human import HumanGate
    from urmp_control.temporal.workflows import (
        SEND_REMINDER,
        _as_update,
        _ignored,
        _options,
    )

# WF2_ExecuteLevels (doc 10, 12.2; ADR-068): an approved plan, level by level. Inside a level the
# operations run in rounds, each round the operations whose dependencies have all succeeded, in
# ApplyEntityBatch children of at most batch_size, max_batches at a time. A failure a human
# answers: run it again, skip it or escalate it; what depends on a skipped or escalated operation
# is skipped too. A level ends when every operation it holds is settled, or waits for an
# operation outside this execution. Phase 13's VerifyLevel runs after each level once built.
PREPARE_EXECUTION = "prepare_execution"
EXECUTE_OPERATION = "execute_operation"
SETTLE_OPERATION = "settle_operation"
PREPARE_ROLLBACK = "prepare_rollback"
RETRY, SKIP, ESCALATE = "retry", "skip", "escalate"


# A manifest mismatch is critical and never run again (12.4, ADR-067): the arguments are built
# the same way each time, so the hash would differ again. Only a new plan can change them.
def failure_decision(
    run_id: str, op: StagedOp, why: str, attempt: int, code: str | None
) -> Decision:
    if code == ToolErrorCode.MANIFEST_MISMATCH:
        question = (
            f"{op.tool} for {op.entity} was refused: {why}. Its arguments no longer "
            "match the approved plan, so running it again cannot help; a fix needs a new "
            "plan and its approval. Skip it (what needs it is skipped too) or escalate it?"
        )
        options: tuple[str, ...] = (SKIP, ESCALATE)
    else:
        question = (
            f"{op.tool} for {op.entity} failed: {why}. Run it again, skip it (what "
            "needs it is skipped too) or escalate it?"
        )
        options = (RETRY, SKIP, ESCALATE)
    return Decision(
        id=f"dec:exec:{op.operation_id}:{attempt}", run_id=run_id, question=question[:2000],
        options=options, evidence=(op.operation_id,), affects_operations=(op.operation_id,),
        needs_reason=(SKIP, ESCALATE),
    )  # fmt: skip


def _chunks(ids: Sequence[str], size: int) -> list[tuple[str, ...]]:
    return [tuple(ids[i : i + size]) for i in range(0, len(ids), size)]


# A bulk operation runs for as long as its job: up to bulk.total_seconds, alive while it beats.
def _bulk_options(bulk: BulkTimeouts) -> dict[str, Any]:
    return {
        "start_to_close_timeout": timedelta(seconds=bulk.total_seconds),
        "heartbeat_timeout": timedelta(seconds=bulk.heartbeat_seconds),
        "retry_policy": ACTIVITY_RETRY_POLICY,
    }


@workflow.defn(name="ApplyEntityBatch")
class ApplyEntityBatch:
    # One write after another, as GitHub asks of one integration; a failure is recorded and the
    # batch goes on, since every operation in it is ready on its own.
    @workflow.run
    async def run(self, task: BatchInput) -> BatchResult:
        outcomes = []
        bulk = task.bulk
        options = _bulk_options(bulk) if bulk is not None else _options(task.timeouts)
        for op_id in task.operation_ids:
            ref = RunOperation(tenant=task.tenant, run_id=task.run_id,
                               manifest_hash=task.manifest_hash, operation_id=op_id,
                               poll_seconds=bulk.poll_seconds if bulk else None)  # fmt: skip
            try:
                outcome: OpOutcome = await workflow.execute_activity(
                    EXECUTE_OPERATION, ref, result_type=OpOutcome,
                    summary=f"Run {op_id} through the gateway (rule)", **options,
                )  # fmt: skip
            except ActivityError as failure:
                error = tool_error_of(failure)
                why = (f"{error.code}: {error.message}" if error is not None
                       else "the write did not finish within its retries")[:1000]  # fmt: skip
                await workflow.execute_activity(
                    SETTLE_OPERATION,
                    SettleOperation(tenant=task.tenant, run_id=task.run_id,
                                    manifest_hash=task.manifest_hash, operation_id=op_id,
                                    status="failed", why=why),
                    summary=f"Record that {op_id} failed (rule)", **_options(task.timeouts),
                )  # fmt: skip
                outcome = OpOutcome(
                    operation_id=op_id,
                    status="failed",
                    error=why,
                    code=error.code if error is not None else None,
                )
            outcomes.append(outcome)
        return BatchResult(outcomes=tuple(outcomes))


@workflow.defn(name="WF2_ExecuteLevels")
class ExecuteLevels:
    @workflow.init
    def __init__(self, task: ExecuteInput) -> None:
        self._task = task
        self._gate = HumanGate(task.started_by, task.roles)
        self._story: list[str] = []
        self._asked: list[Decision] = []
        self._batches = 0
        self._tools: dict[str, str] = {}

    @workflow.run
    async def run(self, task: ExecuteInput) -> ExecutionReport:
        plan: ExecutionPlan = await workflow.execute_activity(
            PREPARE_EXECUTION, task, result_type=ExecutionPlan,
            summary="Read the approved plan's operations (rule)", **_options(task.timeouts),
        )  # fmt: skip
        if plan.cannot_run is not None:
            self._story.append(f"Execution cannot start: {plan.cannot_run}")
            return ExecutionReport(manifest_hash=task.manifest_hash, status="cannot_run",
                                   why=plan.cannot_run)  # fmt: skip
        status: dict[str, OperationStatus] = {o.operation_id: o.status for o in plan.operations}
        by_id = {o.operation_id: o for o in plan.operations}
        self._tools = {o.operation_id: o.tool for o in plan.operations}
        scope = f"entities {', '.join(task.entities)}" if task.entities else "every entity"
        if task.targets:
            scope += f", targets {', '.join(task.targets)}"
        self._story.append(
            f"Execution of {task.manifest_hash} for {scope}: {len(plan.operations)} operations, "
            f"{sum(1 for s in status.values() if s in SETTLED)} settled before (rule)"
        )
        results: list[LevelResult] = []
        for level in sorted({o.level for o in plan.operations}, reverse=plan.descending):
            if self._gate.aborted is not None:
                return self._aborted(results)
            ops = [o for o in plan.operations if o.level == level]
            results.append(await self._level(task, level, ops, status, by_id))
        return ExecutionReport(manifest_hash=task.manifest_hash, status="completed",
                               levels=tuple(results))  # fmt: skip

    def _aborted(self, results: list[LevelResult]) -> ExecutionReport:
        why = self._gate.aborted.reason if self._gate.aborted else None
        self._story.append(f"Execution aborted: {why}")
        return ExecutionReport(manifest_hash=self._task.manifest_hash, status="aborted",
                               levels=tuple(results), why=why)  # fmt: skip

    def _in_scope(self, op: StagedOp) -> bool:
        task = self._task
        return (not task.entities or op.entity in task.entities) and (
            not task.targets or op.target in task.targets
        )

    async def _level(
        self,
        task: ExecuteInput,
        level: int,
        ops: Sequence[StagedOp],
        status: dict[str, OperationStatus],
        by_id: dict[str, StagedOp],
    ) -> LevelResult:
        todo = sorted(o.operation_id for o in ops if self._in_scope(o)
                      and status[o.operation_id] not in SETTLED)  # fmt: skip
        attempts: dict[str, int] = {}
        errors: dict[str, str] = {}
        codes: dict[str, str | None] = {}
        while todo and self._gate.aborted is None:
            for op_id in todo:
                gone = [
                    d for d in by_id[op_id].depends_on if status.get(d) in ("skipped", "escalated")
                ]
                if gone:
                    why = f"needs {gone[0]}, which was {status[gone[0]]}"
                    await self._settle(task, op_id, "skipped", why)
                    status[op_id] = "skipped"
            todo = [o for o in todo if status[o] not in SETTLED]
            ready = [o for o in todo
                     if all(status.get(d) == "succeeded" for d in by_id[o].depends_on)]  # fmt: skip
            if not ready:
                break
            for outcome in await self._run(task, level, ready):
                status[outcome.operation_id] = outcome.status
                if outcome.status == "failed":
                    attempts[outcome.operation_id] = attempts.get(outcome.operation_id, 0) + 1
                    errors[outcome.operation_id] = outcome.error or "no error was reported"
                    codes[outcome.operation_id] = outcome.code
            failed = [o for o in ready if status[o] == "failed"]
            await self._decide(task, failed, status, by_id, attempts, errors, codes)
            todo = [o for o in todo if status[o] not in SETTLED]
        return self._summary(level, ops, status, by_id, todo)

    async def _run(self, task: ExecuteInput, level: int, ready: Sequence[str]) -> list[OpOutcome]:
        outcomes: list[OpOutcome] = []
        # A bulk operation (a GEI import) gets a batch of its own, so imports run side by side up
        # to max_batches rather than one after another (ADR-070). An execution started before
        # bulk timeouts existed batches as it did.
        jobs = [o for o in ready if task.bulk is not None and is_bulk(self._tools[o])]
        writes = [o for o in ready if o not in jobs]
        batches: list[tuple[tuple[str, ...], BulkTimeouts | None]] = [
            (ids, None) for ids in _chunks(writes, task.batch_size)
        ]
        batches += [((o,), task.bulk) for o in jobs]
        for start in range(0, len(batches), task.max_batches):
            handles = []
            for ids, bulk in batches[start : start + task.max_batches]:
                self._batches += 1
                batch = BatchInput(tenant=task.tenant, run_id=task.run_id,
                                   manifest_hash=task.manifest_hash, operation_ids=ids,
                                   timeouts=task.timeouts, bulk=bulk)  # fmt: skip
                handles.append(await workflow.start_child_workflow(
                    ApplyEntityBatch.run, batch, id=f"{task.workflow_id}.b{self._batches}",
                    static_summary=f"L{level}: {len(ids)} operations",
                ))  # fmt: skip
            for result in await asyncio.gather(*handles):
                outcomes += result.outcomes
        return outcomes

    async def _decide(
        self,
        task: ExecuteInput,
        failed: Sequence[str],
        status: dict[str, OperationStatus],
        by_id: dict[str, StagedOp],
        attempts: dict[str, int],
        errors: dict[str, str],
        codes: dict[str, str | None],
    ) -> None:
        if not failed:
            return
        asked = []
        for op_id in failed:
            decision = failure_decision(
                task.run_id, by_id[op_id], errors[op_id], attempts[op_id], codes.get(op_id)
            )
            self._gate.ask(decision)
            self._asked.append(decision)
            asked.append(decision)
        self._story.append(f"{len(failed)} operations failed; each waits for a decision (human)")
        await self._await_answers(task, [d.id for d in asked])
        for decision in asked:
            answer = self._gate.answered("decision", decision.id)
            op_id = decision.affects_operations[0]
            if answer is None or answer.choice == RETRY:
                continue
            settled: OperationStatus = "skipped" if answer.choice == SKIP else "escalated"
            why = f"{answer.choice} by {answer.by}: {answer.reason}"
            await self._settle(task, op_id, settled, why)
            status[op_id] = settled
            self._story.append(f"  {op_id}: {settled} by {answer.by} (human): {answer.reason}")

    async def _await_answers(self, task: ExecuteInput, keys: list[str]) -> None:
        def settled() -> bool:
            return self._gate.aborted is not None or all(
                self._gate.answered("decision", k) is not None for k in keys
            )

        number = 0
        while not settled():
            try:
                await workflow.wait_condition(
                    settled, timeout=timedelta(seconds=task.reminder_seconds)
                )
            except TimeoutError:
                number += 1
                waiting = tuple(k for k in keys if self._gate.answered("decision", k) is None)
                reminder = Reminder(tenant=task.tenant, run_id=task.run_id, kind="decision",
                                    keys=waiting, number=number)  # fmt: skip
                try:
                    await workflow.execute_activity(
                        SEND_REMINDER, reminder, result_type=int, **_options(task.timeouts)
                    )
                except ActivityError:
                    workflow.logger.warning("reminder failed run_id=%s", task.run_id)

    async def _settle(
        self, task: ExecuteInput, op_id: str, status: OperationStatus, why: str
    ) -> None:
        if status not in ("failed", "skipped", "escalated"):
            raise ValueError(f"the workflow does not set {status} itself")
        await workflow.execute_activity(
            SETTLE_OPERATION,
            SettleOperation(tenant=task.tenant, run_id=task.run_id,
                            manifest_hash=task.manifest_hash, operation_id=op_id,
                            status=status, why=why[:1000]),
            summary=f"Mark {op_id} {status} (rule)", **_options(task.timeouts),
        )  # fmt: skip

    def _summary(
        self,
        level: int,
        ops: Sequence[StagedOp],
        status: dict[str, OperationStatus],
        by_id: dict[str, StagedOp],
        waiting: Sequence[str],
    ) -> LevelResult:
        held = [o for o in ops if self._in_scope(o)]
        count = {s: sum(1 for o in held if status[o.operation_id] == s) for s in SETTLED}
        result = LevelResult(level=level, succeeded=count["succeeded"], skipped=count["skipped"],
                             escalated=count["escalated"], left_pending=len(waiting))  # fmt: skip
        line = (f"Level L{level}: {result.succeeded} succeeded, {result.skipped} skipped, "
                f"{result.escalated} escalated")  # fmt: skip
        if waiting:
            needs = sorted({by_id[d].entity for o in waiting for d in by_id[o].depends_on
                            if status.get(d) != "succeeded"})  # fmt: skip
            line += f"; {len(waiting)} wait for {', '.join(needs)} operations not run yet"
        outside = len(ops) - len(held)
        if outside:
            line += f"; {outside} outside this execution"
        self._story.append(line + " (rule)")
        return result

    @workflow.update(name="answer_decision")
    def answer_decision(self, update: AnswerDecision) -> HumanAnswer:
        return _as_update(lambda: self._gate.answer(
            "decision", update.decision_id, update.choice, update.by, workflow.now(),
            update.reason,
        ))  # fmt: skip

    @answer_decision.validator
    def _check_decision(self, update: AnswerDecision) -> None:
        _as_update(lambda: self._gate.check(
            "decision", update.decision_id, update.choice, update.by, update.reason
        ))  # fmt: skip

    @workflow.query(name="pending_decisions")
    def pending_decisions(self) -> tuple[Decision, ...]:
        return tuple(d for d in self._asked if self._gate.answered("decision", d.id) is None)

    @workflow.query(name="story")
    def story(self) -> tuple[str, ...]:
        return tuple(self._story)

    @workflow.signal(name="abort")
    def abort(self, signal: Abort) -> None:
        if not self._gate.abort(signal):
            _ignored("abort")


# Doc 10, 12.4 (ADR-078): the rollback of an executed plan, before cutover. One approver asks,
# with why; the deletes are a manifest of their own, approved by that ask, and run as an
# execution from the highest level down, with the same decisions on a failure.
@workflow.defn(name="WF2_RollbackExecution")
class RollbackExecution:
    @workflow.run
    async def run(self, task: RollbackInput) -> RollbackReport:
        run = task.execution
        if task.requested_by not in run.roles.approver:
            why = f"{task.requested_by} is not an approver of this tenant"
            return RollbackReport(prepared=RollbackPrepared(cannot_run=why))
        prepared: RollbackPrepared = await workflow.execute_activity(
            PREPARE_ROLLBACK, task, result_type=RollbackPrepared,
            summary="Build the rollback of the executed plan (rule)", **_options(run.timeouts),
        )  # fmt: skip
        if prepared.manifest_hash is None:
            return RollbackReport(prepared=prepared)
        child = run.model_copy(update={
            "manifest_hash": prepared.manifest_hash, "entities": (), "targets": (),
            "workflow_id": f"{workflow.info().workflow_id}.execute",
        })  # fmt: skip
        report = await workflow.execute_child_workflow(
            ExecuteLevels.run, child, id=child.workflow_id,
            static_summary=f"Undo {prepared.undo} operations, highest level first",
        )  # fmt: skip
        return RollbackReport(prepared=prepared, execution=report)
