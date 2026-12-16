from typing import Literal

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.digest import email_digest
from urmp_contracts.envelopes import Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    InvitationPending,
    InvitationRef,
    InvitationState,
    InviteRequest,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, org_path
from urmp_gateway.toolboxes.github.teams import team_ids
from urmp_gateway.toolboxes.github.writes import (
    TEAM,
    USER,
    pending,
    plan_create,
    plan_delete,
    ref,
    resolved,
)
from urmp_gateway.toolboxes.records import json_object

# Invitations to the organization (doc 10, 8.3 and 10.3; ADR-053, ADR-059). An address is used
# only to send; every output names the invitee by its hash, so no address leaves the gateway.


def invite_scope(args: InviteRequest | InvitationRef) -> Scope:
    return Scope(provider="github", org=args.org)


def invitee(args: InviteRequest) -> str:
    return args.invitee


def invite_key(args: InviteRequest | InvitationRef) -> tuple[str, ...]:
    return (args.org, args.invitee if isinstance(args, InvitationRef) else invitee(args))


async def _pending(ctx: ToolContext, args: InvitationRef) -> dict[str, JsonValue] | None:
    for item in await listed(ctx, org_path(args.org, "invitations")):
        login, email = item.get("login"), item.get("email")
        digest = email_digest(email) if isinstance(email, str) else None
        if args.invitee in (login, digest):
            return item
    return None


async def find_invitation_fn(ctx: ToolContext, args: InvitationRef) -> InvitationState:
    item = await _pending(ctx, args)
    if item is not None:
        role: Literal["admin", "direct_member"] = (
            "admin" if item.get("role") == "admin" else "direct_member"
        )
        return InvitationState(org=args.org, invitee=args.invitee, role=role, pending=True)
    if not args.invitee.startswith("sha256:"):
        try:
            await ctx.github.get(org_path(args.org, "members", args.invitee))
            return InvitationState(org=args.org, invitee=args.invitee, pending=False)
        except GatewayError as error:
            if error.code is not ToolErrorCode.NOT_FOUND:
                raise
    raise GatewayError(ToolErrorCode.NOT_FOUND, "no pending invitation or membership")


def invite_body(args: InviteRequest) -> dict[str, JsonValue]:
    target: dict[str, JsonValue] = (
        {"email": args.email} if args.email else {"invitee_id": ref(USER, str(args.login))}
    )
    body: dict[str, JsonValue] = {**target, "role": args.role}
    if args.teams:
        body["team_ids"] = [ref(TEAM, team) for team in args.teams]
    return body


def _team_refs(ids: dict[str, int]) -> dict[str, JsonValue]:
    return {ref(TEAM, slug): number for slug, number in ids.items()}


async def plan_invite(ctx: ToolContext, args: InviteRequest) -> WouldResult:
    try:
        found = await find_invitation_fn(ctx, InvitationRef(org=args.org, invitee=invitee(args)))
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        ids = await team_ids(ctx, args.org) if args.teams else {}
        waits = [pending("team exists", f"{team} is created earlier in the plan")
                 for team in args.teams if team not in ids]  # fmt: skip
        return plan_create("github.orgs.invite", "POST", org_path(args.org, "invitations"),
                           invite_body(args), waits)  # fmt: skip
    return WouldResult(tool="github.orgs.invite", would=WouldAction.NOOP,
                       current=found.model_dump(mode="json"))  # fmt: skip


async def invite_fn(ctx: ToolContext, args: InviteRequest) -> InvitationState:
    body = invite_body(args)
    if args.teams:
        refs = _team_refs(await team_ids(ctx, args.org))
        body["team_ids"] = [resolved(ref(TEAM, team), refs) for team in args.teams]
    if args.login is not None:
        path = f"/users/{args.login}"
        user_id = json_object((await ctx.github.get(path)).json(), path).get("id")
        body["invitee_id"] = resolved(body["invitee_id"], {ref(USER, args.login): user_id})
    await ctx.github.post(org_path(args.org, "invitations"), json=body)
    return await find_invitation_fn(ctx, InvitationRef(org=args.org, invitee=invitee(args)))


find_invitation = tool(
    name="github.orgs.find_invitation",
    description="Finds a pending invitation or a membership by login or address hash.",
    domain=Domain.IDENTITY, role=Role.READ, input_model=InvitationRef,
    output_model=InvitationState, endpoint_class="github.rest.read", scope=invite_scope,
)(find_invitation_fn)  # fmt: skip

invite = tool(
    name="github.orgs.invite",
    description="Invites a login or an address to the organization; nothing when the person is "
    "already invited or a member.",
    domain=Domain.IDENTITY, role=Role.EXECUTE, input_model=InviteRequest,
    output_model=InvitationState, endpoint_class="github.rest.write", scope=invite_scope,
    natural_key=invite_key, read_back="github.orgs.find_invitation", dry_run=plan_invite,
    request_body=invite_body,
)(invite_fn)  # fmt: skip


# A rollback cancels an invitation this run sent while it is pending (ADR-078). Someone who
# accepted it is a member now and stays: removing a person is not a rollback's call.
async def pending_invitation_fn(ctx: ToolContext, args: InvitationRef) -> InvitationPending:
    found = await _pending(ctx, args)
    return InvitationPending(org=args.org, invitee=args.invitee, pending=found is not None)


def _invitation_path(org: str, item: dict[str, JsonValue]) -> str:
    return org_path(org, "invitations", str(item.get("id")))


async def plan_cancel(ctx: ToolContext, args: InvitationRef) -> WouldResult:
    found = await _pending(ctx, args)
    current: dict[str, JsonValue] | None = {"invitee": args.invitee} if found else None
    path = _invitation_path(args.org, found) if found else org_path(args.org, "invitations")
    return plan_delete("github.orgs.cancel_invitation", path, current)


async def cancel_invitation_fn(ctx: ToolContext, args: InvitationRef) -> InvitationPending:
    found = await _pending(ctx, args)
    if found is not None:
        await ctx.github.delete(_invitation_path(args.org, found))
    return await pending_invitation_fn(ctx, args)


pending_invitation = tool(
    name="github.orgs.pending_invitation",
    description="Says whether an invitation, by login or address hash, is still pending.",
    domain=Domain.IDENTITY, role=Role.READ, input_model=InvitationRef,
    output_model=InvitationPending, endpoint_class="github.rest.read", scope=invite_scope,
)(pending_invitation_fn)  # fmt: skip

cancel_invitation = tool(
    name="github.orgs.cancel_invitation",
    description="Cancels a pending invitation the run sent, when a rollback undoes it.",
    domain=Domain.IDENTITY, role=Role.EXECUTE, input_model=InvitationRef,
    output_model=InvitationPending, endpoint_class="github.rest.write", scope=invite_scope,
    natural_key=invite_key, read_back="github.orgs.pending_invitation", dry_run=plan_cancel,
)(cancel_invitation_fn)  # fmt: skip
