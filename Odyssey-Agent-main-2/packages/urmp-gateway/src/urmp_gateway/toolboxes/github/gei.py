import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Final

from pydantic import JsonValue
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import ArtifactRef, ToolErrorCode
from urmp_contracts.tools.github import GeiMigration, GeiMigrations, RepoImport, RepoRef

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.jobs import JobProgress
from urmp_gateway.registry import ToolContext, ToolSpec
from urmp_gateway.toolboxes.ado.base import segment
from urmp_gateway.toolboxes.bulk import action_tools
from urmp_gateway.toolboxes.github.repo_writes import (
    delete_repo_fn,
    get_repo_fn,
    import_body,
    plan_import,
    repo_key,
    repo_scope,
)
from urmp_gateway.toolboxes.http import ProviderSession
from urmp_gateway.toolboxes.records import json_object, unreadable

# A repository through GitHub Enterprise Importer (doc 10, 12.3; ADR-070), with the GraphQL
# GitHub's own CLI (gh-gei) sends. The job resumes the migration id it saved, or adopts one an
# earlier attempt started before it could save it, and only otherwise starts a migration. It then
# reads the migration until it ends and keeps a copy of its log, which GitHub keeps for one day.
MIGRATE_REPO = "bulk.gei.migrate_repo"
ADO_SERVER = "https://dev.azure.com"
SOURCE_NAME = "Azure DevOps Source"
PENDING = frozenset({"QUEUED", "IN_PROGRESS", "PENDING_VALIDATION"})
SUCCEEDED: Final = "SUCCEEDED"
POLL_SECONDS = 30
# A migration not done after this many reads (a day at the default) fails rather than wait on.
MAX_POLLS = 2880
# The log URL may still be empty just after the migration ends.
LOG_POLLS = 10
# The log link is on GitHub's hosts and redirects to its importer storage, that one host only.
LOG_HOSTS = ("githubusercontent.com", "github.com", "octoshiftstorageprod.blob.core.windows.net")
MAX_LOG_BYTES = 50 * 1024**2

ORG_ID = "query($login: String!) { organization(login: $login) { id } }"
CREATE_SOURCE = (
    "mutation($name: String!, $url: String!, $ownerId: ID!, $type: MigrationSourceType!) {"
    " createMigrationSource(input: {name: $name, url: $url, ownerId: $ownerId, type: $type})"
    " { migrationSource { id } } }"
)
START = (
    "mutation($sourceId: ID!, $ownerId: ID!, $sourceRepositoryUrl: URI!, $repositoryName: String!,"
    " $continueOnError: Boolean!, $accessToken: String!, $githubPat: String,"
    " $targetRepoVisibility: String, $lockSource: Boolean) {"
    " startRepositoryMigration(input: {sourceId: $sourceId, ownerId: $ownerId,"
    " sourceRepositoryUrl: $sourceRepositoryUrl, repositoryName: $repositoryName,"
    " continueOnError: $continueOnError, accessToken: $accessToken, githubPat: $githubPat,"
    " targetRepoVisibility: $targetRepoVisibility, lockSource: $lockSource})"
    " { repositoryMigration { id state } } }"
)
MIGRATION = (
    "query($id: ID!) { node(id: $id) { ... on Migration {"
    " id state failureReason warningsCount migrationLogUrl } } }"
)
BY_NAME = (
    "query($org: String!, $repo: String!) { organization(login: $org) {"
    " repositoryMigrations(last: 5, repositoryName: $repo) { nodes { id state createdAt } } } }"
)

Sleep = Callable[[float], Awaitable[None]]


# GraphQL answers 200 with errors; only their type names, never their messages, are kept.
async def graphql(
    session: ProviderSession, query: str, variables: dict[str, JsonValue], what: str
) -> dict[str, JsonValue]:
    response = await session.post("/graphql", json={"query": query, "variables": variables})
    body = json_object(response.json(), what)
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        types = sorted({
            str(e["type"]) for e in errors
            if isinstance(e, dict) and isinstance(e.get("type"), str)
        })  # fmt: skip
        raise GatewayError(ToolErrorCode.PROVIDER_REJECTED,
                           f"{what}: GitHub answered {', '.join(types) or 'an error'}")  # fmt: skip
    return json_object(body.get("data"), what)


