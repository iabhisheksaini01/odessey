from collections.abc import Sequence

from pydantic import ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import CallerContext, Role, ToolError, ToolErrorCode, WouldResult
from urmp_contracts.errors import GatewayRefusedError
from urmp_contracts.foundation import (
    FoundationCheck,
    FoundationOperation,
    FoundationReport,
    FoundationSpec,
)
from urmp_contracts.tools.github import CustomProperty

from urmp_control.engines.foundation import (
    BASELINE_CHECK,
    PUT_PROPERTY,
    UPDATE_BASELINE,
    desired_baseline,
    desired_property,
    foundation_report,
    gei_check,
    planned,
    property_check_id,
    sandbox_check,
)
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.types import JsonObject

# The target foundation's gateway calls (doc 10, 6.3; ADR-043). The check runs as a worker in dry
# run: reads, and each write's plan, with nothing sent. Each approved write runs as the same
# worker under the manifest and its operation id, so the gateway holds it to the approved
# arguments.
FOUNDATION_WORKER = "worker:foundation"
GET_PROPERTY = "github.custom_properties.get"
GET_ORG = "github.orgs.get"


def foundation_caller(
    tenant: str,
    run_id: str,
    *,
    manifest_hash: str | None = None,
    operation_id: str | None = None,
) -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=FOUNDATION_WORKER,
        role=Role.EXECUTE,
        manifest_hash=manifest_hash,
        operation_id=operation_id,
        dry_run=manifest_hash is None,
    )


async def _call(tools: ToolCaller, name: str, arguments: JsonObject) -> tuple[JsonObject, str]:
    body = await tools.call(name, arguments)
    raise_if_retryable(name, body)
    ledger_id = body.get("ledger_id")
    if not isinstance(ledger_id, str) or not ledger_id:
        raise GatewayRefusedError(f"{name} returned no ledger id")
    return body, ledger_id


def _error(body: JsonObject) -> ToolError | None:
    if body.get("status") != "error":
        return None
    return ToolError.model_validate(body.get("error"))


def _data[M: ContractModel](name: str, body: JsonObject, model: type[M]) -> M:
    error = _error(body)
    if error is not None:
        raise ToolRefusedError(name, error)
    try:
        return model.model_validate(body.get("data"))
    except ValidationError:
        raise GatewayRefusedError(f"{name} returned data that breaks its contract") from None


async def _current(tools: ToolCaller, org: str, name: str) -> CustomProperty | None:
    body, _ = await _call(tools, GET_PROPERTY, {"org": org, "property_name": name})
    error = _error(body)
    if error is not None and error.code is ToolErrorCode.NOT_FOUND:
        return None
    return _data(GET_PROPERTY, body, CustomProperty)


async def _plan(
    tools: ToolCaller, run_id: str, check_id: str, tool: str, args: ContractModel
) -> tuple[FoundationCheck, FoundationOperation | None]:
    body, ledger_id = await _call(tools, tool, args.model_dump(mode="json"))
    would = _data(tool, body, WouldResult)
    return planned(run_id, check_id, args, would, ledger_id)


async def _sandbox(tools: ToolCaller, org: str | None) -> FoundationCheck:
    if org is None:
        return sandbox_check(None, None, None)
    body, ledger_id = await _call(tools, GET_ORG, {"org": org})
    error = _error(body)
    return sandbox_check(org, error.code if error else None, ledger_id)


# tools must be a dry-run caller's: the plans read the target and send nothing.
async def check_foundation(
    tools: ToolCaller, spec: FoundationSpec, *, tenant: str, run_id: str, projects: Sequence[str]
) -> FoundationReport:
    checks: list[FoundationCheck] = []
    operations: list[FoundationOperation] = []

    def add(found: tuple[FoundationCheck, FoundationOperation | None]) -> None:
        checks.append(found[0])
        if found[1] is not None:
            operations.append(found[1])

    add(await _plan(tools, run_id, BASELINE_CHECK, UPDATE_BASELINE, desired_baseline(spec)))
    for prop in spec.custom_properties:
        current = await _current(tools, spec.org, prop.name)
        desired, problems = desired_property(spec.org, prop, projects, current)
        checks.extend(problems)
        if desired is not None:
            add(await _plan(tools, run_id, property_check_id(prop.name), PUT_PROPERTY, desired))
    checks.append(await _sandbox(tools, spec.sandbox_org))
    checks.append(gei_check(spec.gei_user))
    return foundation_report(tenant, run_id, spec.org, checks, operations)


# tools must be the caller foundation_caller gives for this operation under the manifest.
async def apply_operation(tools: ToolCaller, operation: FoundationOperation) -> str:
    body, ledger_id = await _call(tools, operation.tool, operation.args)
    error = _error(body)
    if error is not None:
        raise ToolRefusedError(operation.tool, error)
    return ledger_id
