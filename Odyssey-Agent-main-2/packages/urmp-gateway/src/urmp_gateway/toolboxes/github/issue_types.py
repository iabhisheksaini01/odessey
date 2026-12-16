from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode, WouldResult
from urmp_contracts.tools.github import (
    IssueTypeRef,
    IssueTypeState,
    OrgNameArgs,
    TargetIssueType,
    TargetIssueTypes,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.github.writes import Method, plan_write
from urmp_gateway.toolboxes.records import json_object, provider_record

# Organization issue types (doc 10, 12.3; ADR-069), by name. A put creates the type or sets its
# color and whether it is enabled; it never sets a description, so one GitHub or a person wrote
# is kept.


def issue_type_scope(args: IssueTypeRef | IssueTypeState) -> Scope:
    return Scope(provider="github", org=args.org)


def issue_type_key(args: IssueTypeState) -> tuple[str, ...]:
    return (args.org, args.name)


async def _all(ctx: ToolContext, org: str) -> list[dict[str, JsonValue]]:
    return await listed(ctx, org_path(org, "issue-types"))


def _state(org: str, raw: dict[str, JsonValue], path: str) -> IssueTypeState:
    values = {"org": org, "name": raw.get("name"), "color": raw.get("color"),
              "is_enabled": raw.get("is_enabled")}  # fmt: skip
    return provider_record(IssueTypeState, values, path)


async def _find(ctx: ToolContext, org: str, name: str) -> dict[str, JsonValue] | None:
    return next((t for t in await _all(ctx, org) if t.get("name") == name), None)


async def list_issue_types_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetIssueTypes:
    path = org_path(args.org, "issue-types")
    found = [
        provider_record(TargetIssueType, {"id": raw.get("id"), "name": raw.get("name"),
                                          "color": raw.get("color"),
                                          "is_enabled": raw.get("is_enabled")}, path)
        for raw in await _all(ctx, args.org)
    ]  # fmt: skip
    return TargetIssueTypes(items=tuple(sorted(found, key=lambda t: t.name)))


async def get_issue_type_fn(ctx: ToolContext, args: IssueTypeRef) -> IssueTypeState:
    found = await _find(ctx, args.org, args.name)
    if found is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"no issue type {args.name}")
    return _state(args.org, found, org_path(args.org, "issue-types"))


def issue_type_body(args: IssueTypeState) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {"name": args.name, "is_enabled": args.is_enabled}
    if args.color is not None:
        body["color"] = args.color
    return body


async def plan_issue_type(ctx: ToolContext, args: IssueTypeState) -> WouldResult:
    found = await _find(ctx, args.org, args.name)
    base = org_path(args.org, "issue-types")
    current = _state(args.org, found, base) if found is not None else None
    path = f"{base}/{found.get('id')}" if found is not None else base
    method: Method = "PUT" if found is not None else "POST"
    return plan_write("github.issue_types.put", method, path, issue_type_body(args), args, current)


async def put_issue_type_fn(ctx: ToolContext, args: IssueTypeState) -> IssueTypeState:
    found = await _find(ctx, args.org, args.name)
    base = org_path(args.org, "issue-types")
    if found is None:
        response = await ctx.github.post(base, json=issue_type_body(args))
    else:
        response = await ctx.github.put(f"{base}/{found.get('id')}", json=issue_type_body(args))
    return _state(args.org, json_object(response.json(), base), base)


list_issue_types = tool(
    name="github.issue_types.list",
    description="Lists the organization's issue types with their color and whether each is "
    "enabled.",
    domain=Domain.WORK_TRACKING, role=Role.READ, input_model=OrgNameArgs,
    output_model=TargetIssueTypes, endpoint_class="github.rest.read", scope=org_scope,
)(list_issue_types_fn)  # fmt: skip

get_issue_type = tool(
    name="github.issue_types.get",
    description="Gets one organization issue type by name: its color and whether it is enabled.",
    domain=Domain.WORK_TRACKING, role=Role.READ, input_model=IssueTypeRef,
    output_model=IssueTypeState, endpoint_class="github.rest.read", scope=issue_type_scope,
)(get_issue_type_fn)  # fmt: skip

put_issue_type = tool(
    name="github.issue_types.put",
    description="Creates an organization issue type by name, or sets its color and whether it "
    "is enabled; never changes its description.",
    domain=Domain.WORK_TRACKING, role=Role.EXECUTE, input_model=IssueTypeState,
    output_model=IssueTypeState, endpoint_class="github.rest.write", scope=issue_type_scope,
    natural_key=issue_type_key, read_back="github.issue_types.get", dry_run=plan_issue_type,
    request_body=issue_type_body,
)(put_issue_type_fn)  # fmt: skip
