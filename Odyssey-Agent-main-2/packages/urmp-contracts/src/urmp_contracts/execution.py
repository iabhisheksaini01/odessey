from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.discovery import ActivityTimeouts
from urmp_contracts.human import Principal, RoleGrants
from urmp_contracts.ids import (
    LedgerId,
    NonEmpty,
    OperationId,
    RunId,
    Sha256Digest,
    Slug,
    ToolName,
)
from urmp_contracts.manifests import arguments_digest

# One operation of an approved plan as execution runs it (doc 10, 12.1; ADR-067). Its arguments
# are fixed when the plan is sealed and must hash to the approved hash. An object made earlier in
# the plan is named, never referred to by id: the gateway looks the id up when it writes.
OperationStatus = Literal[
    "pending", "running", "succeeded", "failed", "ambiguous", "skipped", "escalated"
]

# A failed operation runs again, is skipped or escalated, as a human decides (12.2, ADR-068);
# skipped and escalated are final.
TRANSITIONS: dict[OperationStatus, frozenset[OperationStatus]] = {
    "pending": frozenset({"running", "skipped", "escalated"}),
    "running": frozenset({"succeeded", "failed", "ambiguous"}),
    "ambiguous": frozenset({"succeeded", "failed"}),
    "failed": frozenset({"running", "skipped", "escalated"}),
    "succeeded": frozenset(),
    "skipped": frozenset(),
    "escalated": frozenset(),
}


# What removes the object a create made, should the run roll back before cutover (12.4).
class Compensation(ContractModel):
    tool: ToolName
    args: dict[NonEmpty, JsonValue]
    allowed: Literal["before_cutover"] = "before_cutover"


class ExecOperation(ContractModel):
    schema_version: ClassVar[str] = "1.1.0"
    tenant: Slug
    run_id: RunId
    operation_id: OperationId
    manifest_hash: Sha256Digest
    level: Annotated[int, Field(ge=0, le=11)]
    tool: ToolName
    args: dict[NonEmpty, JsonValue]
    args_sha256: Sha256Digest
    # The request the dry run would send; None for a delete, which has no body.
    body_sha256: Sha256Digest | None = None
    depends_on: tuple[OperationId, ...] = ()
    compensation: Compensation | None = None
    status: OperationStatus = "pending"
    output: dict[NonEmpty, JsonValue] | None = None
    ledger_id: LedgerId | None = None
    error: NonEmpty | None = None
    # The write made its object, as the gateway reported (ADR-078): what a rollback may undo.
    created: bool = False

    @model_validator(mode="after")
    def _as_approved(self) -> Self:
        if arguments_digest(self.args) != self.args_sha256:
            raise ValueError("its arguments do not hash to the approved arguments hash")
        if not self.operation_id.startswith(f"op:{self.run_id}:"):
            raise ValueError("the operation belongs to another run")
        if self.operation_id in self.depends_on:
            raise ValueError("an operation cannot wait for itself")
        if self.status == "succeeded" and self.output is None:
            raise ValueError("a succeeded operation has its output")
        if self.status == "failed" and self.error is None:
            raise ValueError("a failed operation has its error")
        return self


# Doc 10, 12.2 (ADR-068): WF2_ExecuteLevels runs an approved plan level by level. An operator
# starts it; entities narrows one execution to some entities, the rest staying pending for a
# later one.
SETTLED: frozenset[OperationStatus] = frozenset({"succeeded", "skipped", "escalated"})


# A bulk operation (a GEI import, an LFS push) runs for as long as its job does, so its activity
# has its own limit and keeps itself alive with heartbeats while it reads the job (ADR-070).
class BulkTimeouts(ContractModel):
    total_seconds: Annotated[int, Field(gt=0)]
    heartbeat_seconds: Annotated[int, Field(gt=0)]
    poll_seconds: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def _beats_inside_the_limit(self) -> Self:
        if not self.poll_seconds < self.heartbeat_seconds <= self.total_seconds:
            raise ValueError("poll_seconds < heartbeat_seconds <= total_seconds")
        return self


