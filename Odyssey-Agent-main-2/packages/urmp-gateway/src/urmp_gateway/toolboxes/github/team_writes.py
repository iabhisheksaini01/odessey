from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import FieldChange, Role, ToolErrorCode, WouldResult
from urmp_contracts.tools.github import TeamPresence, TeamRef, TeamRepoGrants, TeamState

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import org_path
from urmp_gateway.toolboxes.github.teams import team_members, team_repos
from urmp_gateway.toolboxes.github.writes import (
    TEAM,
    pending,
    plan_create,
    plan_delete,
    plan_update,
    ref,
    resolved,
)
from urmp_gateway.toolboxes.records import json_object, provider_record

# Teams and their repository roles (doc 10, 10.3; ADR-059). Both writes add: a team keeps the
# members and grants it has, and the plan adds the ones it names.
PERMISSION = {"read": "pull", "triage": "triage", "write": "push", "maintain": "maintain",
              "admin": "admin"}  # fmt: skip


def team_scope(args: TeamRef | TeamState | TeamRepoGrants) -> Scope:
    return Scope(provider="github", org=args.org)


def team_key(args: TeamRef | TeamState | TeamRepoGrants) -> tuple[str, ...]:
    return (args.org, args.slug)


async def _team(ctx: ToolContext, org: str, slug: str) -> dict[str, JsonValue] | None:
    path = org_path(org, "teams", slug)
    try:
        return json_object((await ctx.github.get(path)).json(), path)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return None


async def get_team_fn(ctx: ToolContext, args: TeamRef) -> TeamState:
    path = org_path(args.org, "teams", args.slug)
    body = json_object((await ctx.github.get(path)).json(), path)
    parent = body.get("parent")
    members = await team_members(ctx, args.org, args.slug)
    fields: dict[str, JsonValue] = {
        "org": args.org, "slug": args.slug, "privacy": body.get("privacy"),
        "parent": parent.get("slug") if isinstance(parent, dict) else None,
        "members": [m.model_dump(mode="json") for m in members],
    }  # fmt: skip
    return provider_record(TeamState, fields, path)


# GitHub's create takes parent_team_id as an integer only and refuses null (ADR-068); a team
# without a parent sends none.
def team_body(args: TeamState) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {"name": args.slug, "privacy": args.privacy}
    if args.parent:
        body["parent_team_id"] = ref(TEAM, args.parent)
    return body


async def plan_team(ctx: ToolContext, args: TeamState) -> WouldResult:
    tool_name = "github.teams.put"
    parent = await _team(ctx, args.org, args.parent) if args.parent else None
    waits = []
    if args.parent and parent is None:
        waits.append(pending("parent team exists", f"{args.parent} is created earlier in the plan"))
    body = team_body(args)
    if await _team(ctx, args.org, args.slug) is None:
        return plan_create(tool_name, "POST", org_path(args.org, "teams"), body, waits)
    current = await get_team_fn(ctx, TeamRef(org=args.org, slug=args.slug))
    now = current.model_dump(mode="json")
    # Writes only add (ADR-059): a team keeps a parent the plan does not name.
    diff = [FieldChange(path=f, current=now[f], proposed=getattr(args, f))
            for f in ("privacy", "parent")
            if now[f] != getattr(args, f) and (f != "parent" or args.parent)]  # fmt: skip
    missing = [m for m in args.members if m not in current.members]
    if missing:
        diff.append(FieldChange(path="members", current=now["members"],
                                proposed=[m.model_dump(mode="json") for m in missing]))  # fmt: skip
    return plan_update(tool_name, "PATCH", org_path(args.org, "teams", args.slug), body, now,
                       diff, waits)  # fmt: skip


async def put_team_fn(ctx: ToolContext, args: TeamState) -> TeamState:
    parent = await _team(ctx, args.org, args.parent) if args.parent else None
    if args.parent and parent is None:
        raise GatewayError(
            ToolErrorCode.PRECONDITION_FAILED, f"parent team {args.parent} is missing"
        )
    body = team_body(args)
    if args.parent and parent is not None:
        ids = {ref(TEAM, args.parent): parent.get("id")}
        body["parent_team_id"] = resolved(body["parent_team_id"], ids)
    if await _team(ctx, args.org, args.slug) is None:
        await ctx.github.post(org_path(args.org, "teams"), json=body)
    else:
        await ctx.github.patch(org_path(args.org, "teams", args.slug), json=body)
    have = set(await team_members(ctx, args.org, args.slug))
    for member in args.members:
        if member not in have:
            path = org_path(args.org, "teams", args.slug, "memberships", member.login)
            await ctx.github.put(path, json={"role": member.role})
    return await get_team_fn(ctx, TeamRef(org=args.org, slug=args.slug))


async def get_team_repos_fn(ctx: ToolContext, args: TeamRef) -> TeamRepoGrants:
    repos = await team_repos(ctx, args.org, args.slug)
    return TeamRepoGrants(org=args.org, slug=args.slug, repos=tuple(repos))


