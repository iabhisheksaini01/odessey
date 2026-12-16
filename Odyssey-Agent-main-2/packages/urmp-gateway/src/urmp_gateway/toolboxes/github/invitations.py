from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import email_digest
from urmp_contracts.envelopes import Role
from urmp_contracts.tools.github import OrgInvitation, OrgInvitations, OrgNameArgs

from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path
from urmp_gateway.toolboxes.github.orgs import org_scope
from urmp_gateway.toolboxes.records import provider_record

# Pending invitations to the target organization (doc 10, 9.1; ADR-055). An address leaves the
# gateway only as the SHA-256 of its lowercase form.


def _email_digest(value: JsonValue) -> JsonValue:
    return email_digest(value) if isinstance(value, str) else None


async def list_invitations_fn(ctx: ToolContext, args: OrgNameArgs) -> OrgInvitations:
    path = org_path(args.org, "invitations")
    found = [
        provider_record(
            OrgInvitation,
            {
                "id": item.get("id"),
                "login": item.get("login"),
                "email_sha256": _email_digest(item.get("email")),
                "role": item.get("role"),
                "team_count": item.get("team_count"),
            },
            path,
        )
        for item in await listed(ctx, path)
    ]
    return OrgInvitations(items=tuple(found))


list_invitations = tool(
    name="github.orgs.list_invitations",
    description="Lists an organization's pending invitations: login or address hash, role and "
    "team count.",
    domain=Domain.IDENTITY,
    role=Role.READ,
    input_model=OrgNameArgs,
    output_model=OrgInvitations,
    endpoint_class="github.rest.read",
    scope=org_scope,
)(list_invitations_fn)