class ExecuteInput(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    pack: NonEmpty
    workflow_id: NonEmpty
    started_by: Principal
    roles: RoleGrants
    timeouts: ActivityTimeouts
    reminder_seconds: Annotated[int, Field(gt=0)]
    entities: tuple[NonEmpty, ...] = ()
    targets: tuple[NonEmpty, ...] = ()
    batch_size: Annotated[int, Field(ge=1, le=25)] = 25
    max_batches: Annotated[int, Field(ge=1, le=16)] = 2
    bulk: BulkTimeouts | None = None


def execution_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.execute"


def rollback_workflow_id(tenant: str, run_id: str) -> str:
    return f"{tenant}.{run_id}.rollback"


# A rollback of an executed plan (doc 10, 12.4; ADR-078): one approver asks, with why; the
# execution it starts runs as the approved plan's did.
class RollbackInput(ContractModel):
    execution: ExecuteInput
    from_level: Annotated[int, Field(ge=0, le=11)] = 0
    requested_by: Principal
    reason: NonEmpty


# What a rollback will undo, and the creates it leaves, each with why.
class KeptOperation(ContractModel):
    operation_id: OperationId
    why: NonEmpty


class RollbackPrepared(ContractModel):
    manifest_hash: Sha256Digest | None = None
    undo: Annotated[int, Field(ge=0)] = 0
    kept: tuple[KeptOperation, ...] = ()
    cannot_run: NonEmpty | None = None


# One operation as the workflow schedules it: no arguments, which stay in the store.
class StagedOp(ContractModel):
    operation_id: OperationId
    level: Annotated[int, Field(ge=0, le=11)]
    entity: NonEmpty
    tool: ToolName
    depends_on: tuple[OperationId, ...] = ()
    status: OperationStatus = "pending"
    target: NonEmpty | None = None


class ExecutionPlan(ContractModel):
    manifest_hash: Sha256Digest
    operations: tuple[StagedOp, ...] = ()
    cannot_run: NonEmpty | None = None
    # A rollback runs its levels from the highest down (ADR-078).
    descending: bool = False


class RunOperation(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    operation_id: OperationId
    # Set for a bulk operation: how often its job is read.
    poll_seconds: Annotated[int, Field(gt=0)] | None = None


class OpOutcome(ContractModel):
    operation_id: OperationId
    status: Literal["succeeded", "failed"]
    error: NonEmpty | None = None
    # The tool error code of a failure, when the gateway reported one: it decides what a human
    # may answer (12.4).
    code: NonEmpty | None = None
    ledger_id: LedgerId | None = None


# A status the workflow sets itself: a failure the gateway reported, or a human's skip or
# escalation, each with why.
class SettleOperation(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    operation_id: OperationId
    status: Literal["failed", "skipped", "escalated"]
    why: Annotated[str, Field(min_length=1, max_length=1000)]


class BatchInput(ContractModel):
    tenant: Slug
    run_id: RunId
    manifest_hash: Sha256Digest
    operation_ids: Annotated[tuple[OperationId, ...], Field(min_length=1, max_length=25)]
    timeouts: ActivityTimeouts
    # A batch of one bulk operation (ADR-070) runs under these instead of timeouts.
    bulk: BulkTimeouts | None = None


class BatchResult(ContractModel):
    outcomes: tuple[OpOutcome, ...] = ()


class LevelResult(ContractModel):
    level: Annotated[int, Field(ge=0, le=11)]
    succeeded: Annotated[int, Field(ge=0)] = 0
    skipped: Annotated[int, Field(ge=0)] = 0
    escalated: Annotated[int, Field(ge=0)] = 0
    # In this execution's scope but waiting for an operation outside it or left pending earlier.
    left_pending: Annotated[int, Field(ge=0)] = 0


class ExecutionReport(ContractModel):
    manifest_hash: Sha256Digest
    status: Literal["completed", "cannot_run", "aborted"]
    levels: tuple[LevelResult, ...] = ()
    why: NonEmpty | None = None


class RollbackReport(ContractModel):
    prepared: RollbackPrepared
    execution: ExecutionReport | None = None
