from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import OrgNameArgs, TargetTeam, TargetTeams, TeamMember, TeamRepo

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.records import provider_record

# The target organization's teams with their members and repositories (doc 10, 9.1; ADR-055).
ROLES = ("maintainer", "member")


async def team_members(ctx: ToolContext, org: str, slug: str) -> list[TeamMember]:
    path = org_path(org, "teams", slug, "members")
    found = [
        provider_record(TeamMember, {"login": item.get("login"), "role": role}, path)
        for role in ROLES
        for item in await listed(ctx, path, {"role": role})
    ]
    return sorted(found, key=lambda m: m.login.lower())


async def team_repos(ctx: ToolContext, org: str, slug: str) -> list[TeamRepo]:
    path = org_path(org, "teams", slug, "repos")
    found = [
        provider_record(TeamRepo, {"name": item.get("name"), "role": item.get("role_name")}, path)
        for item in await listed(ctx, path)
    ]
    return sorted(found, key=lambda r: r.name.lower())


def _parent(team: dict[str, JsonValue]) -> JsonValue:
    parent = team.get("parent")
    return parent.get("slug") if isinstance(parent, dict) else None


async def list_teams_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetTeams:
    path = org_path(args.org, "teams")
    teams = []
    for team in await listed(ctx, path):
        slug = team.get("slug")
        members = await team_members(ctx, args.org, str(slug)) if isinstance(slug, str) else []
        repos = await team_repos(ctx, args.org, str(slug)) if isinstance(slug, str) else []
        fields: dict[str, JsonValue] = {
            "slug": slug,
            "name": team.get("name"),
            "id": team.get("id"),
            "parent": _parent(team),
            "privacy": team.get("privacy"),
            "members": [m.model_dump(mode="json") for m in members],
            "repos": [r.model_dump(mode="json") for r in repos],
        }
        teams.append(provider_record(TargetTeam, fields, path))
    return TargetTeams(items=tuple(teams))


list_teams = tool(
    name="github.teams.list",
    description="Lists an organization's teams, each with its parent, privacy, members (with "
    "their team role) and repositories (with the team's role on each).",
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=TargetTeams,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(list_teams_fn)


# Every team's id by slug: a write that names teams sends their ids (ADR-059, ADR-069).
async def team_ids(ctx: ToolContext, org: str) -> dict[str, int]:
    found = {}
    for team in await listed(ctx, org_path(org, "teams")):
        slug, number = team.get("slug"), team.get("id")
        if isinstance(slug, str) and isinstance(number, int):
            found[slug] = number
    return found