def _source_url(org: str, args: RepoImport) -> str:
    return f"{ADO_SERVER}/{segment(org)}/{segment(args.source_project)}/_git/" + segment(
        args.source_repository
    )


async def _adopted(gei: ProviderSession, args: RepoImport, since: datetime) -> str | None:
    what = f"GEI migrations of {args.repo}"
    data = await graphql(gei, BY_NAME, {"org": args.org, "repo": args.repo}, what)
    org = json_object(data.get("organization"), what)
    nodes = json_object(org.get("repositoryMigrations"), what).get("nodes")
    found: list[tuple[datetime, str]] = []
    for raw in nodes if isinstance(nodes, list) else []:
        node = json_object(raw, what)
        created, state, migration = node.get("createdAt"), node.get("state"), node.get("id")
        if not (isinstance(created, str) and isinstance(migration, str)):
            raise unreadable(what, "a migration has no id or createdAt")
        at = datetime.fromisoformat(created)
        if at >= since and (state in PENDING or state == SUCCEEDED):
            found.append((at, migration))
    return max(found)[1] if found else None


async def _started(ctx: ToolContext, args: RepoImport) -> str:
    ado = ctx.for_tool(ctx.tool, "ado.rest.read").ado
    if ado.org is None or args.source_org != ado.org:
        raise denied(f"{MIGRATE_REPO}: the source is not this gateway's ADO organization")
    reader = ctx.for_tool(ctx.tool, "github.rest.read")
    if (await get_repo_fn(reader, RepoRef(org=args.org, repo=args.repo))).exists:
        raise GatewayError(ToolErrorCode.PRECONDITION_FAILED,
                           f"{MIGRATE_REPO}: {args.org}/{args.repo} already exists")  # fmt: skip
    gei = ctx.gei
    what = f"GEI migration of {args.repo}"
    org = json_object((await graphql(gei, ORG_ID, {"login": args.org}, what)).get("organization"),
                      what)  # fmt: skip
    owner = org.get("id")
    created = await graphql(gei, CREATE_SOURCE, {
        "name": SOURCE_NAME, "url": ADO_SERVER, "ownerId": owner, "type": "AZURE_DEVOPS",
    }, what)  # fmt: skip
    source = json_object(json_object(created.get("createMigrationSource"), what)
                         .get("migrationSource"), what).get("id")  # fmt: skip
    started = await graphql(gei, START, {
        "sourceId": source, "ownerId": owner, "sourceRepositoryUrl": _source_url(ado.org, args),
        "repositoryName": args.repo, "continueOnError": True,
        "accessToken": (await ado.secret()).get_secret_value(),
        "githubPat": (await gei.secret()).get_secret_value(),
        "targetRepoVisibility": args.visibility, "lockSource": False,
    }, what)  # fmt: skip
    migration = json_object(json_object(started.get("startRepositoryMigration"), what)
                            .get("repositoryMigration"), what).get("id")  # fmt: skip
    if not isinstance(migration, str):
        raise unreadable(what, "GitHub returned no migration id")
    return migration


async def _read(gei: ProviderSession, migration: str) -> dict[str, JsonValue]:
    what = f"GEI migration {migration}"
    return json_object((await graphql(gei, MIGRATION, {"id": migration}, what)).get("node"), what)


def _ended_badly(node: dict[str, JsonValue]) -> bool:
    return node.get("state") not in PENDING and node.get("state") != SUCCEEDED


# A failed import can leave its repository behind, and a new start refuses a name that exists.
# This job's own start found the name free (_started), so what is there now is what the failed
# import made: it is deleted before importing again under the approved name (ADR-078).
async def _clear_failed_import(ctx: ToolContext, args: RepoImport) -> None:
    writer = ctx.for_tool(ctx.tool, "github.rest.write")
    await delete_repo_fn(writer, RepoRef(org=args.org, repo=args.repo))


