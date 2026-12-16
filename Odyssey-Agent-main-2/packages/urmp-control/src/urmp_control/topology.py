from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from pydantic import BaseModel, ValidationError
from urmp_contracts.envelopes import CallerContext, Role, ToolError
from urmp_contracts.errors import GatewayRefusedError
from urmp_contracts.tools.ado import (
    PipelinesResources,
    ProjectMemberships,
    Projects,
    Repositories,
    Submodules,
    WorkItemCount,
)
from urmp_contracts.topology import ProjectRef

from urmp_control.engines.topology import ProjectReads, Read
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import ToolCaller, raise_if_retryable
from urmp_control.llm.types import JsonObject

# The topology evidence reads (doc 10, 6.2; ADR-041), made before the Topology Agent runs, as a
# service caller with read tools only and no skill. Every project the org lists is read the
# same way; what one read cannot show stays unknown in the summary, it does not stop the run.
TOPOLOGY_READER = "service:topology"
LIST_PROJECTS = "ado.core.list_projects"
MEMBERSHIPS = "ado.graph.list_memberships"
PIPELINES = "ado.pipelines.list_resources"
REPOSITORIES = "ado.git.list_repos"
SUBMODULES = "ado.git.list_submodules"
WORK_ITEMS = "ado.wit.count_work_items"
# A result too large to return inline comes as an artifact; reading those is bulk work (7.1).
NOT_INLINE = "RESULT_NOT_INLINE"


def topology_reader(tenant: str, run_id: str) -> CallerContext:
    return CallerContext(
        run_id=run_id,
        tenant=tenant,
        principal=TOPOLOGY_READER,
        role=Role.READ,
        skill=None,
        tool_allowlist_hash=None,
    )


async def _body(tools: ToolCaller, name: str, arguments: JsonObject) -> tuple[JsonObject, str]:
    body = await tools.call(name, arguments)
    raise_if_retryable(name, body)
    ledger_id = body.get("ledger_id")
    if not isinstance(ledger_id, str) or not ledger_id:
        raise GatewayRefusedError(f"{name} returned no ledger id")
    return body, ledger_id


def _value[M: BaseModel](name: str, data: object, model: type[M]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError:
        raise GatewayRefusedError(f"{name} returned data that breaks its contract") from None


async def _read[M: BaseModel](
    tools: ToolCaller, name: str, arguments: JsonObject, model: type[M]
) -> Read[M]:
    body, ledger_id = await _body(tools, name, arguments)
    if body.get("status") == "error":
        code = ToolError.model_validate(body.get("error")).code
        return Read(tool=name, ledger_id=ledger_id, code=code)
    data = body.get("data")
    if data is None:
        return Read(tool=name, ledger_id=ledger_id, code=NOT_INLINE)
    return Read(tool=name, ledger_id=ledger_id, value=_value(name, data, model))


# Without the project list there is nothing to decide about, so its refusal ends the step with
# the gateway's own error.
async def _projects(tools: ToolCaller) -> tuple[str, tuple[ProjectRef, ...]]:
    body, ledger_id = await _body(tools, LIST_PROJECTS, {})
    if body.get("status") == "error":
        raise ToolRefusedError(LIST_PROJECTS, ToolError.model_validate(body.get("error")))
    data = body.get("data")
    if data is None:
        raise GatewayRefusedError(f"{LIST_PROJECTS} returned no inline data")
    listed = _value(LIST_PROJECTS, data, Projects)
    return ledger_id, tuple(ProjectRef(id=p.id, name=p.name) for p in listed.items)


# Disabled repositories cannot be read and empty ones hold no .gitmodules.
async def _submodules(
    tools: ToolCaller, project: str, repositories: Read[Repositories]
) -> tuple[tuple[str, Read[Submodules]], ...]:
    found: list[tuple[str, Read[Submodules]]] = []
    for repo in repositories.value.items if repositories.value else ():
        if repo.is_disabled or repo.default_branch is None:
            continue
        args: JsonObject = {"project": project, "repository": repo.name}
        found.append((repo.name, await _read(tools, SUBMODULES, args, Submodules)))
    return tuple(found)


async def _project(tools: ToolCaller, project: ProjectRef) -> ProjectReads:
    args: JsonObject = {"project": project.name}
    memberships = await _read(tools, MEMBERSHIPS, args, ProjectMemberships)
    pipelines = await _read(tools, PIPELINES, args, PipelinesResources)
    repositories = await _read(tools, REPOSITORIES, args, Repositories)
    submodules = await _submodules(tools, project.name, repositories)
    work_items = await _read(tools, WORK_ITEMS, args, WorkItemCount)
    return ProjectReads(
        project=project,
        memberships=memberships,
        pipelines=pipelines,
        repositories=repositories,
        submodules=submodules,
        work_items=work_items,
    )


SaveReads = Callable[[ProjectReads], Awaitable[None]]


# The ledger id of the project list, and every project's reads, one project after another. A
# project in `saved` is not read again, and `save` gets each project once its reads are made, so
# a retried activity goes on from the project it was reading (ADR-041).
async def gather_evidence(
    tools: ToolCaller,
    *,
    saved: Mapping[UUID, ProjectReads] | None = None,
    save: SaveReads | None = None,
) -> tuple[str, tuple[ProjectReads, ...]]:
    listed, projects = await _projects(tools)
    found: list[ProjectReads] = []
    for project in projects:
        reads = (saved or {}).get(project.id)
        if reads is None:
            reads = await _project(tools, project)
            if save is not None:
                await save(reads)
        found.append(reads)
    return listed, tuple(found)
