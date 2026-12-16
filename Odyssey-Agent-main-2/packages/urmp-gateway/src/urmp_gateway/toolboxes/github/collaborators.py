from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import FieldChange, Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    CollaboratorGrant,
    CollaboratorPermission,
    CollaboratorRef,
    CollaboratorState,
    OrgNameArgs,
    RepoRef,
    TargetCollaborator,
    TargetCollaborators,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import listed, repo_path
from urmp_gateway.toolboxes.github.repo_writes import get_repo_fn
from urmp_gateway.toolboxes.github.repos import org_repos
from urmp_gateway.toolboxes.github.writes import pending, plan_create, plan_update
from urmp_gateway.toolboxes.records import json_object

# A person's direct access to a repository (doc 10, 12.3 L4; ADR-071). GitHub's role names
# (read, write) are its permission names (pull, push) in the write; a person who is not yet a
# collaborator is invited by the write, and is pending until they accept.
ROLE_PERMISSION: dict[str, CollaboratorPermission] = {
    "read": "pull", "pull": "pull", "triage": "triage", "write": "push", "push": "push",
    "maintain": "maintain", "admin": "admin",
}  # fmt: skip


def _org_scope(args: OrgNameArgs) -> Scope:
    return Scope(provider="github", org=args.org)


def collaborator_scope(args: CollaboratorRef | CollaboratorGrant) -> Scope:
    return Scope(provider="github", org=args.org)


def collaborator_key(args: CollaboratorGrant) -> tuple[str, ...]:
    return (args.org, args.repo, args.login.lower())


def _permission(raw: JsonValue) -> CollaboratorPermission | None:
    return ROLE_PERMISSION.get(raw) if isinstance(raw, str) else None


def _login(item: dict[str, JsonValue], what: str) -> str | None:
    found = item.get("login")
    if isinstance(found, str):
        return found
    invitee = json_object(item.get("invitee"), what) if item.get("invitee") else {}
    login = invitee.get("login")
    return login if isinstance(login, str) else None


# The repository's direct collaborators, then its pending invitations.
async def _repo_collaborators(ctx: ToolContext, org: str, repo: str) -> list[TargetCollaborator]:
    found: dict[str, TargetCollaborator] = {}
    path = repo_path(org, repo, "collaborators")
    for item in await listed(ctx, path, {"affiliation": "direct"}):
        login, permission = _login(item, path), _permission(item.get("role_name"))
        if login is not None and permission is not None:
            found[login.lower()] = TargetCollaborator(repository=repo, login=login,
                                                      permission=permission)  # fmt: skip
    path = repo_path(org, repo, "invitations")
    for item in await listed(ctx, path):
        login, permission = _login(item, path), _permission(item.get("permissions"))
        if login is not None and permission is not None and login.lower() not in found:
            found[login.lower()] = TargetCollaborator(
                repository=repo, login=login, permission=permission, pending=True
            )
    return [found[k] for k in sorted(found)]


async def list_collaborators_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetCollaborators:
    found: list[TargetCollaborator] = []
    for repo in await org_repos(ctx, args.org):
        name = repo.get("name")
        if isinstance(name, str):
            found += await _repo_collaborators(ctx, args.org, name)
    return TargetCollaborators(items=tuple(found))


async def _state(ctx: ToolContext, args: CollaboratorRef) -> CollaboratorState:
    if not (await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))).exists:
        return CollaboratorState(org=args.org, repo=args.repo, login=args.login)
    for item in await _repo_collaborators(ctx, args.org, args.repo):
        if item.login.lower() == args.login.lower():
            return CollaboratorState(org=args.org, repo=args.repo, login=args.login,
                                     permission=item.permission, pending=item.pending)  # fmt: skip
    return CollaboratorState(org=args.org, repo=args.repo, login=args.login)


# The read-back: absent is NOT_FOUND, so a write whose outcome was unknown is sent again.
async def get_collaborator_fn(ctx: ToolContext, args: CollaboratorRef) -> CollaboratorState:
    found = await _state(ctx, args)
    if found.permission is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"{args.login} has no access to {args.repo}")
    return found


def collaborator_body(args: CollaboratorGrant) -> dict[str, JsonValue]:
    return {"permission": args.permission}


def _ref(args: CollaboratorGrant) -> CollaboratorRef:
    return CollaboratorRef(org=args.org, repo=args.repo, login=args.login)


async def plan_collaborator(ctx: ToolContext, args: CollaboratorGrant) -> WouldResult:
    tool_name = "github.repos.add_collaborator"
    path = repo_path(args.org, args.repo, "collaborators", args.login)
    body = collaborator_body(args)
    if not (await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))).exists:
        waits = [pending("repository exists", f"{args.repo} is imported earlier in the plan")]
        return plan_create(tool_name, "PUT", path, body, waits)
    current = await _state(ctx, _ref(args))
    if current.permission is None:
        return plan_create(tool_name, "PUT", path, body, [])
    found = current.model_dump(mode="json")
    if current.permission == args.permission:
        return WouldResult(tool=tool_name, would=WouldAction.NOOP, current=found)
    change = FieldChange(path="permission", current=current.permission, proposed=args.permission)
    return plan_update(tool_name, "PUT", path, body, found, [change])


async def add_collaborator_fn(ctx: ToolContext, args: CollaboratorGrant) -> CollaboratorState:
    path = repo_path(args.org, args.repo, "collaborators", args.login)
    await ctx.github.put(path, json=collaborator_body(args))
    found = await _state(ctx, _ref(args))
    if found.permission is None:
        why = f"{args.login} is not listed on {args.repo} after the write"
        raise GatewayError(ToolErrorCode.PROVIDER_5XX, why)
    return found


list_collaborators = tool(
    name="github.collaborators.list",
    description="Lists every repository's direct collaborators and pending repository "
    "invitations, each with its permission.",
    domain=Domain.ACCESS, role=Role.READ, input_model=OrgNameArgs,
    output_model=TargetCollaborators, endpoint_class="github.rest.read",
    scope=_org_scope,
)(list_collaborators_fn)  # fmt: skip

get_collaborator = tool(
    name="github.repos.get_collaborator",
    description="Gets a person's direct permission on a repository, or their pending "
    "invitation to it.",
    domain=Domain.ACCESS, role=Role.READ, input_model=CollaboratorRef,
    output_model=CollaboratorState, endpoint_class="github.rest.read", scope=collaborator_scope,
)(get_collaborator_fn)  # fmt: skip

add_collaborator = tool(
    name="github.repos.add_collaborator",
    description="Gives a person a direct permission on a repository; GitHub invites a person "
    "who is not yet a collaborator.",
    domain=Domain.ACCESS, role=Role.EXECUTE, input_model=CollaboratorGrant,
    output_model=CollaboratorState, endpoint_class="github.rest.write",
    scope=collaborator_scope, natural_key=collaborator_key,
    read_back="github.repos.get_collaborator", dry_run=plan_collaborator,
    request_body=collaborator_body,
)(add_collaborator_fn)  # fmt: skip
