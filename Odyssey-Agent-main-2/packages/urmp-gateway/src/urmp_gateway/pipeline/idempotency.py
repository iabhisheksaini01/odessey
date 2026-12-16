from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import ToolError, ToolErrorCode, WouldAction
from urmp_contracts.manifests import args_digest as args_digest

from urmp_gateway.errors import GatewayError, ProviderCallError, ProviderFailure, denied
from urmp_gateway.pipeline.redact import redact_error, redact_mapping
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec, WriteEffects


class OperationStatus(StrEnum):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class OperationRecord:
    key: str
    operation_id: str
    manifest_hash: str
    tool: str
    args_sha256: str
    status: OperationStatus
    version: int
    updated_at: datetime
    output: dict[str, JsonValue] | None = None
    error: ToolError | None = None
    # The write made a new object (ADR-078). A write resolved by read-back after an unknown
    # outcome stays False: what is not known to be ours is never undone.
    created: bool = False


# A write's output and whether it made a new object.
@dataclass(frozen=True, slots=True)
class Written:
    output: ContractModel
    created: bool = False


class OperationStore(Protocol):
    async def get(self, key: str) -> OperationRecord | None: ...

    # Compare-and-set: writes the record only if the stored version is record.version - 1
    # (no record at all for version 1). Returns False when another attempt got there first.
    async def save(self, record: OperationRecord) -> bool: ...


class InMemoryOperationStore:
    def __init__(self) -> None:
        self.records: dict[str, OperationRecord] = {}

    async def get(self, key: str) -> OperationRecord | None:
        return self.records.get(key)

    async def save(self, record: OperationRecord) -> bool:
        current = self.records.get(record.key)
        if (current.version if current else 0) != record.version - 1:
            return False
        self.records[record.key] = record
        return True


# Pipeline step 6 keys an operation by (operation_id, manifest_hash) (doc 10, 2.1). The
# operation id already carries the run and the target, and the arguments hash is stored and
# checked rather than keyed, so changed arguments are refused instead of sent as a new write.
def idempotency_key(operation_id: str, manifest_hash: str) -> str:
    return sha256_digest(
        canonical_json({"operation_id": operation_id, "manifest_hash": manifest_hash})
    )


# A started record younger than this belongs to a call still in flight. An older one was left
# by a crash between the start and the outcome, and is read back like an ambiguous one.
STARTED_LEASE = timedelta(seconds=120)
IN_PROGRESS_RETRY_SECONDS = 5


def _in_progress() -> GatewayError:
    return GatewayError(
        ToolErrorCode.AMBIGUOUS_WRITE,
        "operation is already in progress",
        retry_after_seconds=IN_PROGRESS_RETRY_SECONDS,
    )


def _raise_stored(error: ToolError) -> GatewayError:
    return GatewayError(error.code, error.message, retry_after_seconds=error.retry_after_seconds)


# Planners and read-back only read, so they are billed to the read-back tool's endpoint class,
# not to the write's (which may count against a content-creation limit).
def planning_context(registry: ToolRegistry, spec: ToolSpec, ctx: ToolContext) -> ToolContext:
    target = registry.get(spec.read_back or "")
    if target is None:
        raise TypeError(f"{spec.name} has no read-back tool")
    return ctx.for_tool(spec.name, target.endpoint_class)


