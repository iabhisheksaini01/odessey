import gzip
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest
from ado_replay import SERVICE
from gateway_fakes import HASH, NOW, SCOPES, gateway, token, worker
from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.bulk import BulkJob, job_status_tool
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import ItemList, Role, ToolErrorCode, WouldAction, WouldResult
from urmp_contracts.errors import ConfigError
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.ado import ProjectArgs
from urmp_gateway.errors import GatewayError
from urmp_gateway.jobs import JOB_LEASE, InMemoryBulkJobStore, JobProgress, LeaseLostError
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec
from urmp_gateway.runner import JobRunner
from urmp_gateway.toolboxes.ado.git import project_scope
from urmp_gateway.toolboxes.bulk import action_tools
from urmp_gateway.toolboxes.bulk import snapshot_tools as _snapshot_tools

pytestmark = pytest.mark.unit

# Action jobs (doc 10, 12.3; ADR-070): a bulk tool whose job does work and returns result rows,
# with a checkpoint a later attempt resumes from. Its read status tool has the same arguments.
START = "bulk.demo.count"
STATUS = "bulk.demo.count_status"
PAYMENTS = ProjectArgs(project="Payments")
OPERATION = make_operation_id(run_id="run_0007", target_entity="ado:Payments", action="count")
APPROVED = {HASH: {OPERATION: ApprovedOperation(args_digest(PAYMENTS))}}
BUCKET = "contoso-poc-artifacts"


class Counted(ContractModel):
    project: str
    step: int


class CountedList(ItemList[Counted]):
    pass


@dataclass
class Script:
    fail_first: bool = False
    seen: list[dict[str, JsonValue]] = field(default_factory=list)
    queued: list[datetime] = field(default_factory=list)
    part: list[dict[str, JsonValue]] | None = None
    progress: list[JobProgress] = field(default_factory=list)

    async def job(self, ctx: ToolContext, args: ContractModel, progress: JobProgress) -> Any:
        assert isinstance(args, ProjectArgs)
        self.seen.append(dict(progress.saved))
        self.queued.append(progress.queued_at)
        self.progress.append(progress)
        step = int(str(progress.saved.get("step", 0))) + 1
        await progress.save({"step": step})
        if self.fail_first and step == 1:
            raise GatewayError(ToolErrorCode.PROVIDER_5XX, "the provider answered 502")
        if self.part is not None:
            ref = await progress.attach("log", self.part)
            await progress.save({"log": ref.key})
        return CountedList(items=(Counted(project=args.project, step=step),))


async def plan(ctx: ToolContext, args: ProjectArgs) -> WouldResult:
    return WouldResult(tool=START, would=WouldAction.CREATE)


def tools(script: Script) -> tuple[ToolSpec, ToolSpec]:
    return action_tools(
        name=START,
        description="Counts a project's things in a job.",
        domain=Domain.CODE,
        input_model=ProjectArgs,
        output_model=CountedList,
        endpoint_class="ado.rest.read",
        scope=project_scope,
        job=script.job,
        dry_run=plan,
    )


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Rig:
    def __init__(self, script: Script | None = None) -> None:
        self.script = script or Script()
        self.clock = Clock()
        self.jobs = InMemoryBulkJobStore(self.clock)
        self.ledger = InMemoryLedger()
        self.artifacts = InMemoryArtifactStore(BUCKET)
        specs = tools(self.script)
        self.gateway = gateway(approved=APPROVED, specs=specs, jobs=self.jobs,
                               artifacts=self.artifacts)  # fmt: skip
        self.runner = JobRunner(
            registry=ToolRegistry.from_specs(specs),
            jobs=self.jobs,
            shaper=ResponseShaper(self.artifacts),
            scopes=SCOPES,
            ledger=self.ledger,
            clock=self.clock,
        )

    async def start(self) -> BulkJob:
        caller = worker(role="bulk", principal="worker:execute", operation_id=OPERATION)
        result = await self.gateway.handle_tool_call(token(caller), START, {"project": "Payments"})
        assert result.status == "ok", result.error
        assert result.data is not None
        return BulkJob.model_validate(result.data.model_dump())

    async def status(self) -> BulkJob:
        result = await self.gateway.handle_tool_call(token(SERVICE), STATUS,
                                                     {"project": "Payments"})  # fmt: skip
        assert result.status == "ok", result.error
        assert result.data is not None
        return BulkJob.model_validate(result.data.model_dump())

    def rows(self, key: str) -> list[dict[str, Any]]:
        body = gzip.decompress(self.artifacts.objects[key])
        return [json.loads(line) for line in body.splitlines()]


