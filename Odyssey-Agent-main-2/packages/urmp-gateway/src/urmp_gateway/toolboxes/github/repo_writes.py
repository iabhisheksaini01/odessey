import base64

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    FieldChange,
    Precondition,
    PreconditionStatus,
    RequestPreview,
    Role,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.tools.github import (
    LfsPush,
    PlaceholderRepo,
    RepoImport,
    RepoProperties,
    RepoRef,
    RepoSettings,
    RepoState,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.github.listing import repo_path
from urmp_gateway.toolboxes.github.writes import pending, plan_create, plan_delete, plan_update
from urmp_gateway.toolboxes.records import json_object, unreadable

# Repositories: the import's preflight (the import itself is bulk.gei.migrate_repo, ADR-070), a
# delete for a human's replace, and custom property values (doc 10, 10.3; ADR-059).
IMPORT_TOOL = "bulk.gei.migrate_repo"
# GitHub Enterprise Importer refuses a repository archive over 40 GiB.
GEI_MAX_REPO_BYTES = 40 * 1024**3


RepoArgs = RepoRef | RepoProperties | RepoImport | RepoSettings | LfsPush | PlaceholderRepo


def repo_scope(args: RepoArgs) -> Scope:
    return Scope(provider="github", org=args.org)


def repo_key(args: RepoArgs) -> tuple[str, ...]:
    return (args.org, args.repo)


async def get_repo_fn(ctx: ToolContext, args: RepoRef) -> RepoState:
    path = repo_path(args.org, args.repo)
    try:
        await ctx.github.get(path)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return RepoState(org=args.org, repo=args.repo, exists=False)
    page = await ctx.github.get(
        repo_path(args.org, args.repo, "branches"), params={"per_page": "1"}
    )
    body = page.json()
    return RepoState(org=args.org, repo=args.repo, exists=True,
                     empty=isinstance(body, list) and not body)  # fmt: skip


async def plan_delete_repo(ctx: ToolContext, args: RepoRef) -> WouldResult:
    current = await get_repo_fn(ctx, args)
    found = current.model_dump(mode="json") if current.exists else None
    return plan_delete("github.repos.delete", repo_path(args.org, args.repo), found)


async def delete_repo_fn(ctx: ToolContext, args: RepoRef) -> RepoState:
    if (await get_repo_fn(ctx, args)).exists:
        await ctx.github.delete(repo_path(args.org, args.repo))
    return await get_repo_fn(ctx, args)


async def get_properties_fn(ctx: ToolContext, args: RepoRef) -> RepoProperties:
    path = repo_path(args.org, args.repo, "properties", "values")
    body = (await ctx.github.get(path)).json()
    if not isinstance(body, list):
        raise unreadable(path, "expected a list of property values")
    values: dict[str, str | None] = {}
    for raw in body:
        item = json_object(raw, path)
        name, value = item.get("property_name"), item.get("value")
        if isinstance(name, str):
            values[name] = value if isinstance(value, str) else None
    return RepoProperties(org=args.org, repo=args.repo, properties=values)


def properties_body(args: RepoProperties) -> dict[str, JsonValue]:
    return {"properties": [{"property_name": k, "value": v}
                           for k, v in sorted(args.properties.items())]}  # fmt: skip


async def plan_properties(ctx: ToolContext, args: RepoProperties) -> WouldResult:
    tool_name = "github.repos.set_properties"
    path = repo_path(args.org, args.repo, "properties", "values")
    if not (await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))).exists:
        waits = [pending("repository exists", f"{args.repo} is imported earlier in the plan")]
        return plan_create(tool_name, "PATCH", path, properties_body(args), waits)
    current = await get_properties_fn(ctx, RepoRef(org=args.org, repo=args.repo))
    have = current.properties
    diff = [
        FieldChange(path=k, current=have.get(k), proposed=v)
        for k, v in sorted(args.properties.items())
        if have.get(k) != v
    ]
    return plan_update(tool_name, "PATCH", path, properties_body(args),
                       current.model_dump(mode="json"), diff)  # fmt: skip


async def set_properties_fn(ctx: ToolContext, args: RepoProperties) -> RepoProperties:
    path = repo_path(args.org, args.repo, "properties", "values")
    await ctx.github.patch(path, json=properties_body(args))
    return await get_properties_fn(ctx, RepoRef(org=args.org, repo=args.repo))


async def get_settings_fn(ctx: ToolContext, args: RepoRef) -> RepoSettings:
    path = repo_path(args.org, args.repo)
    body = json_object((await ctx.github.get(path)).json(), path)
    branch, archived = body.get("default_branch"), body.get("archived")
    return RepoSettings(org=args.org, repo=args.repo,
                        default_branch=branch if isinstance(branch, str) else None,
                        archived=archived if isinstance(archived, bool) else None)  # fmt: skip


