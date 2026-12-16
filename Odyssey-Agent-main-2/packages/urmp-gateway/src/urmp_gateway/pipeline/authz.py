from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import (
    WRITE_ROLES,
    CallerContext,
    Role,
    request_body_hash,
    tool_allowlist_hash,
)
from urmp_contracts.manifests import args_digest
from urmp_contracts.skills import ArgConstraint
from urmp_contracts.tool_errors import ToolErrorCode

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.registry import ToolSpec

# "role ⊇ tool.role" (doc 10, 2.1): a writer may also read; bulk and execute are separate.
ROLE_GRANTS: Mapping[Role, frozenset[Role]] = MappingProxyType(
    {
        Role.READ: frozenset({Role.READ}),
        Role.EXECUTE: frozenset({Role.READ, Role.EXECUTE}),
        Role.BULK: frozenset({Role.READ, Role.BULK}),
        Role.ADMIN: frozenset(Role),
    }
)


# An agent skill's read grants from tools.yaml: tool name to argument name to constraint
# (ADR-024). The allow-list is the tool names.
SkillGrants = Mapping[str, Mapping[str, ArgConstraint]]


# What an operation was approved with: its arguments, hashed, and the request body its dry run
# would send (None where the manifest records none, as for a delete).
@dataclass(frozen=True, slots=True)
class ApprovedOperation:
    args_sha256: str
    body_sha256: str | None = None


# The operations of the approved manifest the caller names; None when the caller's run has no
# such approved manifest (ADR-043).
class ApprovedManifests(Protocol):
    async def operations(self, caller: CallerContext) -> Mapping[str, ApprovedOperation] | None: ...


# For unit tests: manifest hash to operation id to what it was approved with, for any run.
@dataclass(frozen=True, slots=True)
class InMemoryManifests:
    approved: Mapping[str, Mapping[str, ApprovedOperation]]

    async def operations(self, caller: CallerContext) -> Mapping[str, ApprovedOperation] | None:
        return self.approved.get(caller.manifest_hash or "")


def _skill_problem(
    caller: CallerContext, spec: ToolSpec, skill_tools: Mapping[str, SkillGrants]
) -> str | None:
    if caller.principal_kind != "agent":
        return None
    tools = skill_tools.get(caller.skill or "")
    if tools is None:
        return "caller skill is not in the loaded skill pack"
    if caller.tool_allowlist_hash != tool_allowlist_hash(tools):
        return "caller tool allow-list does not match the loaded skill"
    if spec.name not in tools:
        return "tool is not in the caller skill"
    return None


def _static_problem(
    caller: CallerContext, spec: ToolSpec, skill_tools: Mapping[str, SkillGrants]
) -> str | None:
    if spec.role not in ROLE_GRANTS[caller.role]:
        return "caller role cannot use this tool"
    if spec.sandbox_only and caller.principal_kind != "sandbox":
        return "tool is for the rule sandbox only"
    return _skill_problem(caller, spec, skill_tools)


# tools/list uses the same rules as tools/call, minus the per-call manifest check (doc 10, 2.3).
def can_list(caller: CallerContext, spec: ToolSpec, skill_tools: Mapping[str, SkillGrants]) -> bool:
    return _static_problem(caller, spec, skill_tools) is None


# Pipeline step 3. For a write under a manifest, returns what the operation was approved with,
# which the handler compares once the arguments are validated.
async def authorize(
    caller: CallerContext,
    spec: ToolSpec,
    skill_tools: Mapping[str, SkillGrants],
    manifests: ApprovedManifests,
) -> ApprovedOperation | None:
    problem = _static_problem(caller, spec, skill_tools)
    if problem:
        raise denied(problem)
    needs_manifest = spec.role in WRITE_ROLES and caller.role is not Role.ADMIN
    if not needs_manifest or caller.dry_run:
        return None
    operations = await manifests.operations(caller)
    if operations is None:
        raise denied("manifest is not approved")
    approved = operations.get(caller.operation_id or "")
    if approved is None:
        raise denied("operation is not in the approved manifest")
    return approved


# After validation and the scope check: the body hash check of doc 10 (security table).
def check_approved_args(approved: ApprovedOperation | None, args: ContractModel) -> None:
    if approved is not None and args_digest(args) != approved.args_sha256:
        raise denied("arguments differ from the approved manifest")


# Doc 10, 12.1 (ADR-067): the request a write sends is the one its dry run showed. Ids looked up
# at call time are named by ref://, so the body is a function of the arguments alone; a toolbox
# that now builds another body for the same arguments is stopped before it sends anything.
def check_approved_body(
    approved: ApprovedOperation | None, spec: ToolSpec, args: ContractModel
) -> None:
    if approved is None or approved.body_sha256 is None:
        return
    if spec.request_body is None:
        raise GatewayError(ToolErrorCode.MANIFEST_MISMATCH,
                           f"{spec.name} cannot show the request it sends")  # fmt: skip
    if request_body_hash(spec.request_body(args)) != approved.body_sha256:
        why = f"{spec.name} would send another request than the approved one"
        raise GatewayError(ToolErrorCode.MANIFEST_MISMATCH, why)


# Pipeline step 4, after the arguments are validated. A constrained argument that is missing is
# refused too, so leaving it out cannot widen the call. The value is not echoed: it may be
# provider data an agent picked up.
def check_arguments(
    caller: CallerContext,
    spec: ToolSpec,
    args: Mapping[str, JsonValue],
    skill_tools: Mapping[str, SkillGrants],
) -> None:
    if caller.principal_kind != "agent":
        return
    constraints = skill_tools.get(caller.skill or "", {}).get(spec.name, {})
    for name, constraint in sorted(constraints.items()):
        if not constraint.allows(args.get(name)):
            raise denied(f"argument {name} is outside the caller skill's limits")
