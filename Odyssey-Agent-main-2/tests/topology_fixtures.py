import json
import re
from collections import defaultdict
from typing import Any

import httpx
from ado_replay import FIXTURES_DIR, ORG, AdoReplay, Route, call, fixture
from eval_rig import SkillRecordings
from repo_layout import REPO_ROOT
from urmp_contracts.tools.ado import (
    PipelinesResources,
    ProjectMemberships,
    Repositories,
    Submodules,
    WorkItemCount,
)
from urmp_contracts.topology import ProjectRef
from urmp_control.engines.topology import ProjectReads, Read
from urmp_control.llm.types import JsonObject
from urmp_gateway.errors import GatewayError

# The seeded org's four projects as scripts/record_ado_fixtures.py --topology recorded them
# (doc 10, 6.2), run through the real gateway tools.
TOPOLOGY = FIXTURES_DIR / "topology"
# The service hook skill's recorded listing answers a read of one subscription by id (ADR-076).
SUBSCRIPTIONS = (REPO_ROOT / "skills" / "providers" / "azure-devops" / "integrations"
                 / "service-hook" / "fixtures" / "subscriptions.json")  # fmt: skip
SUBSCRIPTION = re.compile(r"^/_apis/hooks/subscriptions/([0-9a-f-]{36})$")
SOURCE_ORG = "contoso-source"
PROJECTS = ("Payments", "test1", "Checkout", "Platform")


def slug(name: str) -> str:
    return name.lower()


# Every recording of one project, by request path. Two pipelines on one repository read the same
# file, so a path can hold more than one recording.
def project_routes(name: str) -> dict[str, Route]:
    routes: dict[str, list[str]] = defaultdict(list)
    for path in sorted((TOPOLOGY / slug(name)).glob("*.json")):
        recorded = f"topology/{slug(name)}/{path.stem}"
        routes[fixture(recorded)["request"]["path"]].append(recorded)
    return {path: list(names) for path, names in routes.items()}


class Ledger:
    def __init__(self) -> None:
        self.next = 0

    def id(self) -> str:
        self.next += 1
        return f"tc_{self.next}"


# Graph group listings share one path across projects (only scopeDescriptor differs), so each
# project's reads are served from its own recordings.
async def _read(model: type[Any], ledger: Ledger, tool: str, **args: Any) -> Read[Any]:
    out = await call(AdoReplay(project_routes(args["project"])), tool, **args)
    assert isinstance(out, model)
    return Read(tool=tool, ledger_id=ledger.id(), value=out)


async def project_reads(project: ProjectRef, ledger: Ledger) -> ProjectReads:
    name = project.name
    memberships = await _read(
        ProjectMemberships, ledger, "ado.graph.list_memberships", project=name
    )
    pipelines = await _read(
        PipelinesResources, ledger, "ado.pipelines.list_resources", project=name
    )
    repositories = await _read(Repositories, ledger, "ado.git.list_repos", project=name)
    assert isinstance(repositories.value, Repositories)
    submodules = []
    for repo in repositories.value.items:
        if repo.is_disabled or repo.default_branch is None:
            continue
        read = await _read(
            Submodules, ledger, "ado.git.list_submodules", project=name, repository=repo.name
        )
        submodules.append((repo.name, read))
    work_items = await _read(WorkItemCount, ledger, "ado.wit.count_work_items", project=name)
    return ProjectReads(
        project=project,
        memberships=memberships,
        pipelines=pipelines,
        repositories=repositories,
        submodules=tuple(submodules),
        work_items=work_items,
    )


def project_refs() -> tuple[ProjectRef, ...]:
    refs = []
    for name in PROJECTS:
        recorded = fixture(f"topology/{slug(name)}/get_project")["body"]
        refs.append(ProjectRef(id=recorded["id"], name=recorded["name"]))
    return tuple(refs)