class TestRegistration:
    def test_an_action_has_a_bulk_start_and_a_read_status_with_its_arguments(self) -> None:
        start, status = tools(Script())
        assert (start.name, status.name) == (START, STATUS)
        assert (start.role, status.role) == (Role.BULK, Role.READ)
        assert start.read_back == STATUS == job_status_tool(START)
        assert start.input_model is status.input_model is ProjectArgs
        assert start.bulk_job is not None
        assert start.bulk_source is None

    def test_a_snapshot_status_is_its_find_tool(self) -> None:
        assert job_status_tool("bulk.code.repos.snapshot") == "bulk.code.repos.find"

    def test_a_bulk_tool_names_a_source_or_a_job_not_both(self) -> None:
        start, status = tools(Script())
        source = ToolSpec(**{**_fields(start), "bulk_source": "ado.git.list_repos"})
        with pytest.raises(ConfigError, match="bulk_source or a bulk_job"):
            ToolRegistry.from_specs((source, status))

    def test_a_job_belongs_to_a_bulk_tool(self) -> None:
        start, status = tools(Script())
        read = ToolSpec(**{**_fields(status), "bulk_job": start.bulk_job})
        with pytest.raises(ConfigError, match="bulk_source or a bulk_job"):
            ToolRegistry.from_specs((start, read))


def _fields(spec: ToolSpec) -> dict[str, Any]:
    return {name: getattr(spec, name) for name in ToolSpec.__slots__}


class TestRunner:
    async def test_the_runner_runs_the_job_and_stores_its_rows(self) -> None:
        rig = Rig()
        assert (await rig.start()).state == "queued"
        assert await rig.runner.run_once()
        job = await rig.status()
        assert job.state == "succeeded"
        assert job.artifact is not None
        assert rig.rows(job.artifact.key) == [{"project": "Payments", "step": 1}]

    async def test_the_job_knows_when_it_was_queued(self) -> None:
        rig = Rig()
        await rig.start()
        rig.clock.now += timedelta(minutes=3)
        await rig.runner.run_once()
        assert rig.script.queued == [NOW]

    async def test_a_checkpoint_survives_a_retried_attempt(self) -> None:
        rig = Rig(Script(fail_first=True))
        await rig.start()
        await rig.runner.run_once()
        assert (await rig.status()).state == "queued"
        await rig.runner.run_once()
        job = await rig.status()
        assert rig.script.seen == [{}, {"step": 1}]
        assert job.artifact is not None
        assert rig.rows(job.artifact.key) == [{"project": "Payments", "step": 2}]

    async def test_an_attached_part_is_its_own_artifact(self) -> None:
        rig = Rig(Script(part=[{"line": "migration queued"}, {"line": "migration done"}]))
        await rig.start()
        await rig.runner.run_once()
        log = rig.script.progress[0].saved["log"]
        assert isinstance(log, str)
        assert log.startswith(f"run_0007/{START}/log/")
        assert [r["line"] for r in rig.rows(log)] == ["migration queued", "migration done"]

    async def test_an_attempt_that_lost_its_lease_saves_nothing(self) -> None:
        rig = Rig()
        await rig.start()
        first = await rig.jobs.claim(frozenset({START}), JOB_LEASE)
        assert first is not None
        rig.clock.now += JOB_LEASE
        second = await rig.jobs.claim(frozenset({START}), JOB_LEASE)
        assert second is not None
        stale = JobProgress(first, rig.jobs, rig.runner.attach_for(first))
        with pytest.raises(LeaseLostError):
            await stale.save({"step": 9})
        assert second.progress == {}
        fresh = JobProgress(second, rig.jobs, rig.runner.attach_for(second))
        await fresh.save({"step": 1})
        third_view = rig.jobs.rows[second.job_id].progress
        assert third_view == {"step": 1}


def test_a_snapshot_family_still_has_no_job() -> None:
    from urmp_gateway.toolboxes.ado.git import list_repos

    snapshot, _ = _snapshot_tools("code.repos", list_repos)
    assert snapshot.bulk_job is None
