import posixpath
import re
from urllib.parse import unquote, urlsplit, urlunsplit

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    FieldChange,
    RequestPreview,
    Role,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.tools.ado import (
    LfsUsage,
    LfsUsages,
    ProjectArgs,
    Ref,
    Refs,
    Repositories,
    Repository,
    RepositoryArgs,
    SourceRepoState,
    Submodule,
    Submodules,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.ado.base import API_7_1, get_object, identity_id, list_values, segment
from urmp_gateway.toolboxes.records import json_object, provider_record, unreadable


def project_scope(args: ProjectArgs) -> Scope:
    return Scope(provider="ado", project=args.project)


def repository_scope(args: RepositoryArgs) -> Scope:
    return Scope(provider="ado", project=args.project, repository=args.repository)


def _repositories_path(project: str) -> str:
    return f"/{segment(project)}/_apis/git/repositories"


def _repository_record(raw: dict[str, JsonValue], what: str) -> Repository:
    project = json_object(raw.get("project"), what)
    return provider_record(
        Repository,
        {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "project_id": project.get("id"),
            "project_name": project.get("name"),
            "default_branch": raw.get("defaultBranch"),
            "size": raw.get("size"),
            "is_disabled": raw.get("isDisabled"),
            "is_in_maintenance": raw.get("isInMaintenance"),
            "remote_url": raw.get("remoteUrl"),
            "ssh_url": raw.get("sshUrl"),
            "web_url": raw.get("webUrl"),
        },
        what,
    )


# Hidden repositories include the git repos behind project wikis, which carry policies ADO
# created on its own (Appendix B).
async def _list(ctx: ToolContext, project: str) -> list[Repository]:
    path = _repositories_path(project)
    raw = await list_values(ctx, path, {**API_7_1, "includeHidden": "true"})
    return [_repository_record(item, path) for item in raw]


async def list_repos_fn(ctx: ToolContext, args: ProjectArgs) -> Repositories:
    return Repositories(items=tuple(await _list(ctx, args.project)))


# Whether a repository is disabled (doc 10, 12.3; ADR-070): read from the project's list, since
# ADO answers 404 for a disabled repository's own URL.
async def get_repo_state_fn(ctx: ToolContext, args: RepositoryArgs) -> SourceRepoState:
    listed = await _listed(ctx, args)
    if listed is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"{args.repository} is not in {args.project}")
    return SourceRepoState(project=args.project, repository=listed.name,
                           disabled=listed.is_disabled)  # fmt: skip


def disabled_body(args: SourceRepoState) -> dict[str, JsonValue]:
    return {"isDisabled": args.disabled}


def _state_args(args: SourceRepoState) -> RepositoryArgs:
    return RepositoryArgs(project=args.project, repository=args.repository)


# The one source write a plan may hold (ADR-070): a human chose to import a disabled repository,
# so it is enabled for the import and disabled again after; nothing else on the source changes.
async def plan_disabled(ctx: ToolContext, args: SourceRepoState) -> WouldResult:
    tool_name = "ado.git.set_disabled"
    current = await get_repo_state_fn(ctx, _state_args(args))
    path = f"{_repositories_path(args.project)}/{args.repository}"
    found = current.model_dump(mode="json")
    if current.disabled == args.disabled:
        return WouldResult(tool=tool_name, would=WouldAction.NOOP, current=found)
    preview = RequestPreview(method="PATCH", path=path,
                             body_hash=request_body_hash(disabled_body(args)))  # fmt: skip
    change = FieldChange(path="disabled", current=current.disabled, proposed=args.disabled)
    return WouldResult(tool=tool_name, would=WouldAction.UPDATE, request_preview=preview,
                       current=found, diff=[change])  # fmt: skip


async def set_disabled_fn(ctx: ToolContext, args: SourceRepoState) -> SourceRepoState:
    listed = await _listed(ctx, _state_args(args))
    if listed is None:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"{args.repository} is not in {args.project}")
    path = f"{_repositories_path(args.project)}/{listed.id}"
    await ctx.ado.patch(path, params=API_7_1, json=disabled_body(args))
    return await get_repo_state_fn(ctx, _state_args(args))


def source_repo_key(args: SourceRepoState) -> tuple[str, ...]:
    return (args.project, args.repository)


def source_repo_scope(args: SourceRepoState) -> Scope:
    return Scope(provider="ado", project=args.project, repository=args.repository)


# A line of .gitattributes that sends paths through Git LFS; the file's text stays here.
LFS_FILTER = re.compile(r"(?:^|\s)filter=lfs(?:\s|$)")


