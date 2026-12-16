import asyncio
import base64
from collections.abc import Awaitable, Callable
from urllib.parse import quote

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.tools.sandbox import (
    Outcome,
    SandboxBranch,
    SandboxCheck,
    SandboxFile,
    SandboxForcePush,
    SandboxMerge,
    SandboxPull,
    SandboxRepo,
    SandboxResult,
)

from urmp_gateway.errors import GatewayError, ProviderCallError, ProviderFailure
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, tool
from urmp_gateway.toolboxes.github.listing import org_path, repo_path
from urmp_gateway.toolboxes.github.writes import Method, plan_create, plan_delete
from urmp_gateway.toolboxes.http import ProviderResponse

# The rule sandbox's steps (doc 10, 11.3; ADR-065). Each reports what GitHub did, a refusal
# included, so a scenario can check it. A refusal is told from other failures by GitHub's own
# message: a 409 for a stale commit is an error, not proof that a rule blocked the push. Each
# write has a read-back of the same arguments, so a retry after an uncertain answer finds a step
# that landed instead of repeating it (ADR-016).
REFUSALS = (405, 409, 422)
RULE_WORDS = ("rule violation", "ruleset", "protected branch", "review", "status check")
# GitHub computes a new pull request's mergeability in the background.
MERGEABLE_TRIES = 6
FILLER = b"urmp sandbox\n"
WRITE, READ = "github.rest.write", "github.rest.read"


def sandbox_scope(args: SandboxRepo) -> Scope:
    return Scope(provider="github", org=args.org)


def _key(args: SandboxRepo) -> tuple[str, ...]:
    return tuple(str(v) for v in args.model_dump(mode="json").values())


def _field(value: JsonValue, *keys: str) -> JsonValue:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _message(response: ProviderResponse) -> str:
    try:
        body = response.json()
    except GatewayError:
        return ""
    parts = [_field(body, "message")]
    errors = _field(body, "errors")
    if isinstance(errors, list):
        parts += [_field(e, "message") if isinstance(e, dict) else e for e in errors]
    return " ".join(p for p in parts if isinstance(p, str))[:500]


def _result(
    args: SandboxRepo,
    outcome: Outcome,
    response: ProviderResponse | None = None,
    detail: str | None = None,
) -> SandboxResult:
    status = response.status if response else None
    return SandboxResult(org=args.org, repo=args.repo, outcome=outcome, status=status,
                         detail=detail or None)  # fmt: skip


# A refusal GitHub explains with a rule is the observation; any other 4xx is an error.
def _refused_or_raise(
    args: SandboxRepo, response: ProviderResponse, outcome: Outcome
) -> SandboxResult:
    message = _message(response)
    if any(word in message.lower() for word in RULE_WORDS):
        return _result(args, outcome, response, message)
    raise GatewayError(
        ToolErrorCode.PROVIDER_REJECTED, f"github answered {response.status}: {message}"[:500]
    )


def _ok(response: ProviderResponse) -> bool:
    return 200 <= response.status < 300


def _missing(what: str) -> GatewayError:
    return GatewayError(ToolErrorCode.NOT_FOUND, what)


async def _get(ctx: ToolContext, path: str, params: dict[str, str] | None = None) -> JsonValue:
    try:
        return (await ctx.github.get(path, params=params)).json()
    except GatewayError as error:
        if error.code is ToolErrorCode.NOT_FOUND:
            return None
        raise


def _ref_path(args: SandboxRepo, branch: str) -> str:
    return repo_path(args.org, args.repo, "git", "ref", "heads", quote(branch, safe="/"))


async def _head(ctx: ToolContext, args: SandboxRepo, branch: str) -> str | None:
    sha = _field(await _get(ctx, _ref_path(args, branch)), "object", "sha")
    return sha if isinstance(sha, str) else None


def _noop(name: str, found: SandboxResult) -> WouldResult:
    return WouldResult(tool=name, would=WouldAction.NOOP, current=found.model_dump(mode="json"))


async def _found[A: SandboxRepo](
    find: Callable[[ToolContext, A], Awaitable[SandboxResult]], ctx: ToolContext, args: A
) -> SandboxResult | None:
    try:
        return await find(ctx, args)
    except GatewayError as error:
        if error.code is ToolErrorCode.NOT_FOUND:
            return None
        raise


async def _plan[A: SandboxRepo](
    name: str, find: Callable[[ToolContext, A], Awaitable[SandboxResult]], ctx: ToolContext,
    args: A, method: Method, path: str, body: dict[str, JsonValue],
) -> WouldResult:  # fmt: skip
    found = await _found(find, ctx, args)
    return _noop(name, found) if found else plan_create(name, method, path, body, [])


# ---- repositories ------------------------------------------------------------------------------
def _repo_body(args: SandboxRepo) -> dict[str, JsonValue]:
    return {"name": args.repo, "private": True, "auto_init": True}


