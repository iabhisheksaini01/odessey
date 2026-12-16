import asyncio
import base64
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import ToolErrorCode, WouldResult
from urmp_contracts.tools.github import LfsPush, LfsPushed, LfsPushes, RepoRef

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.jobs import JobProgress
from urmp_gateway.registry import ToolContext, ToolSpec
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.bulk import action_tools
from urmp_gateway.toolboxes.github.listing import repo_path
from urmp_gateway.toolboxes.github.repo_writes import get_repo_fn, repo_key, repo_scope
from urmp_gateway.toolboxes.github.writes import pending, plan_create

# Git LFS objects after a GEI import (doc 10, 12.3; ADR-070). GEI moves the Git history but not
# the LFS objects. The job mirrors the ADO repository into a scratch directory, fetches every
# LFS object, pushes them all to the GitHub repository, then fetches them back from GitHub into
# a second, empty mirror: the object ids and sizes must be the same set. Git runs with argument
# lists; credentials go to the child as http.extraHeader in its environment, never in argv or a
# URL. The scratch directory is removed whatever happens.
PUSH_LFS = "bulk.lfs.push"
ADO_GIT = "https://dev.azure.com"
GITHUB_GIT = "https://github.com"
# A step that runs longer is stopped and the attempt fails, to be retried.
STEP_SECONDS = 2 * 3600

Urls = Callable[[LfsPush, str], tuple[str, str]]
Runner = Callable[[list[str], Path, Mapping[str, str]], Awaitable[None]]


def git_urls(args: LfsPush, ado_org: str) -> tuple[str, str]:
    source = (f"{ADO_GIT}/{segment(ado_org)}/{segment(args.source_project)}/_git/"
              f"{segment(args.source_repository)}")  # fmt: skip
    return source, f"{GITHUB_GIT}/{args.org}/{args.repo}.git"


def _basic(user: str, secret: str) -> str:
    return "Authorization: Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode("ascii")


# Each credential only for its own host; nothing from the caller's git configuration is read.
def git_env(home: Path, ado_pat: str, github_token: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": f"http.{ADO_GIT}/.extraheader",
        "GIT_CONFIG_VALUE_0": _basic("", ado_pat),
        "GIT_CONFIG_KEY_1": f"http.{GITHUB_GIT}/.extraheader",
        "GIT_CONFIG_VALUE_1": _basic("x-access-token", github_token),
    }