async def _uses_lfs(ctx: ToolContext, repo: Repository) -> bool | None:
    if repo.is_disabled:
        return None
    if repo.default_branch is None:
        return False
    path = f"{_repositories_path(repo.project_name)}/{repo.id}/items"
    branch = repo.default_branch.removeprefix("refs/heads/")
    params = {**API_7_1, "path": "/.gitattributes", "includeContent": "true",
              "versionDescriptor.versionType": "branch",
              "versionDescriptor.version": branch}  # fmt: skip
    try:
        body = await get_object(ctx, path, params)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return False
    content = body.get("content")
    if not isinstance(content, str):
        raise unreadable(path, ".gitattributes came back without its content")
    lines = (line.strip() for line in content.splitlines())
    return any(LFS_FILTER.search(line) for line in lines if not line.startswith("#"))


# Each repository's LFS use (ADR-070): one read of its root .gitattributes on the default branch.
# Patterns in nested .gitattributes files are not read.
async def list_lfs_usage_fn(ctx: ToolContext, args: ProjectArgs) -> LfsUsages:
    found = [LfsUsage(repository_id=r.id, uses_lfs=await _uses_lfs(ctx, r))
             for r in await _list(ctx, args.project)]  # fmt: skip
    return LfsUsages(items=tuple(found))


# ADO answers 404 for a disabled repository, the same as for a missing one, but still lists
# it, so a 404 is checked against the list before it is reported.
async def _listed(ctx: ToolContext, args: RepositoryArgs) -> Repository | None:
    wanted = args.repository.casefold()
    return next((r for r in await _list(ctx, args.project) if r.name.casefold() == wanted), None)


async def get_repository_fn(ctx: ToolContext, args: RepositoryArgs) -> Repository:
    path = f"{_repositories_path(args.project)}/{segment(args.repository)}"
    try:
        return _repository_record(await get_object(ctx, path, API_7_1), path)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        listed = await _listed(ctx, args)
        if listed is None:
            raise
        return listed


def _ref_record(raw: dict[str, JsonValue], what: str) -> Ref:
    return provider_record(
        Ref,
        {
            "name": raw.get("name"),
            "object_id": raw.get("objectId"),
            "peeled_object_id": raw.get("peeledObjectId"),
            "creator_id": identity_id(raw.get("creator")),
            "is_locked": raw.get("isLocked", False),
        },
        what,
    )


async def list_refs_fn(ctx: ToolContext, args: RepositoryArgs) -> Refs:
    path = f"{_repositories_path(args.project)}/{segment(args.repository)}/refs"
    try:
        raw = await list_values(ctx, path, API_7_1)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        listed = await _listed(ctx, args)
        if listed is None or not listed.is_disabled:
            raise
        # Maps to a checklist item (doc 10, 2.12): the repo needs a decision before migration.
        raise unreadable(path, "repository is disabled; its refs cannot be read") from None
    return Refs(items=tuple(_ref_record(item, path) for item in raw))


def items_path(project: str, repository: str) -> str:
    return f"{_repositories_path(project)}/{segment(repository)}/items"


# A file's content through the items API, on branch or else the default branch.
def file_params(path: str, branch: str | None = None) -> dict[str, str]:
    params = {**API_7_1, "path": path, "includeContent": "true"}
    if branch is not None:
        params |= {"versionDescriptor.version": branch, "versionDescriptor.versionType": "branch"}
    return params


GITMODULES = "/.gitmodules"
_SECTION = re.compile(r'^\s*\[\s*submodule\s+"(?P<name>[^"]+)"\s*\]\s*$')
_KEY = re.compile(r"^\s*(?P<key>[A-Za-z][A-Za-z0-9-]*)\s*=\s*(?P<value>.*?)\s*$")
# How Azure Repos names a repository in a clone url: https, the old visualstudio.com host, and
# the two ssh forms.
_AZURE_REPOS = (
    re.compile(r"^https?://dev\.azure\.com/(?P<org>[^/]+)/(?P<project>[^/]+)/_git/(?P<repo>[^/]+)$"),
    re.compile(
        r"^https?://(?P<org>[^./]+)\.visualstudio\.com/(?:DefaultCollection/)?"
        r"(?P<project>[^/]+)/_git/(?P<repo>[^/]+)$"
    ),
    re.compile(r"^[^@/]+@(?:vs-)?ssh\.(?:dev\.azure|visualstudio)\.com:v3/"
               r"(?P<org>[^/]+)/(?P<project>[^/]+)/(?P<repo>[^/]+)$"),
)  # fmt: skip


def _unquoted(value: str) -> str:
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else value