async def find_repo_fn(ctx: ToolContext, args: SandboxRepo) -> SandboxResult:
    if await _get(ctx, repo_path(args.org, args.repo)) is None:
        raise _missing(f"no repository {args.repo}")
    return _result(args, "created")


async def plan_create_repo(ctx: ToolContext, args: SandboxRepo) -> WouldResult:
    return await _plan("github.sandbox.create_repo", find_repo_fn, ctx, args, "POST",
                       org_path(args.org, "repos"), _repo_body(args))  # fmt: skip


async def create_repo_fn(ctx: ToolContext, args: SandboxRepo) -> SandboxResult:
    try:
        response = await ctx.github.post(org_path(args.org, "repos"), json=_repo_body(args))
    except ProviderCallError as error:
        if error.failure is not ProviderFailure.ALREADY_EXISTS:
            raise
        return _result(args, "created", detail="it existed already")
    return _result(args, "created", response)


async def plan_delete_repo(ctx: ToolContext, args: SandboxRepo) -> WouldResult:
    found = await _found(find_repo_fn, ctx, args)
    current = found.model_dump(mode="json") if found else None
    return plan_delete("github.sandbox.delete_repo", repo_path(args.org, args.repo), current)


async def delete_repo_fn(ctx: ToolContext, args: SandboxRepo) -> SandboxResult:
    try:
        response = await ctx.github.delete(repo_path(args.org, args.repo))
    except GatewayError as error:
        if error.code is not ToolErrorCode.NOT_FOUND:
            raise
        return _result(args, "absent")
    return _result(args, "deleted", response)


# ---- pushes --------------------------------------------------------------------------------------
def _contents_path(args: SandboxFile) -> str:
    return repo_path(args.org, args.repo, "contents", quote(args.path, safe="/"))


