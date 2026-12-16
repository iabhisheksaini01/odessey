from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import OrgNameArgs, TargetRepo, TargetRepos

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path, repo_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.records import provider_record

# The target organization's repositories (doc 10, 9.1; ADR-055), with the custom property values
# the list already carries and whether each is empty.


async def org_repos(ctx: ToolContext, org: str) -> list[dict[str, JsonValue]]:
    return await listed(ctx, org_path(org, "repos"), {"type": "all"})


# One branch is enough: an empty repository has none.
async def _empty(ctx: ToolContext, org: str, name: str) -> bool:
    path = repo_path(org, name, "branches")
    page = await ctx.github.get(path, params={"per_page": "1"})
    body = page.json()
    return isinstance(body, list) and not body


async def list_repos_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetRepos:
    path = org_path(args.org, "repos")
    found = []
    for item in await org_repos(ctx, args.org):
        name = item.get("name")
        fields: dict[str, JsonValue] = {
            "name": name,
            "id": item.get("id"),
            "visibility": item.get("visibility"),
            "archived": item.get("archived"),
            "default_branch": item.get("default_branch"),
            "empty": await _empty(ctx, args.org, name) if isinstance(name, str) else None,
            "custom_properties": item.get("custom_properties") or {},
        }
        found.append(provider_record(TargetRepo, fields, path))
    return TargetRepos(items=tuple(found))


list_repos = tool(
    name="github.repos.list",
    description="Lists an organization's repositories with visibility, archived, default branch, "
    "custom property values and whether each is empty (has no branch).",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=TargetRepos,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(list_repos_fn)