# git config syntax, the keys a submodule needs. An entry without a path or url is one git
# itself skips.
def parse_gitmodules(text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith(("#", ";")):
            continue
        if found := _SECTION.match(line):
            current = {"name": found["name"]}
            entries.append(current)
        elif current is not None and (found := _KEY.match(line)):
            current.setdefault(found["key"].lower(), _unquoted(found["value"]))
        elif line.lstrip().startswith("["):
            current = None
    return [e for e in entries if e.get("path") and e.get("url")]


# A clone url may carry a user and a token; neither leaves the gateway.
def without_credentials(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "(unparseable url)"
    if not parts.scheme or "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def _org_of(response_url: JsonValue) -> str | None:
    if not isinstance(response_url, str):
        return None
    segments = urlsplit(response_url).path.strip("/").split("/")
    return unquote(segments[0]) if segments and segments[0] else None


# A relative url ("../repo") names a repository of the superproject's own project and org.
def _azure_repo(url: str, project: str, org: str | None) -> tuple[str | None, str, str] | None:
    if url.startswith("../"):
        rest = url.removeprefix("../")
        return (org, project, unquote(rest)) if rest and "/" not in rest else None
    for pattern in _AZURE_REPOS:
        if found := pattern.match(url.removesuffix("/")):
            return (unquote(found["org"]), unquote(found["project"]), unquote(found["repo"]))
    return None


def _submodule(entry: dict[str, str], project: str, org: str | None, what: str) -> Submodule:
    url = without_credentials(entry["url"])
    repo = _azure_repo(posixpath.normpath(url) if url.startswith("../") else url, project, org)
    org_name, project_name, repository = repo if repo is not None else (None, None, None)
    return provider_record(
        Submodule,
        {
            "name": entry["name"],
            "path": entry["path"],
            "url": url,
            "organization": org_name,
            "project": project_name,
            "repository": repository,
        },
        what,
    )


# ADO answers 404 for a missing .gitmodules and for a disabled or missing repository alike, so
# a 404 is checked against the project's listing: an empty or ordinary repository has no
# submodules.
async def list_submodules_fn(ctx: ToolContext, args: RepositoryArgs) -> Submodules:
    path = items_path(args.project, args.repository)
    try:
        body = await get_object(ctx, path, file_params(GITMODULES))
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        listed = await _listed(ctx, args)
        if listed is None:
            raise
        if listed.is_disabled:
            raise unreadable(path, "repository is disabled; its files cannot be read") from None
        return Submodules(items=())
    content = body.get("content")
    if not isinstance(content, str):
        raise unreadable(path, "the item has no content")
    org = _org_of(body.get("url"))
    entries = parse_gitmodules(content)
    return Submodules(items=tuple(_submodule(e, args.project, org, path) for e in entries))


get_repo_state = tool(
    name="ado.git.get_repo_state",
    description="Says whether a repository of a project is disabled.",
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepositoryArgs,
    output_model=SourceRepoState,
    endpoint_class="ado.rest.read",
    scope=repository_scope,
)(get_repo_state_fn)

set_disabled = tool(
    name="ado.git.set_disabled",
    description=(
        "Enables or disables a repository in Azure DevOps, when a human chose to import a "
        "disabled one; nothing else on the source changes."
    ),
    domain=Domain.CODE,
    role=Role.EXECUTE,
    input_model=SourceRepoState,
    output_model=SourceRepoState,
    endpoint_class="ado.rest.write",
    scope=source_repo_scope,
    natural_key=source_repo_key,
    read_back="ado.git.get_repo_state",
    dry_run=plan_disabled,
    request_body=disabled_body,
)(set_disabled_fn)

list_lfs_usage = tool(
    name="ado.git.list_lfs_usage",
    description=(
        "Says for each repository of a project whether it keeps files in Git LFS, from its root "
        ".gitattributes on the default branch; null for a disabled repository."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=LfsUsages,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_lfs_usage_fn)

list_repos = tool(
    name="ado.git.list_repos",
    description=(
        "Lists every Git repository in a project, hidden ones included, with default branch, "
        "size and the disabled and maintenance flags."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=ProjectArgs,
    output_model=Repositories,
    endpoint_class="ado.rest.read",
    scope=project_scope,
)(list_repos_fn)

get_repository = tool(
    name="ado.git.get_repository",
    description=(
        "Gets one Git repository of a project by name or id. A disabled repository is "
        "returned from the project's listing."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepositoryArgs,
    output_model=Repository,
    endpoint_class="ado.rest.read",
    scope=repository_scope,
)(get_repository_fn)

list_refs = tool(
    name="ado.git.list_refs",
    description=(
        "Lists the branches and tags of a repository with the commit each points to. A "
        "disabled repository is UNREADABLE."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepositoryArgs,
    output_model=Refs,
    endpoint_class="ado.rest.read",
    scope=repository_scope,
)(list_refs_fn)

list_submodules = tool(
    name="ado.git.list_submodules",
    description=(
        "Lists the submodules in a repository's .gitmodules on its default branch, with the "
        "organization, project and repository each url names when it is an Azure Repos url."
    ),
    domain=Domain.CODE,
    role=Role.READ,
    input_model=RepositoryArgs,
    output_model=Submodules,
    endpoint_class="ado.rest.read",
    scope=repository_scope,
)(list_submodules_fn)