def grants_body(args: TeamRepoGrants) -> dict[str, JsonValue]:
    return {"repos": [{"name": r.name, "permission": PERMISSION.get(str(r.role), str(r.role))}
                      for r in args.repos]}  # fmt: skip


async def plan_grants(ctx: ToolContext, args: TeamRepoGrants) -> WouldResult:
    tool_name = "github.teams.grant_repos"
    path = org_path(args.org, "teams", args.slug, "repos")
    if await _team(ctx, args.org, args.slug) is None:
        waits = [pending("team exists", f"{args.slug} is created earlier in the plan")]
        return plan_create(tool_name, "PUT", path, grants_body(args), waits)
    current = await get_team_repos_fn(ctx, TeamRef(org=args.org, slug=args.slug))
    missing = [r for r in args.repos if r not in current.repos]
    now = current.model_dump(mode="json")
    wanted: list[JsonValue] = [r.model_dump(mode="json") for r in missing]
    diff = [FieldChange(path="repos", current=now["repos"], proposed=wanted)] if missing else []
    return plan_update(tool_name, "PUT", path, grants_body(args), now, diff)


async def grant_repos_fn(ctx: ToolContext, args: TeamRepoGrants) -> TeamRepoGrants:
    have = set(await team_repos(ctx, args.org, args.slug))
    for repo in args.repos:
        if repo in have:
            continue
        path = org_path(args.org, "teams", args.slug, "repos", args.org, repo.name)
        await ctx.github.put(
            path, json={"permission": PERMISSION.get(str(repo.role), str(repo.role))}
        )
    return await get_team_repos_fn(ctx, TeamRef(org=args.org, slug=args.slug))


get_team = tool(
    name="github.teams.get",
    description="Gets one team: privacy, parent and members with their team role.",
    domain=Domain.IDENTITY, role=Role.READ, input_model=TeamRef, output_model=TeamState,
    endpoint_class="github.rest.read", scope=team_scope,
)(get_team_fn)  # fmt: skip

put_team = tool(
    name="github.teams.put",
    description="Creates a team or updates its privacy, sets the parent named, and adds the "
    "members named; never removes a member or a parent.",
    domain=Domain.IDENTITY, role=Role.EXECUTE, input_model=TeamState, output_model=TeamState,
    endpoint_class="github.rest.write", scope=team_scope, natural_key=team_key,
    read_back="github.teams.get", dry_run=plan_team, request_body=team_body,
)(put_team_fn)  # fmt: skip

get_team_repos = tool(
    name="github.teams.get_repos",
    description="Gets the repositories a team holds a role on, with the role.",
    domain=Domain.IDENTITY, role=Role.READ, input_model=TeamRef, output_model=TeamRepoGrants,
    endpoint_class="github.rest.read", scope=team_scope,
)(get_team_repos_fn)  # fmt: skip

grant_repos = tool(
    name="github.teams.grant_repos",
    description="Gives a team the role named on each repository named; never removes a role.",
    domain=Domain.IDENTITY, role=Role.EXECUTE, input_model=TeamRepoGrants,
    output_model=TeamRepoGrants, endpoint_class="github.rest.write", scope=team_scope,
    natural_key=team_key, read_back="github.teams.get_repos", dry_run=plan_grants,
    request_body=grants_body,
)(grant_repos_fn)  # fmt: skip


# A rollback undoes a team this run created (ADR-078). Child teams are undone first, as the
# rollback runs in reverse order; GitHub would delete them with their parent anyway.
async def find_team_fn(ctx: ToolContext, args: TeamRef) -> TeamPresence:
    found = await _team(ctx, args.org, args.slug)
    return TeamPresence(org=args.org, slug=args.slug, exists=found is not None)


async def plan_delete_team(ctx: ToolContext, args: TeamRef) -> WouldResult:
    found = await _team(ctx, args.org, args.slug)
    current: dict[str, JsonValue] | None = {"slug": args.slug, "exists": True} if found else None
    return plan_delete("github.teams.delete", org_path(args.org, "teams", args.slug), current)


async def delete_team_fn(ctx: ToolContext, args: TeamRef) -> TeamPresence:
    if await _team(ctx, args.org, args.slug) is not None:
        await ctx.github.delete(org_path(args.org, "teams", args.slug))
    return await find_team_fn(ctx, args)


find_team = tool(
    name="github.teams.find",
    description="Says whether a team exists, by slug.",
    domain=Domain.IDENTITY, role=Role.READ, input_model=TeamRef, output_model=TeamPresence,
    endpoint_class="github.rest.read", scope=team_scope,
)(find_team_fn)  # fmt: skip

delete_team = tool(
    name="github.teams.delete",
    description="Deletes a team the run created, when a rollback undoes it.",
    domain=Domain.IDENTITY, role=Role.EXECUTE, input_model=TeamRef, output_model=TeamPresence,
    endpoint_class="github.rest.write", scope=team_scope, natural_key=team_key,
    read_back="github.teams.find", dry_run=plan_delete_team,
)(delete_team_fn)  # fmt: skip
