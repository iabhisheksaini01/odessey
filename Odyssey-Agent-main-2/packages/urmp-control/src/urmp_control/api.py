import logging
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from temporalio.client import WorkflowFailureError, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from urmp_contracts.catalog import Catalog
from urmp_contracts.errors import UrmpError
from urmp_contracts.human import REQUEST_ROLES, AnswerDecision, ApprovePlan
from urmp_contracts.ids import RunId
from urmp_contracts.settings import Settings
from urmp_contracts.skills import Skill

from urmp_control.runs import DecisionView, Runs, ScopeView

logger = logging.getLogger(__name__)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StartRun(_Body):
    by: str = Field(description="Principal starting the run, for example user:poc-operator")
    run_id: RunId | None = Field(default=None, description="Leave empty to get run_MMDDhhmmss")


class Decide(_Body):
    choice: str = Field(description="One of the decision's options")
    by: str
    reason: str | None = None
    rollback: bool = Field(
        default=False, description="Answer a decision of the rollback, not the run"
    )


class Approve(_Body):
    manifest_hash: str = Field(description="The sealed plan's hash from GET /plan")
    by: str
    choice: str = "approve"
    reason: str | None = None
    acknowledged: tuple[str, ...] = ()


class Execute(_Body):
    by: str
    entities: tuple[str, ...] = Field(
        default=(), description="Only these entities, for example code.repo; empty means all"
    )
    targets: tuple[str, ...] = Field(
        default=(), description="Only these target keys; empty means all"
    )


class ObjectRef(_Body):
    entity: Annotated[str, Field(min_length=1)]
    key: Annotated[str, Field(min_length=1)]


class ChooseScope(_Body):
    by: str
    reason: Annotated[str, Field(min_length=1)]
    left_out: tuple[ObjectRef, ...] = ()


class RollBack(_Body):
    by: str
    reason: Annotated[str, Field(min_length=1)]
    from_level: Annotated[int, Field(ge=0)] = 0


def _dump(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, tuple | list):
        return [_dump(v) for v in value]
    return value