def settings_body(args: RepoSettings) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {}
    if args.default_branch is not None:
        body["default_branch"] = args.default_branch
    if args.archived is not None:
        body["archived"] = args.archived
    return body


# Only the settings named change. A repository the plan imports earlier waits for it.
async def plan_settings(ctx: ToolContext, args: RepoSettings) -> WouldResult:
    tool_name, path = "github.repos.update", repo_path(args.org, args.repo)
    if not (await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))).exists:
        waits = [pending("repository exists", f"{args.repo} is imported earlier in the plan")]
        return plan_create(tool_name, "PATCH", path, settings_body(args), waits)
    current = await get_settings_fn(ctx, RepoRef(org=args.org, repo=args.repo))
    have = current.model_dump(mode="json")
    diff = [FieldChange(path=k, current=have.get(k), proposed=v)
            for k, v in sorted(settings_body(args).items()) if have.get(k) != v]  # fmt: skip
    return plan_update(tool_name, "PATCH", path, settings_body(args), have, diff)


async def update_settings_fn(ctx: ToolContext, args: RepoSettings) -> RepoSettings:
    await ctx.github.patch(repo_path(args.org, args.repo), json=settings_body(args))
    return await get_settings_fn(ctx, RepoRef(org=args.org, repo=args.repo))


def _blocked(check: str, detail: str) -> WouldResult:
    failed = Precondition(check=check, status=PreconditionStatus.FAILED, detail=detail)
    return WouldResult(tool=IMPORT_TOOL, would=WouldAction.BLOCKED_PRECONDITION,
                       preconditions=[failed])  # fmt: skip


def import_body(args: RepoImport) -> dict[str, JsonValue]:
    return {"repositoryName": args.repo, "sourceOrg": args.source_org,
            "sourceProject": args.source_project, "sourceRepository": args.source_repository,
            "visibility": args.visibility}  # fmt: skip


# What GitHub Enterprise Importer needs: a source it can read, within its size limit, and a target
# name nothing holds. LFS objects are not imported; their own step follows.
async def plan_import(ctx: ToolContext, args: RepoImport) -> WouldResult:
    if args.source_disabled:
        return _blocked("source readable", "the ADO repository is disabled")
    if args.source_size_bytes > GEI_MAX_REPO_BYTES:
        return _blocked("source size", "the ADO repository is over the importer's 40 GiB limit")
    reader = ctx.for_tool(ctx.tool, "github.rest.read")
    current = await get_repo_fn(reader, RepoRef(org=args.org, repo=args.repo))
    # The importer only creates: a repository of that name is a conflict, settled by 9.2's answer.
    if current.exists:
        return WouldResult(
            tool=IMPORT_TOOL,
            would=WouldAction.CONFLICT,
            current=current.model_dump(mode="json"),
        )
    preview = RequestPreview(method="POST", path="/graphql",
                             body_hash=request_body_hash(import_body(args)))  # fmt: skip
    return WouldResult(tool=IMPORT_TOOL, would=WouldAction.CREATE, request_preview=preview)


# A placeholder for an ADO repository that is not imported (ADR-070): the repository, then a
# README that names its ADO source. The README is what makes it the placeholder, so the dry run
# reads it: present as written is nothing to do, a repository without it gets it.
PLACEHOLDER_TOOL = "github.repos.create_placeholder"
README = "README.md"


def placeholder_readme(args: PlaceholderRepo) -> str:
    source = (f"https://dev.azure.com/{segment(args.source_org)}/{segment(args.source_project)}"
              f"/_git/{segment(args.source_repository)}")  # fmt: skip
    return (f"# {args.repo}\n\nThis repository stands for the Azure DevOps repository "
            f"{args.source_project}/{args.source_repository}. It was disabled in Azure DevOps "
            f"when the organization moved to GitHub, so its history was not imported.\n\n"
            f"Source: {source}\n")  # fmt: skip


def placeholder_body(args: PlaceholderRepo) -> dict[str, JsonValue]:
    readme = base64.b64encode(placeholder_readme(args).encode()).decode("ascii")
    return {"name": args.repo, "visibility": args.visibility, "readme": readme}


async def _readme(ctx: ToolContext, args: PlaceholderRepo) -> str | None:
    path = repo_path(args.org, args.repo, "contents", README)
    try:
        body = json_object((await ctx.github.get(path)).json(), path)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return None
    content = body.get("content")
    if not isinstance(content, str):
        raise unreadable(path, "the README came back without its content")
    return base64.b64decode(content).decode("utf-8", "replace")


