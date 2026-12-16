import base64

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import FieldChange, Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.github import (
    CodeownersFile,
    CodeownersState,
    OrgNameArgs,
    RepoRef,
    TargetCodeowners,
    TargetCodeownersList,
)

from urmp_gateway.errors import GatewayError
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import repo_path
from urmp_gateway.toolboxes.github.repo_writes import get_repo_fn, repo_key, repo_scope
from urmp_gateway.toolboxes.github.repos import org_repos
from urmp_gateway.toolboxes.github.writes import pending, plan_create, plan_update
from urmp_gateway.toolboxes.records import json_object, unreadable

# CODEOWNERS through a pull request (doc 10, 12.3 L4; ADR-071): a branch from the default branch,
# the file on it, a pull request and a squash merge, so the repository's protection applies
# rather than being pushed past. Each step is skipped when it is already done, so a retry
# finishes what an earlier attempt began. A merge the protection refuses fails for a human.
PATH = ".github/CODEOWNERS"
BRANCH = "urmp/codeowners"
TITLE = "Add CODEOWNERS from the Azure DevOps required reviewers"


def text_of(lines: tuple[str, ...]) -> str:
    return "\n".join(lines) + "\n"


def _lines(text: str) -> tuple[str, ...]:
    return tuple(line.rstrip() for line in text.splitlines() if line.strip())


async def _default_branch(ctx: ToolContext, org: str, repo: str) -> str:
    path = repo_path(org, repo)
    branch = json_object((await ctx.github.get(path)).json(), path).get("default_branch")
    if not isinstance(branch, str):
        raise unreadable(path, "the repository has no default branch")
    return branch


# The file on a branch: its lines and blob sha, or None when the branch has no such file.
async def _file(
    ctx: ToolContext, org: str, repo: str, branch: str
) -> tuple[tuple[str, ...], str] | None:
    path = repo_path(org, repo, "contents", *PATH.split("/"))
    try:
        body = json_object((await ctx.github.get(path, params={"ref": branch})).json(), path)
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return None
    content, sha = body.get("content"), body.get("sha")
    if not isinstance(content, str) or not isinstance(sha, str):
        raise unreadable(path, "the file came back without its content")
    return _lines(base64.b64decode(content).decode("utf-8", "replace")), sha


async def _state(ctx: ToolContext, args: RepoRef) -> CodeownersState:
    if not (await get_repo_fn(ctx, args)).exists:
        return CodeownersState(org=args.org, repo=args.repo, exists=False)
    found = await _file(ctx, args.org, args.repo, await _default_branch(ctx, args.org, args.repo))
    lines = found[0] if found is not None else ()
    return CodeownersState(org=args.org, repo=args.repo, exists=found is not None, lines=lines)


async def list_codeowners_fn(ctx: ToolContext, args: OrgNameArgs) -> TargetCodeownersList:
    found = []
    # The listing names each default branch, so each repository costs one read.
    for repo in await org_repos(ctx, args.org):
        name, branch = repo.get("name"), repo.get("default_branch")
        if not isinstance(name, str) or not isinstance(branch, str):
            continue
        file = await _file(ctx, args.org, name, branch)
        if file is not None and file[0]:
            found.append(TargetCodeowners(repository=name, header=file[0][0], lines=file[0]))
    return TargetCodeownersList(items=tuple(found))


# The read-back: a repository without the file is NOT_FOUND, so an unknown outcome is sent again.
async def get_codeowners_fn(ctx: ToolContext, args: RepoRef) -> CodeownersState:
    found = await _state(ctx, args)
    if not found.exists:
        raise GatewayError(ToolErrorCode.NOT_FOUND, f"{args.repo} has no {PATH}")
    return found


def codeowners_body(args: CodeownersFile) -> dict[str, JsonValue]:
    return {"path": PATH, "content": base64.b64encode(text_of(args.lines).encode()).decode()}


def _ref(args: CodeownersFile) -> RepoRef:
    return RepoRef(org=args.org, repo=args.repo)


async def plan_codeowners(ctx: ToolContext, args: CodeownersFile) -> WouldResult:
    tool_name = "github.codeowners.propose"
    path = repo_path(args.org, args.repo, "pulls")
    body = codeowners_body(args)
    if not (await get_repo_fn(ctx, _ref(args))).exists:
        waits = [pending("repository exists", f"{args.repo} is imported earlier in the plan")]
        return plan_create(tool_name, "POST", path, body, waits)
    current = await _state(ctx, _ref(args))
    if current.lines == args.lines:
        return WouldResult(tool=tool_name, would=WouldAction.NOOP,
                           current=current.model_dump(mode="json"))  # fmt: skip
    if not current.exists:
        return plan_create(tool_name, "POST", path, body, [])
    change = FieldChange(path="lines", current=list(current.lines), proposed=list(args.lines))
    return plan_update(tool_name, "POST", path, body, current.model_dump(mode="json"), [change])