# execute_idempotent (doc 10, 2.6; ADR-016). Every outcome is stored before the caller sees it;
# a retry returns a stored outcome, and an ambiguous one is read back before anything is sent.
class IdempotentWriter:
    def __init__(
        self,
        registry: ToolRegistry,
        store: OperationStore,
        clock: Callable[[], datetime],
    ) -> None:
        self._registry = registry
        self._store = store
        self._clock = clock

    async def execute(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
        args: ContractModel,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> Written:
        caller = ctx.caller
        if caller.operation_id is None or caller.manifest_hash is None:
            raise denied("writes need an operation_id and a manifest_hash")
        key = idempotency_key(caller.operation_id, caller.manifest_hash)
        digest = args_digest(args)
        record = await self._store.get(key)
        if record is not None:
            if (record.tool, record.args_sha256) != (spec.name, digest):
                raise GatewayError(
                    ToolErrorCode.CONFLICT,
                    f"operation {caller.operation_id} was already attempted with other arguments",
                )
            replayed = await self._replay(spec, ctx, args, record)
            if replayed is not None:
                return replayed
            started = self._next(record, OperationStatus.STARTED)
        else:
            started = OperationRecord(
                key=key,
                operation_id=caller.operation_id,
                manifest_hash=caller.manifest_hash,
                tool=spec.name,
                args_sha256=digest,
                status=OperationStatus.STARTED,
                version=1,
                updated_at=self._clock(),
            )
        if not await self._store.save(started):
            raise _in_progress()
        if before_send is not None:
            await before_send()
        return await self._attempt(spec, ctx, args, started)

    async def _replay(
        self, spec: ToolSpec, ctx: ToolContext, args: ContractModel, record: OperationRecord
    ) -> Written | None:
        match record.status:
            case OperationStatus.SUCCEEDED:
                return Written(spec.output_model.model_validate(record.output), record.created)
            # A human's retry sends a failed write again (ADR-070); anything else replays it.
            case OperationStatus.FAILED if record.error is not None and not ctx.caller.rerun_failed:
                raise _raise_stored(record.error)
            case OperationStatus.STARTED if self._clock() - record.updated_at < STARTED_LEASE:
                raise _in_progress()
            case OperationStatus.STARTED | OperationStatus.AMBIGUOUS:
                found = await self._resolve(
                    spec, ctx, args, record, ToolErrorCode.CRITICAL_PARTIAL_WRITE
                )
                return Written(found) if found is not None else None
            case _:
                return None

    async def _attempt(
        self, spec: ToolSpec, ctx: ToolContext, args: ContractModel, record: OperationRecord
    ) -> Written:
        effects = WriteEffects()
        try:
            output = await spec.fn(replace(ctx, effects=effects), args)
        except ProviderCallError as error:
            return Written(await self._after_provider_error(spec, ctx, args, record, error))
        except GatewayError as error:
            # The gateway's own rate budget refuses before anything is sent.
            status = (
                OperationStatus.DEFERRED
                if error.code is ToolErrorCode.RATE_LIMITED
                else OperationStatus.AMBIGUOUS
            )
            await self._finish(record, status)
            raise
        except Exception:
            await self._finish(record, OperationStatus.AMBIGUOUS)
            raise
        await self._finish(record, OperationStatus.SUCCEEDED, output=output,
                           created=effects.created)  # fmt: skip
        return Written(output, effects.created)

    async def _after_provider_error(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
        args: ContractModel,
        record: OperationRecord,
        error: ProviderCallError,
    ) -> ContractModel:
        match error.failure:
            case ProviderFailure.REJECTED:
                await self._finish(record, OperationStatus.FAILED, error=error.to_tool_error())
                raise error
            case ProviderFailure.RATE_LIMITED:
                await self._finish(record, OperationStatus.DEFERRED)
                raise error
            case ProviderFailure.ALREADY_EXISTS:
                ambiguous = await self._finish(record, OperationStatus.AMBIGUOUS)
                found = await self._resolve(spec, ctx, args, ambiguous, ToolErrorCode.CONFLICT)
                if found is not None:
                    return found
                raise GatewayError(
                    ToolErrorCode.AMBIGUOUS_WRITE,
                    f"{spec.name}: provider reported a conflict but read-back found nothing",
                )
            case ProviderFailure.UNCERTAIN:
                await self._finish(record, OperationStatus.AMBIGUOUS)
                raise GatewayError(
                    ToolErrorCode.AMBIGUOUS_WRITE,
                    f"{spec.name}: outcome unknown ({error.status or 'no response'}); "
                    "a retry reads back first",
                )

    # Read back by natural key. Absent: None, so the caller sends the write. Present: the
    # planner compares it with the request; a noop means the write landed as asked.
    async def _resolve(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
        args: ContractModel,
        record: OperationRecord,
        differs: ToolErrorCode,
    ) -> ContractModel | None:
        found = await self._read_back(spec, ctx, args)
        if found is None:
            return None
        if spec.dry_run is None:
            raise TypeError(f"{spec.name} has no dry-run planner")
        plan = await spec.dry_run(planning_context(self._registry, spec, ctx), args)
        match plan.would:
            case WouldAction.NOOP:
                await self._finish(record, OperationStatus.SUCCEEDED, output=found)
                return found
            case WouldAction.BLOCKED_PRECONDITION:
                raise GatewayError(
                    ToolErrorCode.PRECONDITION_FAILED, f"{spec.name}: a precondition failed"
                )
            case WouldAction.CREATE:
                raise GatewayError(
                    ToolErrorCode.AMBIGUOUS_WRITE,
                    f"{spec.name}: read-back found the target but the plan did not",
                    retry_after_seconds=IN_PROGRESS_RETRY_SECONDS,
                )
            case _:
                error = ToolError(
                    code=differs, message=f"{spec.name}: target exists and differs from the request"
                )
                await self._finish(record, OperationStatus.FAILED, error=error)
                raise _raise_stored(error)

    async def _read_back(
        self, spec: ToolSpec, ctx: ToolContext, args: ContractModel
    ) -> ContractModel | None:
        target = self._registry.get(spec.read_back or "")
        if target is None or spec.natural_key is None:
            raise TypeError(f"{spec.name} has no read-back tool")
        key = spec.natural_key(args)
        fields = list(target.input_model.model_fields)
        if len(fields) != len(key):
            raise TypeError(f"{spec.name}: natural key does not fit {target.name} arguments")
        read_args = target.input_model.model_validate(dict(zip(fields, key, strict=True)))
        try:
            return await target.fn(ctx.for_tool(target.name, target.endpoint_class), read_args)
        except GatewayError as error:
            if error.code is ToolErrorCode.NOT_FOUND:
                return None
            raise

    def _next(
        self,
        record: OperationRecord,
        status: OperationStatus,
        *,
        output: ContractModel | None = None,
        error: ToolError | None = None,
        created: bool = False,
    ) -> OperationRecord:
        # Outcomes are stored redacted (ADR-018); the replay path shapes them again per caller.
        return replace(
            record,
            status=status,
            version=record.version + 1,
            updated_at=self._clock(),
            output=redact_mapping(output.model_dump(mode="json")) if output is not None else None,
            error=redact_error(error) if error is not None else None,
            created=record.created or created,
        )

    async def _finish(
        self,
        record: OperationRecord,
        status: OperationStatus,
        *,
        output: ContractModel | None = None,
        error: ToolError | None = None,
        created: bool = False,
    ) -> OperationRecord:
        updated = self._next(record, status, output=output, error=error, created=created)
        if not await self._store.save(updated):
            raise _in_progress()
        return updated