async def plan_placeholder(ctx: ToolContext, args: PlaceholderRepo) -> WouldResult:
    current = await get_repo_fn(ctx, RepoRef(org=args.org, repo=args.repo))
    body = placeholder_body(args)
    if not current.exists:
        return plan_create(PLACEHOLDER_TOOL, "POST", f"/orgs/{args.org}/repos", body, [])
    found = current.model_dump(mode="json")
    if await _readme(ctx, args) == placeholder_readme(args):
        return WouldResult(tool=PLACEHOLDER_TOOL, would=WouldAction.NOOP, current=found)
    if current.empty:
        change = FieldChange(path=README, current=None, proposed="placeholder README")
        path = repo_path(args.org, args.repo, "contents", README)
        return plan_update(PLACEHOLDER_TOOL, "PUT", path, body, found, [change])
    return WouldResult(tool=PLACEHOLDER_TOOL, would=WouldAction.CONFLICT, current=found)


async def create_placeholder_fn(ctx: ToolContext, args: PlaceholderRepo) -> RepoState:
    ref = RepoRef(org=args.org, repo=args.repo)
    if not (await get_repo_fn(ctx, ref)).exists:
        await ctx.github.post(f"/orgs/{args.org}/repos", json={
            "name": args.repo, "visibility": args.visibility, "auto_init": False,
            "description": "Placeholder for a disabled Azure DevOps repository",
        })  # fmt: skip
    if await _readme(ctx, args) != placeholder_readme(args):
        await ctx.github.put(repo_path(args.org, args.repo, "contents", README), json={
            "message": "Name the Azure DevOps repository this one stands for",
            "content": placeholder_body(args)["readme"],
        })  # fmt: skip
    return await get_repo_fn(ctx, ref)


get_repo = tool(
    name="github.repos.get",
    description="Says whether a repository exists and, if so, whether it is empty.",
    domain=Domain.CODE, role=Role.READ, input_model=RepoRef, output_model=RepoState,
    endpoint_class="github.rest.read", scope=repo_scope,
)(get_repo_fn)  # fmt: skip

delete_repo = tool(
    name="github.repos.delete",
    description="Deletes a repository, when a human chose to replace it (with a reason).",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=RepoRef, output_model=RepoState,
    endpoint_class="github.rest.write", scope=repo_scope, natural_key=repo_key,
    read_back="github.repos.get", dry_run=plan_delete_repo,
)(delete_repo_fn)  # fmt: skip

get_settings = tool(
    name="github.repos.get_settings",
    description="Gets a repository's default branch and whether it is archived.",
    domain=Domain.CODE, role=Role.READ, input_model=RepoRef, output_model=RepoSettings,
    endpoint_class="github.rest.read", scope=repo_scope,
)(get_settings_fn)  # fmt: skip

update_settings = tool(
    name="github.repos.update",
    description="Sets a repository's default branch or archives it; leaves the other settings.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=RepoSettings, output_model=RepoSettings,
    endpoint_class="github.rest.write", scope=repo_scope, natural_key=repo_key,
    read_back="github.repos.get_settings", dry_run=plan_settings, request_body=settings_body,
)(update_settings_fn)  # fmt: skip

create_placeholder = tool(
    name=PLACEHOLDER_TOOL,
    description="Creates a repository with a README that names the ADO repository it stands "
    "for, when that repository is not imported.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=PlaceholderRepo, output_model=RepoState,
    endpoint_class="github.rest.write", scope=repo_scope, natural_key=repo_key,
    read_back="github.repos.get", dry_run=plan_placeholder, request_body=placeholder_body,
)(create_placeholder_fn)  # fmt: skip

get_properties = tool(
    name="github.repos.get_properties",
    description="Gets a repository's custom property values.",
    domain=Domain.GOVERNANCE, role=Role.READ, input_model=RepoRef, output_model=RepoProperties,
    endpoint_class="github.rest.read", scope=repo_scope,
)(get_properties_fn)  # fmt: skip

set_properties = tool(
    name="github.repos.set_properties",
    description="Sets the custom property values named on a repository; leaves the others.",
    domain=Domain.GOVERNANCE, role=Role.EXECUTE, input_model=RepoProperties,
    output_model=RepoProperties, endpoint_class="github.rest.write", scope=repo_scope,
    natural_key=repo_key, read_back="github.repos.get_properties", dry_run=plan_properties,
    request_body=properties_body,
)(set_properties_fn)  # fmt: skip
