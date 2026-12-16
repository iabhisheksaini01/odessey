import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel, JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.envelopes import (
    ArtifactHandle,
    CallerContext,
    Role,
    ToolErrorCode,
    ToolResult,
    WouldResult,
)
from urmp_contracts.errors import describe_validation_error
from urmp_contracts.tools.gateway import GatewayPolicy
from urmp_secrets.store import SecretStore

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.jobs import BulkJobStore
from urmp_gateway.pipeline.authn import CallerTokenVerifier
from urmp_gateway.pipeline.authz import (
    ApprovedManifests,
    SkillGrants,
    authorize,
    can_list,
    check_approved_args,
    check_approved_body,
    check_arguments,
)
from urmp_gateway.pipeline.idempotency import (
    IdempotentWriter,
    OperationStore,
    planning_context,
)
from urmp_gateway.pipeline.ledger import Ledger, LedgerEntry
from urmp_gateway.pipeline.redact import redact_error
from urmp_gateway.pipeline.scope import ScopePolicy
from urmp_gateway.pipeline.shape import ResponseShaper
from urmp_gateway.registry import PlanFn, ToolContext, ToolRegistry, ToolSpec
from urmp_gateway.toolboxes.github.attested import AttestedMap
from urmp_gateway.toolboxes.http import ProviderHttp

# Same message for unknown and forbidden tools, so a caller cannot probe what exists.
UNAVAILABLE = "tool is not available to this caller"

SANDBOX_CLIENT = "github_sandbox"


# A sandbox principal reaches GitHub only through the sandbox org's credential, and nobody else
# ever does (ADR-065); it reaches no other provider.
def clients_for(
    caller: CallerContext, clients: Mapping[str, ProviderHttp]
) -> Mapping[str, ProviderHttp]:
    if caller.principal_kind != "sandbox":
        return {name: client for name, client in clients.items() if name != SANDBOX_CLIENT}
    sandbox = clients.get(SANDBOX_CLIENT)
    if sandbox is None:
        raise denied("no sandbox org is configured")
    return {"github": sandbox}


def utc_now() -> datetime:
    return datetime.now(UTC)


def _args_hash(args: Mapping[str, JsonValue]) -> str:
    try:
        return sha256_digest(canonical_json(dict(args)))
    except (TypeError, ValueError):
        return sha256_digest(b"<not json>")


def _validate_args(spec: ToolSpec, args: Mapping[str, JsonValue]) -> ContractModel:
    try:
        return spec.input_model.model_validate(dict(args))
    except ValidationError as error:
        raise GatewayError(
            ToolErrorCode.SCHEMA_INVALID, f"invalid arguments: {describe_validation_error(error)}"
        ) from None


# Step 9: a dry run of a write tool runs its planner instead of the write (doc 10, 2.7).
async def _plan(
    spec: ToolSpec, planner: PlanFn, ctx: ToolContext, args: ContractModel
) -> WouldResult:
    plan = await planner(ctx, args)
    if not isinstance(plan, WouldResult) or plan.tool != spec.name:
        raise TypeError(f"{spec.name} returned a plan for another tool")
    return plan


@dataclass(slots=True)
class _Call:
    tool: str
    args_sha256: str
    caller: CallerContext | None = None
    started: float = field(default_factory=time.perf_counter)
    created: bool = False