def _contents(args: SandboxFile) -> dict[str, JsonValue]:
    data = (FILLER * (args.size_bytes // len(FILLER) + 1))[: args.size_bytes]
    return {"message": "urmp sandbox step", "branch": args.branch,
            "content": base64.b64encode(data).decode("ascii")}  # fmt: skip


async def find_file_fn(ctx: ToolContext, args: SandboxFile) -> SandboxResult:
    found = await _get(ctx, _contents_path(args), {"ref": args.branch})
    if _field(found, "size") != args.size_bytes:
        raise _missing(f"no {args.path} of {args.size_bytes} bytes on {args.branch}")
    return _result(args, "accepted")


async def plan_put_file(ctx: ToolContext, args: SandboxFile) -> WouldResult:
    return await _plan("github.sandbox.put_file", find_file_fn, ctx, args, "PUT",
                       _contents_path(args), _contents(args))  # fmt: skip


async def put_file_fn(ctx: ToolContext, args: SandboxFile) -> SandboxResult:
    response = await ctx.github.request(
        "PUT", _contents_path(args), json=_contents(args), read_statuses=REFUSALS
    )
    if _ok(response):
        return _result(args, "accepted", response)
    return _refused_or_raise(args, response, "refused")


async def find_branch_fn(ctx: ToolContext, args: SandboxBranch) -> SandboxResult:
    if await _head(ctx, args, args.branch) is None:
        raise _missing(f"no branch {args.branch}")
    return _result(args, "accepted")


async def plan_create_branch(ctx: ToolContext, args: SandboxBranch) -> WouldResult:
    body: dict[str, JsonValue] = {"ref": f"refs/heads/{args.branch}", "start": args.start}
    return await _plan("github.sandbox.create_branch", find_branch_fn, ctx, args, "POST",
                       repo_path(args.org, args.repo, "git", "refs"), body)  # fmt: skip


async def create_branch_fn(ctx: ToolContext, args: SandboxBranch) -> SandboxResult:
    sha = await _head(ctx, args, args.start)
    if sha is None:
        raise _missing(f"no branch {args.start} to start from")
    response = await ctx.github.request(
        "POST", repo_path(args.org, args.repo, "git", "refs"),
        json={"ref": f"refs/heads/{args.branch}", "sha": sha}, read_statuses=REFUSALS,
    )  # fmt: skip
    if _ok(response):
        return _result(args, "accepted", response)
    return _refused_or_raise(args, response, "refused")


# The branch's head has no parent once the rewrite landed.
async def find_force_push_fn(ctx: ToolContext, args: SandboxForcePush) -> SandboxResult:
    head = await _head(ctx, args, args.branch)
    commit = await _get(ctx, repo_path(args.org, args.repo, "git", "commits", head or "-"))
    if head is None or _field(commit, "parents") != []:
        raise _missing(f"{args.branch} was not rewritten")
    return _result(args, "accepted")


async def plan_force_push(ctx: ToolContext, args: SandboxForcePush) -> WouldResult:
    path = repo_path(args.org, args.repo, "git", "refs", "heads", quote(args.branch, safe="/"))
    return await _plan("github.sandbox.force_push", find_force_push_fn, ctx, args, "PATCH",
                       path, {"force": True})  # fmt: skip


# A commit with the branch's tree and no parent: pointing the branch at it rewrites history.
async def force_push_fn(ctx: ToolContext, args: SandboxForcePush) -> SandboxResult:
    head = await _head(ctx, args, args.branch)
    commit = await _get(ctx, repo_path(args.org, args.repo, "git", "commits", head or "-"))
    tree = _field(commit, "tree", "sha")
    if head is None or not isinstance(tree, str):
        raise _missing(f"no head commit on {args.branch}")
    made = await ctx.github.post(
        repo_path(args.org, args.repo, "git", "commits"),
        json={"message": "urmp sandbox rewrite", "tree": tree, "parents": []},
    )
    path = repo_path(args.org, args.repo, "git", "refs", "heads", quote(args.branch, safe="/"))
    response = await ctx.github.request(
        "PATCH", path, json={"sha": _field(made.json(), "sha"), "force": True},
        read_statuses=REFUSALS,
    )  # fmt: skip
    if _ok(response):
        return _result(args, "accepted", response)
    return _refused_or_raise(args, response, "refused")


# ---- pull requests -------------------------------------------------------------------------------
async def _pulls(ctx: ToolContext, args: SandboxPull | SandboxMerge, state: str) -> list[JsonValue]:
    params = {"state": state, "head": f"{args.org}:{args.head}", "base": args.base}
    found = await _get(ctx, repo_path(args.org, args.repo, "pulls"), params)
    return found if isinstance(found, list) else []


async def find_pull_fn(ctx: ToolContext, args: SandboxPull) -> SandboxResult:
    if not await _pulls(ctx, args, "open"):
        raise _missing(f"no open pull request {args.head} -> {args.base}")
    return _result(args, "opened")


async def plan_open_pr(ctx: ToolContext, args: SandboxPull) -> WouldResult:
    body: dict[str, JsonValue] = {"title": args.title, "head": args.head, "base": args.base}
    return await _plan("github.sandbox.open_pr", find_pull_fn, ctx, args, "POST",
                       repo_path(args.org, args.repo, "pulls"), body)  # fmt: skip


async def open_pr_fn(ctx: ToolContext, args: SandboxPull) -> SandboxResult:
    body: JsonValue = {"title": args.title, "head": args.head, "base": args.base}
    response = await ctx.github.request(
        "POST", repo_path(args.org, args.repo, "pulls"), json=body, read_statuses=(422,)
    )
    if _ok(response):
        return _result(args, "opened", response)
    raise GatewayError(ToolErrorCode.PROVIDER_REJECTED, f"github: {_message(response)}"[:500])


async def find_merge_fn(ctx: ToolContext, args: SandboxMerge) -> SandboxResult:
    closed = await _pulls(ctx, args, "closed")
    if not any(_field(p, "merged_at") for p in closed):
        raise _missing(f"no merged pull request {args.head} -> {args.base}")
    return _result(args, "merged")


async def plan_merge_pr(ctx: ToolContext, args: SandboxMerge) -> WouldResult:
    path = repo_path(args.org, args.repo, "pulls")
    return await _plan("github.sandbox.merge_pr", find_merge_fn, ctx, args, "PUT", path,
                       {"head": args.head, "base": args.base, "method": args.method})  # fmt: skip


async def merge_pr_fn(ctx: ToolContext, args: SandboxMerge) -> SandboxResult:
    found = await _pulls(ctx, args, "open")
    number = _field(found[0], "number") if found else None
    if not isinstance(number, int):
        raise _missing(f"no open pull request {args.head} -> {args.base}")
    pull_path = repo_path(args.org, args.repo, "pulls", str(number))
    for attempt in range(MERGEABLE_TRIES):
        if _field(await _get(ctx, pull_path), "mergeable") is not None:
            break
        await asyncio.sleep(attempt + 1)
    response = await ctx.github.request(
        "PUT", f"{pull_path}/merge", json={"merge_method": args.method}, read_statuses=REFUSALS
    )
    if _ok(response):
        return _result(args, "merged", response)
    # 405: GitHub will not merge it, which is what a blocking rule causes.
    if response.status == 405:
        return _result(args, "blocked", response, _message(response))
    return _refused_or_raise(args, response, "blocked")


async def read_check_fn(ctx: ToolContext, args: SandboxCheck) -> SandboxResult:
    where = repo_path(args.org, args.repo, "commits", quote(args.ref, safe=""), "check-runs")
    runs = _field(await _get(ctx, where, {"check_name": args.name}), "check_runs")
    run = runs[0] if isinstance(runs, list) and runs else None
    if run is None:
        return _result(args, "missing")
    conclusion = _field(run, "conclusion")
    outcome: Outcome = "success" if conclusion == "success" else (
        "pending" if conclusion is None else "failure"
    )  # fmt: skip
    return _result(args, outcome, detail=str(conclusion) if conclusion else None)


find_repo = tool(
    name="github.sandbox.find_repo", description="Says whether a sandbox repository exists.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxRepo, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_repo_fn)  # fmt: skip
find_file = tool(
    name="github.sandbox.find_file", description="Says whether a step's file is on its branch.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxFile, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_file_fn)  # fmt: skip
find_branch = tool(
    name="github.sandbox.find_branch", description="Says whether a sandbox branch exists.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxBranch, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_branch_fn)  # fmt: skip
find_force_push = tool(
    name="github.sandbox.find_force_push", description="Says whether a branch was rewritten.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxForcePush, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_force_push_fn)  # fmt: skip
find_pull = tool(
    name="github.sandbox.find_pull", description="Says whether a pull request is open.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxPull, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_pull_fn)  # fmt: skip
find_merge = tool(
    name="github.sandbox.find_merge", description="Says whether a pull request was merged.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxMerge, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(find_merge_fn)  # fmt: skip

create_repo = tool(
    name="github.sandbox.create_repo",
    description="Creates a private repository with a first commit on main, in the sandbox org.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxRepo, output_model=SandboxResult,
    endpoint_class=WRITE, scope=sandbox_scope, natural_key=_key,
    read_back="github.sandbox.find_repo", dry_run=plan_create_repo, sandbox_only=True,
)(create_repo_fn)  # fmt: skip
delete_repo = tool(
    name="github.sandbox.delete_repo",
    description="Deletes a sandbox repository; absent when it is already gone.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxRepo, output_model=SandboxResult,
    endpoint_class=WRITE, scope=sandbox_scope, destructive=True, natural_key=_key,
    read_back="github.sandbox.find_repo", dry_run=plan_delete_repo, sandbox_only=True,
)(delete_repo_fn)  # fmt: skip
put_file = tool(
    name="github.sandbox.put_file",
    description="Commits a file of filler bytes; says whether GitHub accepted or refused it.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxFile, output_model=SandboxResult,
    endpoint_class=WRITE, scope=sandbox_scope, natural_key=_key,
    read_back="github.sandbox.find_file", dry_run=plan_put_file, sandbox_only=True,
)(put_file_fn)  # fmt: skip
create_branch = tool(
    name="github.sandbox.create_branch",
    description="Creates a branch from another; says whether GitHub accepted or refused it.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxBranch,
    output_model=SandboxResult, endpoint_class=WRITE, scope=sandbox_scope, natural_key=_key,
    read_back="github.sandbox.find_branch", dry_run=plan_create_branch, sandbox_only=True,
)(create_branch_fn)  # fmt: skip
force_push = tool(
    name="github.sandbox.force_push",
    description="Points a branch at an unrelated commit; says whether GitHub refused it.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxForcePush,
    output_model=SandboxResult, endpoint_class=WRITE, scope=sandbox_scope, destructive=True,
    natural_key=_key, read_back="github.sandbox.find_force_push", dry_run=plan_force_push,
    sandbox_only=True,
)(force_push_fn)  # fmt: skip
open_pr = tool(
    name="github.sandbox.open_pr",
    description="Opens a pull request between two sandbox branches.",
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxPull, output_model=SandboxResult,
    endpoint_class=WRITE, scope=sandbox_scope, natural_key=_key,
    read_back="github.sandbox.find_pull", dry_run=plan_open_pr, sandbox_only=True,
)(open_pr_fn)  # fmt: skip
merge_pr = tool(
    name="github.sandbox.merge_pr",
    description=(
        "Tries to merge the open pull request between two branches with a merge method (merge "
        "by default): merged or blocked."
    ),
    domain=Domain.CODE, role=Role.EXECUTE, input_model=SandboxMerge, output_model=SandboxResult,
    endpoint_class=WRITE, scope=sandbox_scope, natural_key=_key,
    read_back="github.sandbox.find_merge", dry_run=plan_merge_pr, sandbox_only=True,
)(merge_pr_fn)  # fmt: skip
read_check = tool(
    name="github.sandbox.read_check",
    description="Reads one check run's conclusion on a sandbox ref.",
    domain=Domain.CODE, role=Role.READ, input_model=SandboxCheck, output_model=SandboxResult,
    endpoint_class=READ, scope=sandbox_scope, sandbox_only=True,
)(read_check_fn)  # fmt: skip

SANDBOX_TOOLS = (
    find_repo, find_file, find_branch, find_force_push, find_pull, find_merge, create_repo,
    delete_repo, put_file, create_branch, force_push, open_pr, merge_pr, read_check,
)  # fmt: skip