# The ledger id of the project listing, and every project's reads.
async def org_reads(ledger: Ledger | None = None) -> tuple[str, tuple[ProjectReads, ...]]:
    ledger = ledger or Ledger()
    listed = ledger.id()
    return listed, tuple([await project_reads(ref, ledger) for ref in project_refs()])


# The gateway as a caller sees it: each tool call replayed through the real tool, answered
# with a ToolResult body and a ledger id. replies stands in for chosen calls, by tool and the
# project (and repository) they read.
class ReplayTools:
    def __init__(self, replies: dict[tuple[str, ...], JsonObject] | None = None) -> None:
        self.replies = replies or {}
        self.ledger = Ledger()
        self.calls: list[tuple[str, JsonObject]] = []

    async def call(self, name: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((name, arguments))
        ledger_id = self.ledger.id()
        key = (name, *(str(v) for v in arguments.values()))
        if key in self.replies:
            return {**self.replies[key], "ledger_id": ledger_id}
        if name == "ado.core.list_projects":
            routes: dict[str, Route] = {"/_apis/projects": "list_projects"}
        else:
            routes = project_routes(str(arguments["project"]))
        try:
            out = await call(AdoReplay(routes), name, **arguments)
        except GatewayError as error:
            failed = error.to_tool_error().model_dump(mode="json")
            return {"status": "error", "error": failed, "ledger_id": ledger_id}
        return {"status": "ok", "data": out.model_dump(mode="json"), "ledger_id": ledger_id}


def refused(code: str, retryable: bool = False) -> JsonObject:
    return {"status": "error", "error": {"code": code, "message": "no", "retryable": retryable}}


Key = tuple[str, str, tuple[tuple[str, str], ...]]


def _key(host: str, path: str, params: dict[str, str]) -> Key:
    return host, path, tuple(sorted(params.items()))


# The org's recordings for a WF1 run: the project listing and every project's topology reads,
# matched on host, path and query, since one path serves every project (graph groups differ only
# in scopeDescriptor). Paths the skill recorded go to the skill's recordings, so its eval cases
# read what they were recorded with. The first request to each path in failing answers 503;
# every request under a refused path answers 401, as ADO does to a token without the scope.
class OrgRecordings:
    def __init__(
        self, skill: SkillRecordings, failing: tuple[str, ...] = (), refused: tuple[str, ...] = ()
    ) -> None:
        self.skill = skill
        self.failing = list(failing)
        self.refused = refused
        self.records: dict[Key, dict[str, Any]] = {}
        for path in [FIXTURES_DIR / "list_projects.json", *sorted(TOPOLOGY.glob("*/*.json"))]:
            record = json.loads(path.read_text("utf-8"))
            request = record["request"]
            key = _key(request.get("host", "dev.azure.com"), request["path"], request["params"])
            self.records.setdefault(key, record)
        # The plan's pipeline-run reads ask for runs since a date that moves with each run, so
        # they are served by path (ADR-058).
        self.by_path: dict[str, dict[str, Any]] = {}
        for path in sorted((FIXTURES_DIR / "plan").glob("*.json")):
            record = json.loads(path.read_text("utf-8"))
            self.by_path[record["request"]["path"]] = record

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0].removeprefix(f"/{ORG}")
        if path in self.failing:
            self.failing.remove(path)
            return httpx.Response(503, json={"message": "unavailable"})
        if path.startswith(self.refused) and self.refused:
            return httpx.Response(401, json={"message": "the token lacks this scope"})
        if found := SUBSCRIPTION.match(path):
            listing = json.loads(SUBSCRIPTIONS.read_text("utf-8"))["body"]["value"]
            hook = next((h for h in listing if h["id"] == found[1]), None)
            if hook is None:
                return httpx.Response(404, json={"message": "no subscription"})
            return httpx.Response(200, json=hook)
        record = self.records.get(_key(request.url.host, path, dict(request.url.params)))
        if record is None and path.endswith("/PipelineRuns"):
            record = self.by_path.get(path)
        if path in self.skill.records or record is None:
            return self.skill(request)
        return httpx.Response(record["status"], json=record["body"], headers=record["headers"])