def _ok(value: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(_dump(value), status_code=status)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _where(loc: Sequence[Any]) -> str:
    return ".".join(str(part) for part in loc if part != "body") or "<root>"


def _invalid(error: RequestValidationError) -> str:
    return "; ".join(f"{_where(item['loc'])}: {item['msg']}" for item in error.errors())


# What a browser may see: names, never secrets or the refs that point at them.
def profile_view(settings: Settings) -> dict[str, Any]:
    return {
        "tenant": settings.tenant,
        "source": {"provider": settings.source.provider, "org_url": str(settings.source.org_url),
                   "org": settings.source.org},
        "target": {"provider": settings.target.provider, "org": settings.target.org,
                   "sandbox_org": settings.target.sandbox_org},
        "roles": settings.control.roles.model_dump(mode="json"),
    }  # fmt: skip


def _views(views: Sequence[DecisionView]) -> list[dict[str, Any]]:
    return [{**v.decision.model_dump(mode="json"), "title": v.title,
             "option_texts": v.option_texts} for v in views]  # fmt: skip


# The names and texts shown next to the platform's data (ADR-079): the pack's catalog, each
# target skill's title and level, and which role answers which request.
def catalog_view(catalog: Catalog | None, skills: Mapping[str, Skill]) -> dict[str, Any]:
    entities = {}
    for entity, skill in sorted(skills.items()):
        operations = skill.front_matter.operations
        title = next((line[2:].strip() for line in skill.body.splitlines()
                      if line.startswith("# ")), entity)  # fmt: skip
        entities[entity] = {"title": title, "level": operations.level if operations else None,
                            "provider": skill.front_matter.provider}  # fmt: skip
    data = catalog.model_dump(mode="json") if catalog else {}
    return {**data, "entities": entities, "roles": dict(REQUEST_ROLES)}


def _scope(view: ScopeView) -> dict[str, Any]:
    return {"open": view.open, "items": _dump(view.items), "left_out": _dump(view.left_out)}


def new_run_id(now: datetime) -> str:
    return f"run_{now.astimezone(UTC):%m%d%H%M%S}"


# Doc 10, Phase 15 brought forward for a browser (ADR-079): each route calls the run operations
# the CLI calls. It listens on the loopback address only; there is no sign-in yet. FastAPI serves
# the OpenAPI description at /openapi.json, Swagger at /docs and ReDoc at /redoc.
def build_app(settings: Settings, runs: Runs, origins: Sequence[str] = ()) -> FastAPI:
    app = FastAPI(
        title="Odyssey run API",
        version="1",
        summary="Drive a migration run from a browser: start, decide, choose scope, approve, "
        "execute, roll back.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["content-type"],
    )

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        return _error(400, f"invalid request: {_invalid(error)}")

    @app.exception_handler(UrmpError)
    async def refused_by_rule(_: Request, error: UrmpError) -> JSONResponse:
        return _error(400, str(error))

    @app.exception_handler(WorkflowUpdateFailedError)
    async def refused(_: Request, error: WorkflowUpdateFailedError) -> JSONResponse:
        cause = error.cause
        text = cause.message if isinstance(cause, ApplicationError) else str(cause)
        return _error(409, f"refused: {text}")

    @app.exception_handler(WorkflowFailureError)
    async def failed(_: Request, error: WorkflowFailureError) -> JSONResponse:
        return _error(409, f"the workflow failed: {error.cause}")

    @app.exception_handler(RPCError)
    async def temporal(request: Request, error: RPCError) -> JSONResponse:
        if error.status == RPCStatusCode.NOT_FOUND:
            return _error(404, "no such run or execution")
        logger.warning("temporal call failed path=%s status=%s", request.url.path, error.status)
        return _error(502, "the workflow service did not answer")

    @app.get("/api/profile", tags=["setup"], summary="Source, target and roles of this profile")
    async def profile() -> JSONResponse:
        return _ok(profile_view(settings))

    @app.get(
        "/api/catalog",
        tags=["setup"],
        summary="Names of levels, classes, entities and decision options",
    )
    async def catalog() -> JSONResponse:
        return _ok(catalog_view(runs.catalog, runs.skills))

    @app.post(
        "/api/runs", tags=["runs"], status_code=202, summary="Start a discovery and planning run"
    )
    async def start(body: StartRun) -> JSONResponse:
        started = body.run_id or new_run_id(datetime.now(UTC))
        handle = await runs.start(started, body.by)
        return _ok({"run_id": started, "workflow_id": handle.id}, 202)

    @app.get("/api/runs/{run_id}", tags=["runs"], summary="Status, progress and story of a run")
    async def state(run_id: str) -> JSONResponse:
        found = await runs.state(run_id)
        return _ok({"status": found.status, "progress": _dump(found.progress),
                    "story": list(found.story), "result": _dump(found.result)})  # fmt: skip

    @app.get(
        "/api/runs/{run_id}/decisions",
        tags=["decisions"],
        summary="Open decisions, with what each option does",
    )
    async def decisions(run_id: str) -> JSONResponse:
        return _ok(_views(await runs.explained(await runs.pending(run_id), run_id)))

    @app.post(
        "/api/runs/{run_id}/decisions/{decision_id}",
        tags=["decisions"],
        summary="Answer one decision",
    )
    async def decide(run_id: str, decision_id: str, body: Decide) -> JSONResponse:
        answer = AnswerDecision.model_validate({
            "decision_id": decision_id, "choice": body.choice, "by": body.by, "reason": body.reason,
        })  # fmt: skip
        return _ok(await runs.decide(run_id, answer, body.rollback))

    @app.get(
        "/api/runs/{run_id}/checklist",
        tags=["decisions"],
        summary="Checklist items for the operator",
    )
    async def checklist(run_id: str) -> JSONResponse:
        return _ok(await runs.checklist(run_id))

    @app.get(
        "/api/runs/{run_id}/scope", tags=["scope"], summary="What can move, and what is left out"
    )
    async def scope(run_id: str) -> JSONResponse:
        return _ok(_scope(await runs.scope(run_id)))

    @app.put(
        "/api/runs/{run_id}/scope",
        tags=["scope"],
        summary="Choose what stays behind (operator only)",
    )
    async def choose_scope(run_id: str, body: ChooseScope) -> JSONResponse:
        left_out = [(o.entity, o.key) for o in body.left_out]
        chosen = await runs.choose_scope(run_id, left_out, body.by, body.reason, datetime.now(UTC))
        return _ok(_scope(chosen))

    @app.get(
        "/api/runs/{run_id}/plan", tags=["plan"], summary="The sealed plan waiting for approval"
    )
    async def plan(run_id: str) -> JSONResponse:
        return _ok({"pending": _dump(await runs.plan(run_id))})

    @app.get(
        "/api/runs/{run_id}/operations", tags=["plan"], summary="Every planned write, by level"
    )
    async def operations(run_id: str) -> JSONResponse:
        return _ok([asdict(v) for v in await runs.operations(run_id)])

    @app.post(
        "/api/runs/{run_id}/plan/approve",
        tags=["plan"],
        summary="Approve or send back the plan (approver)",
    )
    async def approve(run_id: str, body: Approve) -> JSONResponse:
        update = ApprovePlan.model_validate({
            "manifest_hash": body.manifest_hash, "approver": body.by, "choice": body.choice,
            "reason": body.reason, "acknowledged": body.acknowledged,
        })  # fmt: skip
        return _ok(await runs.approve_plan(run_id, update))

    @app.post(
        "/api/runs/{run_id}/execute",
        tags=["execution"],
        status_code=202,
        summary="Start the approved writes",
    )
    async def execute(run_id: str, body: Execute) -> JSONResponse:
        workflow_id, manifest_hash = await runs.execute(
            run_id, body.by, body.entities, body.targets
        )
        return _ok({"workflow_id": workflow_id, "manifest_hash": manifest_hash}, 202)

    @app.get(
        "/api/runs/{run_id}/execution",
        tags=["execution"],
        summary="Status of the execution or its rollback",
    )
    async def execution(run_id: str, rollback: bool = False) -> JSONResponse:
        found = await runs.execution(run_id, rollback)
        waiting = await runs.explained(found.waiting, run_id)
        return _ok({"status": found.status, "story": list(found.story),
                    "waiting": _views(waiting)})  # fmt: skip

    @app.post(
        "/api/runs/{run_id}/rollback",
        tags=["execution"],
        status_code=202,
        summary="Undo created objects, from a level up",
    )
    async def roll_back(run_id: str, body: RollBack) -> JSONResponse:
        handle = await runs.roll_back(run_id, body.by, body.from_level, body.reason)
        return _ok({"workflow_id": handle.id}, 202)

    return app
