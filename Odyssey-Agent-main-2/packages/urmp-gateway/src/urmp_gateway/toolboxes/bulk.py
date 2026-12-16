from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.bulk import BulkJob, find_tool, job_status_tool, snapshot_tool
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    ItemList,
    RequestPreview,
    Role,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.manifests import args_digest

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.jobs import JobProgress, NewJob
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, ToolFn, ToolSpec
from urmp_gateway.toolboxes.ado.git import list_repos

# Bulk snapshot tools (doc 10, 7.1; ADR-044). Each source read tool that lists items gets two
# tools: bulk.<family>.snapshot starts a job under the approved manifest, and bulk.<family>.find
# reads that job's state, as its read-back and as the caller's poll. Neither calls the provider:
# the job runner does, with the source tool, so they bill to its endpoint class.


def _key(args: ContractModel) -> tuple[str, ...]:
    values = tuple(args.model_dump(mode="json").values())
    if not all(isinstance(value, str) for value in values):
        raise TypeError(f"{type(args).__name__}: a snapshot key takes string arguments only")
    return tuple(str(value) for value in values)


def _find_fn(tool: str) -> ToolFn:
    async def find_fn(ctx: ToolContext, args: ContractModel) -> BulkJob:
        caller = ctx.caller
        job = await ctx.job_store.find(caller.tenant, caller.run_id, tool, args_digest(args))
        if job is None:
            raise GatewayError(ToolErrorCode.NOT_FOUND, f"{tool}: no job of this run")
        return job

    return find_fn


def _start_fn(tool: str) -> ToolFn:
    async def start_fn(ctx: ToolContext, args: ContractModel) -> BulkJob:
        caller = ctx.caller
        if caller.manifest_hash is None or caller.operation_id is None:
            raise denied("bulk jobs need an operation_id and a manifest_hash")
        job = NewJob(
            tenant=caller.tenant,
            run_id=caller.run_id,
            tool=tool,
            args=args.model_dump(mode="json"),
            args_sha256=args_digest(args),
            manifest_hash=caller.manifest_hash,
            operation_id=caller.operation_id,
        )
        started = await ctx.job_store.start(job)
        if started.state == "failed" and caller.rerun_failed:
            return await ctx.job_store.restart(job)
        return started

    return start_fn


def snapshot_tools(family: str, source: ToolSpec) -> tuple[ToolSpec, ToolSpec]:
    snapshot = snapshot_tool(family)
    find = find_tool(snapshot)

    async def plan(ctx: ToolContext, args: ContractModel) -> WouldResult:
        caller = ctx.caller
        job = await ctx.job_store.find(caller.tenant, caller.run_id, snapshot, args_digest(args))
        if job is not None:
            return WouldResult(tool=snapshot, would=WouldAction.NOOP, current=job.model_dump())
        body = args.model_dump(mode="json", by_alias=True)
        preview = RequestPreview(
            method="POST", path=f"/bulk/{snapshot}", body_hash=request_body_hash(body)
        )
        return WouldResult(tool=snapshot, would=WouldAction.CREATE, request_preview=preview)

    start_fn, find_fn = _start_fn(snapshot), _find_fn(snapshot)
    return (
        ToolSpec(
            name=snapshot,
            description=f"Starts a bulk snapshot of {source.name}: a job writes every item to the "
            "artifact store as gzipped JSON lines. Returns the job.",
            domain=source.domain,
            role=Role.BULK,
            input_model=source.input_model,
            output_model=BulkJob,
            endpoint_class=source.endpoint_class,
            scope=source.scope,
            fn=start_fn,
            natural_key=_key,
            read_back=find,
            dry_run=plan,
            bulk_source=source.name,
        ),
        ToolSpec(
            name=find,
            description=f"Gets this run's bulk snapshot job of {source.name} for these arguments: "
            "its state and, once it succeeded, its artifact and row count.",
            domain=source.domain,
            role=Role.READ,
            input_model=source.input_model,
            output_model=BulkJob,
            endpoint_class=source.endpoint_class,
            scope=source.scope,
            fn=find_fn,
        ),
    )


# An action job's tools (ADR-070): <name> (role bulk) starts the job under the approved
# operation and is its write, with the action's own dry run; <name>_status (read) reports it and
# is the start's read-back. Both take the same arguments.
def action_tools[In: ContractModel](
    *,
    name: str,
    description: str,
    domain: Domain,
    input_model: type[In],
    output_model: type[ItemList[Any]],
    endpoint_class: str,
    scope: Callable[[In], Scope],
    job: Callable[[ToolContext, In, JobProgress], Awaitable[ItemList[Any]]],
    dry_run: Callable[[ToolContext, In], Awaitable[WouldResult]],
    natural_key: Callable[[In], tuple[str, ...]] | None = None,
    request_body: Callable[[In], dict[str, JsonValue]] | None = None,
) -> tuple[ToolSpec, ToolSpec]:
    status = job_status_tool(name)

    def narrow(args: ContractModel) -> In:
        if not isinstance(args, input_model):
            raise TypeError(f"{name}: expected {input_model.__name__}, got {type(args).__name__}")
        return args

    async def run(ctx: ToolContext, args: ContractModel, progress: JobProgress) -> ItemList[Any]:
        output = await job(ctx, narrow(args), progress)
        if not isinstance(output, output_model):
            raise TypeError(f"{name}: the job returned {type(output).__name__}")
        return output

    async def plan(ctx: ToolContext, args: ContractModel) -> WouldResult:
        return await dry_run(ctx, narrow(args))

    def erased_scope(args: ContractModel) -> Scope:
        return scope(narrow(args))

    def key(args: ContractModel) -> tuple[str, ...]:
        return natural_key(narrow(args)) if natural_key is not None else _key(args)

    body = None
    if request_body is not None:
        body_fn = request_body

        def body(args: ContractModel) -> dict[str, JsonValue]:
            return body_fn(narrow(args))

    return (
        ToolSpec(
            name=name, description=f"{description} Starts it as a bulk job and returns the job.",
            domain=domain, role=Role.BULK, input_model=input_model, output_model=BulkJob,
            endpoint_class=endpoint_class, scope=erased_scope, fn=_start_fn(name),
            natural_key=key, read_back=status, dry_run=plan, bulk_job=run, request_body=body,
        ),
        ToolSpec(
            name=status,
            description=f"Gets this run's {name} job for these arguments: its state and, once it "
            "succeeded, its result artifact.",
            domain=domain, role=Role.READ, input_model=input_model, output_model=BulkJob,
            endpoint_class=endpoint_class, scope=erased_scope, fn=_find_fn(name),
        ),
    )  # fmt: skip


BULK_TOOLS: tuple[ToolSpec, ...] = (*snapshot_tools("code.repos", list_repos),)