async def run_git(command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
    git = shutil.which("git")
    if git is None:
        raise GatewayError(ToolErrorCode.PRECONDITION_FAILED, f"{PUSH_LFS}: git is not installed")
    # The command is a fixed list; only scratch paths and the two remote URLs vary.
    process = await asyncio.create_subprocess_exec(
        git, *command, cwd=cwd, env=dict(env),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        code = await asyncio.wait_for(process.wait(), STEP_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        why = f"{PUSH_LFS}: git {command[0]} ran past {STEP_SECONDS} s"
        raise GatewayError(ToolErrorCode.PROVIDER_5XX, why) from None
    if code != 0:
        # The output is not kept: it can name the remotes, and git prints nothing secret here,
        # but nothing in it changes what a human or a retry does.
        raise GatewayError(ToolErrorCode.PROVIDER_5XX,
                           f"{PUSH_LFS}: git {' '.join(command[:2])} exited {code}")  # fmt: skip


# The LFS objects a mirror holds: <oid> files under lfs/objects/<2>/<2>/.
def lfs_objects(mirror: Path) -> dict[str, int]:
    root = mirror / "lfs" / "objects"
    if not root.is_dir():
        return {}
    return {f.name: f.stat().st_size for f in root.glob("*/*/*") if f.is_file()}


async def _mirror(run: Runner, url: str, scratch: Path, name: str, env: Mapping[str, str]) -> Path:
    await run(["clone", "--mirror", "--quiet", url, name], scratch, env)
    mirror = scratch / name
    await run(["lfs", "fetch", "--all", "origin"], mirror, env)
    return mirror


# What GitHub serves: git lfs fetch exits non-zero when an object is missing there, and what it
# did fetch is still counted, so the missing ones can be named.
async def _served(run: Runner, url: str, scratch: Path, env: Mapping[str, str]) -> dict[str, int]:
    await run(["clone", "--mirror", "--quiet", url, "target.git"], scratch, env)
    mirror = scratch / "target.git"
    try:
        await run(["lfs", "fetch", "--all", "origin"], mirror, env)
    except GatewayError as error:
        if error.code is not ToolErrorCode.PROVIDER_5XX:
            raise
    return lfs_objects(mirror)


def push_lfs_job(
    urls: Urls = git_urls, run: Runner = run_git
) -> Callable[[ToolContext, LfsPush, JobProgress], Awaitable[LfsPushes]]:
    async def job(ctx: ToolContext, args: LfsPush, progress: JobProgress) -> LfsPushes:
        ado = ctx.for_tool(ctx.tool, "ado.rest.read").ado
        if ado.org is None or args.source_org != ado.org:
            raise denied(f"{PUSH_LFS}: the source is not this gateway's ADO organization")
        source_url, target_url = urls(args, ado.org)
        github = ctx.for_tool(ctx.tool, "github.rest.write").github
        with tempfile.TemporaryDirectory(prefix="urmp-lfs-") as name:
            scratch = Path(name)
            env = git_env(scratch, (await ado.secret()).get_secret_value(),
                          (await github.secret()).get_secret_value())  # fmt: skip
            source = await _mirror(run, source_url, scratch, "source.git", env)
            wanted = lfs_objects(source)
            if wanted:
                await run(["lfs", "push", "--all", target_url], source, env)
                found = await _served(run, target_url, scratch, env)
                missing = sorted(oid for oid, size in wanted.items() if found.get(oid) != size)
                if missing:
                    await progress.attach("missing", [{"oid": oid} for oid in missing])
                    served = len(wanted) - len(missing)
                    why = f"{PUSH_LFS}: GitHub serves {served} of {len(wanted)} objects"
                    raise GatewayError(ToolErrorCode.PROVIDER_5XX, why)
        pushed = LfsPushed(org=args.org, repo=args.repo, objects=len(wanted),
                           bytes=sum(wanted.values()))  # fmt: skip
        return LfsPushes(items=(pushed,))

    return job


def lfs_body(args: LfsPush) -> dict[str, JsonValue]:
    return {"repository": args.repo, "sourceOrg": args.source_org,
            "sourceProject": args.source_project,
            "sourceRepository": args.source_repository}  # fmt: skip


# The objects cannot be counted without a clone, so the dry run says the push will run, after
# the import when the repository is not there yet.
async def plan_push(ctx: ToolContext, args: LfsPush) -> WouldResult:
    reader = ctx.for_tool(ctx.tool, "github.rest.read")
    exists = (await get_repo_fn(reader, RepoRef(org=args.org, repo=args.repo))).exists
    waits = [] if exists else [pending("repository exists", f"{args.repo} is imported earlier")]
    path = repo_path(args.org, args.repo, "lfs")
    return plan_create(PUSH_LFS, "POST", path, lfs_body(args), waits)


def lfs_tools(urls: Urls = git_urls, run: Runner = run_git) -> tuple[ToolSpec, ...]:
    return action_tools(
        name=PUSH_LFS,
        description="Pushes an imported repository's Git LFS objects from ADO to GitHub and "
        "checks GitHub serves every one.",
        domain=Domain.CODE,
        input_model=LfsPush,
        output_model=LfsPushes,
        endpoint_class="github.rest.write",
        scope=repo_scope,
        job=push_lfs_job(urls, run),
        dry_run=plan_push,
        natural_key=repo_key,
        request_body=lfs_body,
    )


LFS_TOOLS = lfs_tools()
