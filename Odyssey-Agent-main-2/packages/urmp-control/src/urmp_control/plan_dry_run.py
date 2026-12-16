from collections.abc import Mapping, Sequence

from pydantic import ValidationError
from urmp_contracts.bulk import is_bulk
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import (
    CallerContext,
    PreconditionStatus,
    Role,
    ToolError,
    WouldAction,
    WouldResult,
)
from urmp_contracts.errors import GatewayRefusedError
from urmp_contracts.manifests import args_digest
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.skills import Skill

from urmp_control.engines.dry_run import blocked_by, settle_replace
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.plan_args import ArgsUnavailableError, PlanFacts, plan_args

# The dry run of every write (doc 10, 10.3; ADR-059). A worker in dry run sends each planned
# operation through the gateway, in plan order: the gateway reads the target and returns what it
# would do, and sends nothing. A refusal or arguments that cannot be built leave the operation
# blocked, with the reason, for the human who approves the plan.
PLAN_WORKER = "worker:plan"


# A bulk tool's dry run takes the bulk role, as its job would (ADR-070); it sends nothing either.
def plan_caller(tenant: str, run_id: str, role: Role = Role.EXECUTE) -> CallerContext:
    return CallerContext(run_id=run_id, tenant=tenant, principal=PLAN_WORKER, role=role,
                         dry_run=True)  # fmt: skip


# The tool each entity's operation kind runs, from the target skills' operations.
def operation_tools(skills: Mapping[str, Skill]) -> dict[tuple[str, str], str]:
    return {
        (skill.front_matter.entity, kind): tool
        for skill in skills.values()
        if skill.front_matter.operations is not None
        for kind, tool in skill.front_matter.operations.tools.items()
    }


# The tool that undoes a create of each entity, from the target skills' compensation (ADR-067).
def compensation_tools(skills: Mapping[str, Skill]) -> dict[str, str]:
    found = {}
    for skill in skills.values():
        ops = skill.front_matter.operations
        tool = ops.compensation_tool() if ops is not None else None
        if tool is not None:
            found[skill.front_matter.entity] = tool
    return found


def _result(op: PlannedOp, would: WouldAction, **more: object) -> OpDryRun:
    return OpDryRun.model_validate({
        "operation_id": op.operation_id, "kind": op.kind, "entity": op.entity,
        "target": op.target, "wave": op.wave, "would": would, **more,
    })  # fmt: skip


def _blocked(op: PlannedOp, detail: str, **more: object) -> OpDryRun:
    return _result(op, WouldAction.BLOCKED_PRECONDITION, detail=detail, **more)


def _failed(would: WouldResult) -> str | None:
    found = [p.detail or p.check for p in would.preconditions
             if p.status is PreconditionStatus.FAILED]  # fmt: skip
    return "; ".join(found) or None


async def _send(tools: ToolCaller, op: PlannedOp, tool: str, facts: PlanFacts) -> OpDryRun:
    try:
        args = plan_args(tool, op, facts)
    except ArgsUnavailableError as error:
        return _blocked(op, str(error), tool=tool)
    digest = args_digest(args)
    body = await tools.call(tool, args.model_dump(mode="json"))
    raise_if_retryable(tool, body)
    if body.get("status") == "error":
        code = ToolError.model_validate(body.get("error")).code
        return _blocked(op, f"{tool} refused it ({code})", tool=tool, args_sha256=digest)
    try:
        would = WouldResult.model_validate(body.get("data"))
    except ValidationError:
        raise GatewayRefusedError(f"{tool} returned a dry run that breaks its contract") from None
    sent = would.request_preview.body_hash if would.request_preview else None
    return _result(op, would.would, tool=tool, args_sha256=digest, body_sha256=sent,
                   detail=_failed(would), preconditions=tuple(would.preconditions))  # fmt: skip


# tools and bulk_tools must be plan_caller's, execute and bulk: the gateway answers each write
# with its plan and sends nothing.
async def dry_run_operations(
    tools: ToolCaller,
    ops: Sequence[PlannedOp],
    by_kind: Mapping[tuple[str, str], str],
    facts: PlanFacts,
    bulk_tools: ToolCaller | None = None,
) -> list[OpDryRun]:
    done: dict[str, OpDryRun] = {}
    for op in sorted(ops, key=lambda o: o.order):
        tool = by_kind.get((op.entity, op.kind))
        reason = blocked_by(op, done)
        if reason is not None:
            found = _blocked(op, reason, tool=tool)
        elif tool is None:
            found = _blocked(op, f"no skill names a tool for {op.kind} of {op.entity}")
        elif is_bulk(tool) and bulk_tools is None:
            found = _blocked(op, f"{tool} is a bulk job and this dry run has no bulk caller")
        else:
            caller = bulk_tools if is_bulk(tool) and bulk_tools is not None else tools
            found = settle_replace(op, await _send(caller, op, tool, facts), done)
        done[op.operation_id] = found
    return list(done.values())
