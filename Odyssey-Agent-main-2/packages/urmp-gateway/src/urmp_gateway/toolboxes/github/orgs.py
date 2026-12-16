from urllib.parse import quote

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, WouldResult
from urmp_contracts.tools.github import Organization, OrgBaseline, OrgNameArgs

from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.writes import plan_write
from urmp_gateway.toolboxes.records import json_object, provider_record


def org_scope(args: OrgNameArgs | OrgBaseline) -> Scope:
    return Scope(provider="github", org=args.org)


def _org_path(org: str) -> str:
    return f"/orgs/{quote(org, safe='')}"


async def get_org_fn(ctx: ToolContext, args: OrgNameArgs) -> Organization:
    path = _org_path(args.org)
    body = json_object((await ctx.github.get(path)).json(), path)
    plan = body.get("plan")
    return provider_record(
        Organization,
        {
            "id": body.get("id"),
            "login": body.get("login"),
            "plan": plan.get("name") if isinstance(plan, dict) else None,
        },
        path,
    )


get_org = tool(
    name="github.orgs.get",
    description="Gets an organization's id, login and plan name.",
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=Organization,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(get_org_fn)


def _baseline(org: str, body: dict[str, JsonValue], path: str) -> OrgBaseline:
    return provider_record(
        OrgBaseline,
        {
            "org": org,
            "default_repository_permission": body.get("default_repository_permission"),
            "members_can_create_repositories": body.get("members_can_create_repositories"),
        },
        path,
    )


async def get_baseline_fn(ctx: ToolContext, args: OrgNameArgs) -> OrgBaseline:
    path = _org_path(args.org)
    return _baseline(args.org, json_object((await ctx.github.get(path)).json(), path), path)


get_baseline = tool(
    name="github.orgs.get_baseline",
    description="Gets an organization's default repository permission and whether members "
    "can create repositories.",
    domain=Domain.GOVERNANCE,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=OrgBaseline,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(get_baseline_fn)


def _baseline_body(args: OrgBaseline) -> dict[str, JsonValue]:
    return {
        "default_repository_permission": args.default_repository_permission,
        "members_can_create_repositories": args.members_can_create_repositories,
    }


async def plan_baseline(ctx: ToolContext, args: OrgBaseline) -> WouldResult:
    current = await get_baseline_fn(ctx, OrgNameArgs(org=args.org))
    path = _org_path(args.org)
    return plan_write(
        "github.orgs.update_baseline", "PATCH", path, _baseline_body(args), args, current
    )


async def update_baseline_fn(ctx: ToolContext, args: OrgBaseline) -> OrgBaseline:
    path = _org_path(args.org)
    response = await ctx.github.patch(path, json=_baseline_body(args))
    return _baseline(args.org, json_object(response.json(), path), path)


def baseline_key(args: OrgBaseline) -> tuple[str, ...]:
    return (args.org,)


update_baseline = tool(
    name="github.orgs.update_baseline",
    description="Sets an organization's default repository permission and whether members "
    "can create repositories; returns the settings GitHub then holds.",
    domain=Domain.GOVERNANCE,
    role=Role.EXECUTE,
    input_model=OrgBaseline,
    output_model=OrgBaseline,
    endpoint_class="github.rest.write",
    scope=org_scope,
    natural_key=baseline_key,
    read_back="github.orgs.get_baseline",
    dry_run=plan_baseline,
)(update_baseline_fn)