# handle_tool_call (doc 10, 2.1). Steps in this version: 1-2 authenticate, 3 authorize,
# 4 validate, 5 scope, 6 idempotency (writes, ADR-016), 9 dry-run (ADR-015), 10 provider call,
# 11 response shaping (ADR-018), 12 ledger, with a started row before each write is sent. Rate
# budget and credentials (7, 8) run per provider request inside the tool's ctx.ado / ctx.github
# (ADR-014, ADR-017). Telemetry (13) comes later.
@dataclass(slots=True)
class Gateway:
    registry: ToolRegistry
    verifier: CallerTokenVerifier
    skill_tools: Mapping[str, SkillGrants]
    manifests: ApprovedManifests
    scopes: ScopePolicy
    ledger: Ledger
    operations: OperationStore
    shaper: ResponseShaper
    clock: Callable[[], datetime] = utc_now
    clients: Mapping[str, ProviderHttp] = field(default_factory=dict)
    jobs: BulkJobStore | None = None
    # None configured: the lookup reports itself not available (ADR-053).
    attested: AttestedMap = field(default_factory=AttestedMap)
    secrets: SecretStore | None = None
    # What this gateway enforces, computed at start-up (ADR-060).
    policy: GatewayPolicy | None = None

    async def list_tools(self, token: str) -> list[ToolSpec]:
        caller = self.verifier.verify(token)
        return [s for s in self.registry.all() if can_list(caller, s, self.skill_tools)]

    async def handle_tool_call(
        self, token: str, tool: str, args: Mapping[str, JsonValue]
    ) -> ToolResult[BaseModel]:
        call = _Call(tool=tool, args_sha256=_args_hash(args))
        try:
            shaped = await self._run(call, token, args)
        except GatewayError as error:
            ledger_id = await self._record(call, f"error:{error.code}")
            return ToolResult[BaseModel](
                status="error", error=redact_error(error.to_tool_error()), ledger_id=ledger_id
            )
        except Exception:
            await self._record(call, "error:INTERNAL")
            raise
        if isinstance(shaped, ArtifactHandle):
            ref = shaped.artifact
            ledger_id = await self._record(call, "ok", artifact=f"s3://{ref.bucket}/{ref.key}")
            return ToolResult[BaseModel](status="ok", artifact=shaped, ledger_id=ledger_id)
        ledger_id = await self._record(call, "ok")
        return ToolResult[BaseModel](status="ok", data=shaped, ledger_id=ledger_id,
                                     created=call.created)  # fmt: skip

    async def _run(
        self, call: _Call, token: str, args: Mapping[str, JsonValue]
    ) -> ContractModel | ArtifactHandle:
        call.caller = caller = self.verifier.verify(token)
        spec = self.registry.get(call.tool)
        if spec is None or not can_list(caller, spec, self.skill_tools):
            raise denied(UNAVAILABLE)
        approved = await authorize(caller, spec, self.skill_tools, self.manifests)
        parsed = _validate_args(spec, args)
        check_arguments(
            caller, spec, parsed.model_dump(mode="json", by_alias=True), self.skill_tools
        )
        self.scopes.check(caller, spec.scope(parsed))
        check_approved_args(approved, parsed)
        check_approved_body(approved, spec, parsed)
        ctx = ToolContext(
            caller=caller,
            tool=spec.name,
            endpoint_class=spec.endpoint_class,
            clients=clients_for(caller, self.clients),
            jobs=self.jobs,
            attested=self.attested,
            policy=self.policy,
            secrets=self.secrets,
        )
        if spec.role is Role.READ:
            output = await spec.fn(ctx, parsed)
        elif caller.dry_run and spec.dry_run is not None:
            planning = planning_context(self.registry, spec, ctx)
            plan = await _plan(spec, spec.dry_run, planning, parsed)
            return await self.shaper.shape(caller, spec.name, plan, part="dry_run")
        elif spec.role is Role.BULK:
            # A bulk start is idempotent by its job, whose id comes from the run, tool and
            # arguments (ADR-044); a rerun after a failure requeues that job (ADR-070).
            output = await spec.fn(ctx, parsed)
        else:
            writer = IdempotentWriter(self.registry, self.operations, self.clock)

            async def started() -> None:
                await self._record(call, "started")

            written = await writer.execute(spec, ctx, parsed, before_send=started)
            output, call.created = written.output, written.created
        if not isinstance(output, spec.output_model):
            raise TypeError(f"{spec.name} returned {type(output).__name__}")
        return await self.shaper.shape(caller, spec.name, output)

    async def _record(self, call: _Call, outcome: str, artifact: str | None = None) -> str:
        caller = call.caller
        row = await self.ledger.append(
            LedgerEntry(
                at=self.clock(),
                run_id=caller.run_id if caller else None,
                tenant=caller.tenant if caller else self.scopes.tenant,
                principal=caller.principal if caller else "unauthenticated",
                role=str(caller.role) if caller else "none",
                skill=caller.skill if caller else None,
                tool=call.tool,
                dry_run=caller.dry_run if caller else False,
                operation_id=caller.operation_id if caller else None,
                manifest_hash=caller.manifest_hash if caller else None,
                args_sha256=call.args_sha256,
                outcome=outcome,
                provider_status=None,
                latency_ms=round((time.perf_counter() - call.started) * 1000),
                artifact_ref=artifact,
            )
        )
        return str(row.ledger_id)
