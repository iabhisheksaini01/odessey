from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import sha256_hex
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.ado import GroupMembership, GroupMemberships, OrgArgs

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import list_values, segment
from urmp_gateway.toolboxes.ado.core import org_scope
from urmp_gateway.toolboxes.ado.graph import GRAPH_API, USER_SUBJECT_TYPES, VSSPS
from urmp_gateway.toolboxes.ado.identities import Kind, group_principal, principal_of_subject
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable

# Every group's direct members, organization groups included (identity.membership; ADR-054).
# Nested groups are members too; the access engine expands them. Each subject is resolved once;
# a service identity is left out, since no record names it.


# The groups and users lists already name most members by descriptor; only a member in neither
# (a group of another scope, say) is looked up, once. This keeps the read count near one per
# group, inside the ADO budget (ADR-054).
async def _known(
    ctx: ToolContext, groups: list[dict[str, JsonValue]]
) -> dict[str, tuple[Kind, str, str]]:
    known: dict[str, tuple[Kind, str, str]] = {}
    for group in groups:
        if isinstance(descriptor := group.get("descriptor"), str):
            known[descriptor] = ("group", *group_principal(group))
    params = {**GRAPH_API, "subjectTypes": USER_SUBJECT_TYPES}
    for user in await list_values(ctx, "/_apis/graph/users", params, host=VSSPS):
        if isinstance(descriptor := user.get("descriptor"), str):
            known[descriptor] = ("identity", str(user.get("origin")), str(user.get("originId")))
    return known


async def list_group_memberships_fn(ctx: ToolContext, args: OrgArgs) -> GroupMemberships:
    path = "/_apis/graph/groups"
    groups = await list_values(ctx, path, GRAPH_API, host=VSSPS)
    resolved = await _known(ctx, groups)
    # A membership is a pair, listed once.
    rows: dict[str, GroupMembership] = {}
    for group in groups:
        descriptor = group.get("descriptor")
        if not isinstance(descriptor, str) or not descriptor:
            raise unreadable(path, "a group has no descriptor")
        scope, source_id = group_principal(group)
        members = f"/_apis/graph/memberships/{segment(descriptor)}"
        params = {**GRAPH_API, "direction": "down"}
        for item in await list_values(ctx, members, params, host=VSSPS):
            member = json_object(item, members).get("memberDescriptor")
            if not isinstance(member, str) or not member:
                raise unreadable(members, "a membership has no member descriptor")
            if member not in resolved:
                resolved[member] = await principal_of_subject(ctx, member)
            kind, member_scope, member_id = resolved[member]
            if kind == "other":
                continue
            key = sha256_hex(f"{scope}\n{source_id}\n{member_scope}\n{member_id}".encode())
            values = {
                "key": key[:24], "group_scope": scope, "group_source_id": source_id,
                "member_kind": kind, "member_scope": member_scope, "member_source_id": member_id,
            }  # fmt: skip
            rows.setdefault(key[:24], provider_record(GroupMembership, values, members))
    ordered = sorted(
        rows.values(),
        key=lambda r: (r.group_scope, r.group_source_id, r.member_scope, r.member_source_id),
    )
    return GroupMemberships(items=tuple(ordered))


list_group_memberships = tool(
    name="ado.graph.list_group_memberships",
    description=(
        "Lists every group's direct members, organization and project groups alike: the group"
        " and the member as their user or group records name them. Nested groups are not"
        " expanded; service identities are left out."
    ),
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgArgs,
    output_model=GroupMemberships,
    endpoint_class="ado.rest.read",
    scope=org_scope,
)(list_group_memberships_fn)