async def _branch(ctx: ToolContext, args: CodeownersFile, base: str) -> None:
    ref = repo_path(args.org, args.repo, "git", "ref", "heads", *BRANCH.split("/"))
    try:
        await ctx.github.get(ref)
        return
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
    head = repo_path(args.org, args.repo, "git", "ref", "heads", base)
    obj = json_object(json_object((await ctx.github.get(head)).json(), head).get("object"), head)
    await ctx.github.post(repo_path(args.org, args.repo, "git", "refs"),
                          json={"ref": f"refs/heads/{BRANCH}", "sha": obj.get("sha")})  # fmt: skip


async def _pull(ctx: ToolContext, args: CodeownersFile, base: str) -> int:
    path = repo_path(args.org, args.repo, "pulls")
    head = f"{args.org}:{BRANCH}"
    found = (await ctx.github.get(path, params={"head": head, "state": "open"})).json()
    if isinstance(found, list) and found:
        number = json_object(found[0], path).get("number")
    else:
        created = await ctx.github.post(path, json={
            "title": TITLE, "head": BRANCH, "base": base,
            "body": "Generated by the migration from the Azure DevOps required reviewer policies.",
        })  # fmt: skip
        number = json_object(created.json(), path).get("number")
    if not isinstance(number, int):
        raise unreadable(path, "the pull request has no number")
    return number


async def propose_codeowners_fn(ctx: ToolContext, args: CodeownersFile) -> CodeownersState:
    base = await _default_branch(ctx, args.org, args.repo)
    on_base = await _file(ctx, args.org, args.repo, base)
    if on_base is None or on_base[0] != args.lines:
        await _branch(ctx, args, base)
        on_branch = await _file(ctx, args.org, args.repo, BRANCH)
        if on_branch is None or on_branch[0] != args.lines:
            content: dict[str, JsonValue] = {
                "message": TITLE, "branch": BRANCH, **codeowners_body(args),
            }  # fmt: skip
            content.pop("path")
            if on_branch is not None:
                content["sha"] = on_branch[1]
            await ctx.github.put(repo_path(args.org, args.repo, "contents", *PATH.split("/")),
                                 json=content)  # fmt: skip
        number = await _pull(ctx, args, base)
        await ctx.github.put(repo_path(args.org, args.repo, "pulls", str(number), "merge"),
                             json={"merge_method": "squash"})  # fmt: skip
        await ctx.github.delete(repo_path(args.org, args.repo, "git", "refs", "heads", BRANCH))
    return await _state(ctx, _ref(args))


def _org_scope(args: OrgNameArgs) -> Scope:
    return Scope(provider="github", org=args.org)


def _repo_scope(args: CodeownersFile) -> Scope:
    return repo_scope(_ref(args))


def _repo_key(args: CodeownersFile) -> tuple[str, ...]:
    return repo_key(_ref(args))


list_codeowners = tool(
    name="github.codeowners.list",
    description="Lists each repository's .github/CODEOWNERS on its default branch, line by line.",
    domain=Domain.ACCESS, role=Role.READ, input_model=OrgNameArgs,
    output_model=TargetCodeownersList, endpoint_class="github.rest.read", scope=_org_scope,
)(list_codeowners_fn)  # fmt: skip

get_codeowners = tool(
    name="github.codeowners.get",
    description="Gets a repository's .github/CODEOWNERS on its default branch, line by line.",
    domain=Domain.ACCESS, role=Role.READ, input_model=RepoRef, output_model=CodeownersState,
    endpoint_class="github.rest.read", scope=repo_scope,
)(get_codeowners_fn)  # fmt: skip

propose_codeowners = tool(
    name="github.codeowners.propose",
    description="Writes a repository's .github/CODEOWNERS through a pull request it merges, so "
    "the repository's protection applies.",
    domain=Domain.ACCESS, role=Role.EXECUTE, input_model=CodeownersFile,
    output_model=CodeownersState, endpoint_class="github.rest.write", scope=_repo_scope,
    natural_key=_repo_key, read_back="github.codeowners.get", dry_run=plan_codeowners,
    request_body=codeowners_body,
)(propose_codeowners_fn)  # fmt: skip
