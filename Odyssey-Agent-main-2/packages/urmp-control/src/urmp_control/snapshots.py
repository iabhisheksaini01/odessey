import asyncio
from collections.abc import Awaitable, Callable

from pydantic import JsonValue, ValidationError
from urmp_contracts.bulk import BulkJob, SnapshotOperation, SnapshotPlan, job_status_tool
from urmp_contracts.discovery import SnapshotRequest
from urmp_contracts.envelopes import CallerContext, Role, ToolError
from urmp_contracts.errors import ConfigError, GatewayRefusedError
from urmp_contracts.ids import make_operation_id
from urmp_contracts.skill_pack import SkillPack
from urmp_contracts.skills import ExtractorCall

from urmp_control.engines.mapping.engine import render
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.types import JsonObject

# Bulk snapshots from the control side (doc 10, 7.1; ADR-044). The run's bulk invocations become
# one manifest: an operation per extractor call that names a bulk tool, with the arguments the
# call renders from the invocation's scope. An approved operation starts its job as a bulk
# worker under that manifest; a read-only service then reads the job until it ends.
BULK_EXTRACTOR = "worker:bulk-extract"
JOB_READER = "service:bulk-extract"
SNAPSHOT_ACTION = "snapshot"
POLL_SECONDS = 2.0


def call_args(call: ExtractorCall, scope: dict[str, str]) -> dict[str, JsonValue]:
    task: dict[str, JsonValue] = dict(scope)
    return {name: render(value, task, {}) for name, value in call.args.items()}


def snapshot_plan(pack: SkillPack, request: SnapshotRequest) -> SnapshotPlan:
    operations: list[SnapshotOperation] = []
    for invocation in request.invocations:
        skill = pack.skills.get(invocation.skill)
        if skill is None or skill.extractor is None:
            raise ConfigError(f"{pack.ref} has no extractor for {invocation.skill}")
        for call in skill.extractor.calls:
            if call.bulk is None:
                continue
            operations.append(
                SnapshotOperation(
                    operation_id=make_operation_id(
                        run_id=request.run_id,
                        target_entity=f"{invocation.invocation_id}:{call.id}",
                        action=SNAPSHOT_ACTION,
                    ),
                    invocation_id=invocation.invocation_id,
                    call=call.id,
                    tool=call.bulk,
                    args=call_args(call, dict(invocation.scope)),
                )
            )
    if not operations:
        raise ConfigError("the bulk invocations name no bulk tool")
    return SnapshotPlan.seal(request.tenant, request.run_id, tuple(operations))


def bulk_caller(tenant: str, run_id: str, manifest_hash: str, operation_id: str) -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=BULK_EXTRACTOR,
        role=Role.BULK,
        manifest_hash=manifest_hash,
        operation_id=operation_id,
    )


def job_reader(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(run_id=run_id, tenant=tenant, principal=JOB_READER, role=Role.READ)


# Starting a job takes bulk_caller's session for its operation; reading one, job_reader's.
async def job_call(tools: ToolCaller, tool: str, args: dict[str, JsonValue]) -> BulkJob:
    body: JsonObject = await tools.call(tool, args)
    raise_if_retryable(tool, body)
    if body.get("status") == "error":
        raise ToolRefusedError(tool, ToolError.model_validate(body.get("error")))
    try:
        return BulkJob.model_validate(body.get("data"))
    except ValidationError:
        raise GatewayRefusedError(f"{tool} returned data that breaks its contract") from None


# beat runs between reads, so a long job keeps the activity alive.
async def wait_for_job(
    tools: ToolCaller,
    tool: str,
    args: dict[str, JsonValue],
    beat: Callable[[], None],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    poll_seconds: float = POLL_SECONDS,
) -> BulkJob:
    while True:
        job = await job_call(tools, job_status_tool(tool), args)
        if job.done:
            return job
        beat()
        await sleep(poll_seconds)
