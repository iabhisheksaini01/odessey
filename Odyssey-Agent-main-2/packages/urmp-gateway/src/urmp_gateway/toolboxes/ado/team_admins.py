from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import ProjectArgs, TeamAdmin, TeamAdmins

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.ado.core import skipped, team_record
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.ado.identities import (
    SERVICE_SCOPE,
    UNRESOLVED_SCOPE,
    principal_of,
    read_identities,
)
from urmp_gateway.toolboxes.records import provider_record


# Each team's admins (doc 10, 12.3; ADR-069): ADO marks them on the team's member list. Only
# admins are resolved to their records; the member list's names and addresses stay here. A
# service or unresolved identity has no record and can never maintain a GitHub team: left out.
async def list_team_admins_fn(ctx: ToolContext, args: ProjectArgs) -> TeamAdmins:
    teams_path = f"/_apis/projects/{segment(args.project)}/teams"
    admin_of: list[tuple[str, str]] = []
    for listed in (team_record(raw, teams_path) for raw in await skipped(ctx, teams_path)):
        for member in await skipped(ctx, f"{teams_path}/{listed.id}/members"):
            identity = member.get("identity")
            if member.get("isTeamAdmin") is True and isinstance(identity, dict):
                admin_of.append((str(listed.id), str(identity.get("id"))))
    # One batched lookup for every team's admins: a person who administers two teams once.
    ids = sorted({identity for _, identity in admin_of})
    named: dict[str, tuple[str, str, str]] = {}
    for raw in await read_identities(ctx, "identityIds", ids) if ids else []:
        named[str(raw.get("id"))] = await principal_of(ctx, raw)
    admins: list[TeamAdmin] = []
    for team, identity in admin_of:
        if identity not in named:
            continue
        kind, scope, _source = named[identity]
        # A build or service identity, or one ADO no longer resolves, has no record a skill
        # extracts; the resolver names them by these scopes.
        if kind == "other" or scope in (SERVICE_SCOPE, UNRESOLVED_SCOPE):
            continue
        kind, scope, source_id = named[identity]
        values: dict[str, JsonValue] = {
            "team": team, "id": identity, "key": f"{team}:{identity}",
            "kind": kind, "scope": scope, "source_id": source_id,
        }  # fmt: skip
        admins.append(provider_record(TeamAdmin, values, teams_path))
    return TeamAdmins(items=tuple(admins))


list_team_admins = tool(
    name="ado.core.list_team_admins",
    description=(
        "Lists the admins of every team of a project, each as a user or group with the scope"
        " and origin id its own record uses. No names or mail addresses."
    ),
    domain=Domain.PROJECT,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=TeamAdmins,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_team_admins_fn)