async def _finished(
    gei: ProviderSession, migration: str, sleep: Sleep, poll: float
) -> dict[str, JsonValue]:
    for _ in range(MAX_POLLS):
        node = await _read(gei, migration)
        if node.get("state") not in PENDING:
            return node
        await sleep(poll)
    raise GatewayError(ToolErrorCode.PROVIDER_5XX, f"GEI migration {migration} did not end")


async def _log(
    gei: ProviderSession,
    migration: str,
    node: dict[str, JsonValue],
    progress: JobProgress,
    sleep: Sleep,
    poll: float,
) -> ArtifactRef | None:
    url = node.get("migrationLogUrl")
    for _ in range(LOG_POLLS):
        if isinstance(url, str) and url:
            break
        await sleep(poll)
        url = (await _read(gei, migration)).get("migrationLogUrl")
    rows: list[JsonValue] = []
    reason = node.get("failureReason")
    if isinstance(reason, str) and reason:
        rows.append({"failure_reason": reason})
    if isinstance(url, str) and url:
        try:
            body = await gei.download(url, LOG_HOSTS, MAX_LOG_BYTES)
        except GatewayError as error:
            # A link off GitHub's hosts or a log too large is noted; the migration's own outcome
            # stands. A provider failure is raised, and retried.
            if error.code is not ToolErrorCode.UNREADABLE:
                raise
            rows.append({"log_unavailable": error.message})
        else:
            rows += [{"line": line} for line in body.decode("utf-8", "replace").splitlines()]
    return await progress.attach("log", rows) if rows else None


def migrate_repo_job(
    sleep: Sleep = asyncio.sleep, poll: float = POLL_SECONDS
) -> Callable[[ToolContext, RepoImport, JobProgress], Awaitable[GeiMigrations]]:
    async def job(ctx: ToolContext, args: RepoImport, progress: JobProgress) -> GeiMigrations:
        gei = ctx.gei
        saved = progress.saved.get("migration_id")
        migration = saved if isinstance(saved, str) else None
        # A human's rerun keeps the saved migration. One that succeeded or is still running is
        # read again; one that ended in failure is replaced by a new start.
        if migration is not None and _ended_badly(await _read(gei, migration)):
            await _clear_failed_import(ctx, args)
            migration = None
        if migration is None:
            migration = await _adopted(gei, args, progress.queued_at)
            migration = migration or await _started(ctx, args)
            await progress.save({"migration_id": migration})
        node = await _finished(gei, migration, sleep, poll)
        log = await _log(gei, migration, node, progress, sleep, poll)
        state = node.get("state")
        if state != SUCCEEDED:
            where = f"; log {log.key}" if log is not None else ""
            why = f"GEI migration {migration} of {args.repo} ended {state}{where}"
            raise GatewayError(ToolErrorCode.PROVIDER_REJECTED, why)
        warnings = node.get("warningsCount")
        return GeiMigrations(items=(GeiMigration(
            org=args.org, repo=args.repo, migration_id=migration, state=SUCCEEDED,
            warnings_count=warnings if isinstance(warnings, int) else 0, log=log,
        ),))  # fmt: skip

    return job


def gei_tools(sleep: Sleep = asyncio.sleep, poll: float = POLL_SECONDS) -> tuple[ToolSpec, ...]:
    return action_tools(
        name=MIGRATE_REPO,
        description="Imports an ADO repository into a new GitHub repository with GitHub "
        "Enterprise Importer, and keeps a copy of the migration log. Its dry run checks the "
        "importer's preconditions.",
        domain=Domain.CODE,
        input_model=RepoImport,
        output_model=GeiMigrations,
        endpoint_class="github.graphql",
        scope=repo_scope,
        job=migrate_repo_job(sleep, poll),
        dry_run=plan_import,
        natural_key=repo_key,
        request_body=import_body,
    )


GEI_TOOLS = gei_tools()
