from collections.abc import Mapping
from types import MappingProxyType

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import (
    GraphGroup,
    GraphGroups,
    GraphUser,
    GraphUsers,
    GroupMembers,
    Member,
    OrgArgs,
    ProjectArgs,
    ProjectMemberships,
    SubjectKind,
)

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, list_values, segment, untrusted
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# The Graph API is on its own host and has no GA 7.1 version.
VSSPS = "vssps.dev.azure.com"
GRAPH_API = {"api-version": "7.1-preview.1"}
# People only: Entra and Microsoft accounts. Build and service identities are other subject types.
USER_SUBJECT_TYPES = "aad,msa"
# Graph subject types, the descriptor's prefix, as the Graph API documents them. A type not
# listed is "other": it is reported, never guessed.
SUBJECT_KINDS: Mapping[str, SubjectKind] = MappingProxyType(
    {
        "aad": "user",
        "msa": "user",
        "imp": "user",
        "bnd": "user",
        "aadgp": "group",
        "vssgp": "group",
        "svc": "service",
        "s2s": "service",
        "aadsp": "service",
    }
)


def groups_params(scope_descriptor: str) -> dict[str, str]:
    return {**GRAPH_API, "scopeDescriptor": scope_descriptor}


def _text(value: JsonValue, what: str, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise unreadable(what, f"{field} is not a string")
    return value


def _member(raw: dict[str, JsonValue], what: str) -> Member:
    descriptor = _text(raw.get("memberDescriptor"), what, "memberDescriptor")
    kind = SUBJECT_KINDS.get(descriptor.partition(".")[0], "other")
    return provider_record(Member, {"descriptor": descriptor, "kind": kind}, what)


async def _project(ctx: ToolContext, project: str) -> tuple[str, str]:
    path = f"/_apis/projects/{segment(project)}"
    raw = await get_object(ctx, path, API_7_1)
    return _text(raw.get("id"), path, "id"), _text(raw.get("name"), path, "name")


async def _descriptor_of(ctx: ToolContext, project_id: str) -> str:
    path = f"/_apis/graph/descriptors/{segment(project_id)}"
    body = json_object((await ctx.ado.get(path, host=VSSPS, params=GRAPH_API)).json(), path)
    return _text(body.get("value"), path, "value")


async def _scope_descriptor(ctx: ToolContext, project: str) -> str:
    project_id, _ = await _project(ctx, project)
    return await _descriptor_of(ctx, project_id)


# The groups in the project's scope, without their members (identity.group; ADR-046).
async def list_groups_fn(ctx: ToolContext, args: ProjectArgs) -> GraphGroups:
    project_id, project_name = await _project(ctx, args.project)
    scope = await _descriptor_of(ctx, project_id)
    path = "/_apis/graph/groups"
    groups = [
        provider_record(
            GraphGroup,
            {
                "descriptor": raw.get("descriptor"),
                "display_name": raw.get("displayName"),
                "principal_name": raw.get("principalName"),
                "description": untrusted(
                    raw.get("description"), f"ado:group/{raw.get('originId')}#description"
                ),
                "origin": raw.get("origin"),
                "origin_id": raw.get("originId"),
                "project_id": project_id,
                "project_name": project_name,
            },
            path,
        )
        for raw in await list_values(ctx, path, groups_params(scope), host=VSSPS)
    ]
    return GraphGroups(items=tuple(groups))


# Groups in the project's scope, team groups included, each with its direct members. Members of
# nested groups and of Entra groups are not expanded: that is ado.graph.expand_memberships
# (doc 10, 8.3).
async def list_memberships_fn(ctx: ToolContext, args: ProjectArgs) -> ProjectMemberships:
    scope = await _scope_descriptor(ctx, args.project)
    path = "/_apis/graph/groups"
    groups: list[GroupMembers] = []
    for group in await list_values(ctx, path, groups_params(scope), host=VSSPS):
        descriptor = _text(group.get("descriptor"), path, "descriptor")
        members = await _members(ctx, f"/_apis/graph/memberships/{segment(descriptor)}")
        groups.append(
            provider_record(
                GroupMembers,
                {
                    "descriptor": descriptor,
                    "principal_name": group.get("principalName"),
                    "members": [m.model_dump() for m in members],
                },
                path,
            )
        )
    return ProjectMemberships(items=tuple(groups))


async def _members(ctx: ToolContext, path: str) -> list[Member]:
    params = {**GRAPH_API, "direction": "down"}
    raw = await list_values(ctx, path, params, host=VSSPS)
    return [_member(item, path) for item in raw]


# Every person in the organization, page by page (identity.user; ADR-046).
async def list_users_fn(ctx: ToolContext, args: OrgArgs) -> GraphUsers:
    path = "/_apis/graph/users"
    params = {**GRAPH_API, "subjectTypes": USER_SUBJECT_TYPES}
    users = [
        provider_record(
            GraphUser,
            {
                "descriptor": raw.get("descriptor"),
                "display_name": raw.get("displayName"),
                "principal_name": raw.get("principalName"),
                "mail_address": raw.get("mailAddress") or None,
                "origin": raw.get("origin"),
                "origin_id": raw.get("originId"),
                "meta_type": raw.get("metaType") or None,
            },
            path,
        )
        for raw in await list_values(ctx, path, params, host=VSSPS)
    ]
    return GraphUsers(items=tuple(users))


list_memberships = tool(
    name="ado.graph.list_memberships",
    description=(
        "Lists every group of a project, team groups included, with the descriptor and kind "
        "(user, group, service) of each direct member. Nested and Entra groups are not expanded."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=ProjectMemberships,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_memberships_fn)

list_groups = tool(
    name="ado.graph.list_groups",
    description=(
        "Lists every group of a project, team groups included, with its name, origin (vsts for"
        " an ADO group, aad for an Entra group) and description. Members are not listed."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=GraphGroups,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_groups_fn)

list_users = tool(
    name="ado.graph.list_users",
    description=(
        "Lists every person in the organization (Entra and Microsoft accounts) with display"
        " name, principal name, mail address, origin and whether the directory marks them a"
        " member or a guest. Service identities are not listed."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=GraphUsers,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_users_fn)
