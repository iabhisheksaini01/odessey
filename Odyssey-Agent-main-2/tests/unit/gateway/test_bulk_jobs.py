import gzip
import json
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from ado_replay import SERVICE, AdoReplay, ado_client, fixture
from gateway_fakes import HASH, NOW, SCOPES, caller, gateway, token, worker
from urmp_contracts.base import ContractModel
from urmp_contracts.bulk import BulkJob
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import Role, ToolErrorCode, WouldAction
from urmp_contracts.errors import ConfigError
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.ado import ProjectArgs, Repositories
from urmp_gateway.jobs import ABANDONED, MAX_ATTEMPTS, InMemoryBulkJobStore, NewJob, job_id
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec
from urmp_gateway.runner import BULK_RUNNER, JobRunner
from urmp_gateway.toolboxes.ado import ADO_TOOLS
from urmp_gateway.toolboxes.ado.git import list_repos, project_scope
from urmp_gateway.toolboxes.bulk import BULK_TOOLS, snapshot_tools

pytestmark = pytest.mark.unit

# Bulk snapshot tools and their job runner (doc 10, 7.1; ADR-044): a bulk caller starts a job
# under the approved manifest, the runner pages the provider with the source read tool and
# writes every item to the artifact store, and the caller reads the job with the find tool.
SNAPSHOT, FIND = "bulk.code.repos.snapshot", "bulk.code.repos.find"
PAYMENTS = ProjectArgs(project="Payments")
OPERATION = make_operation_id(run_id="run_0007", target_entity="ado:Payments", action="snapshot")
APPROVED = {HASH: {OPERATION: ApprovedOperation(args_digest(PAYMENTS))}}
SPECS = (*ADO_TOOLS, *BULK_TOOLS)
REGISTRY = ToolRegistry.from_specs(SPECS)
REPOS_PATH = "/Payments/_apis/git/repositories"
BUCKET = "contoso-poc-artifacts"


def bulk(**overrides: Any) -> str:
    base = {"role": "bulk", "principal": "worker:discovery", "operation_id": OPERATION}
    return token(worker(**{**base, **overrides}))


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class Rig:
    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.clock = Clock()
        self.jobs = InMemoryBulkJobStore(self.clock)
        self.ledger = InMemoryLedger()
        self.artifacts = InMemoryArtifactStore(BUCKET)
        self.replay = AdoReplay(routes or {REPOS_PATH: "list_repos"})
        client = ado_client(self.replay, self.clock)
        self.gateway = gateway(
            approved=APPROVED, specs=SPECS, jobs=self.jobs, clients={"ado": client}
        )
        self.runner = JobRunner(
            registry=REGISTRY,
            jobs=self.jobs,
            shaper=ResponseShaper(self.artifacts),
            scopes=SCOPES,
            ledger=self.ledger,
            clock=self.clock,
            clients={"ado": client},
        )

    async def call(self, tool: str, caller_token: str, **args: Any) -> Any:
        return await self.gateway.handle_tool_call(
            caller_token, tool, args or {"project": "Payments"}
        )

    async def start(self) -> BulkJob:
        result = await self.call(SNAPSHOT, bulk())
        assert result.status == "ok", result.error
        return BulkJob.model_validate(result.data.model_dump())

    async def find(self, run_id: str = "run_0007") -> Any:
        return await self.call(FIND, token(SERVICE.model_copy(update={"run_id": run_id})))

    async def job(self) -> BulkJob:
        found = await self.jobs.find("contoso-poc", "run_0007", SNAPSHOT, args_digest(PAYMENTS))
        assert found is not None
        return found

    def rows(self, job: BulkJob) -> list[dict[str, Any]]:
        assert job.artifact is not None
        body = gzip.decompress(self.artifacts.objects[job.artifact.key])
        return [json.loads(line) for line in body.splitlines()]


def new_job(project: str = "Payments", **changes: Any) -> NewJob:
    args = ProjectArgs(project=project)
    base: dict[str, Any] = {
        "tenant": "contoso-poc",
        "run_id": "run_0007",
        "tool": SNAPSHOT,
        "args": args.model_dump(mode="json"),
        "args_sha256": args_digest(args),
        "manifest_hash": HASH,
        "operation_id": OPERATION,
    }
    return NewJob(**{**base, **changes})


class TestRegistration:
    def test_each_family_has_a_bulk_snapshot_and_a_read_find(self) -> None:
        snapshot, find = REGISTRY.get(SNAPSHOT), REGISTRY.get(FIND)
        assert snapshot is not None
        assert find is not None
        assert (snapshot.role, snapshot.bulk_source, snapshot.read_back) == (
            Role.BULK, "ado.git.list_repos", FIND,
        )  # fmt: skip
        assert find.role is Role.READ
        assert snapshot.input_model is find.input_model is ProjectArgs

    def test_a_bulk_tool_needs_a_bulk_source(self) -> None:
        snapshot = REGISTRY.get(SNAPSHOT)
        assert snapshot is not None
        orphan = ToolSpec(**{**_fields(snapshot), "bulk_source": None})
        with pytest.raises(ConfigError, match="bulk_source"):
            ToolRegistry.from_specs((*ADO_TOOLS, orphan, *BULK_TOOLS[1:]))

    def test_the_bulk_source_must_list_items_from_the_same_arguments(self) -> None:
        get_type = REGISTRY.get("ado.policy.get_type")
        assert get_type is not None
        with pytest.raises(ConfigError, match=r"same input model|list of items"):
            ToolRegistry.from_specs((*ADO_TOOLS, *snapshot_tools("policy.types", get_type)))

    def test_the_bulk_source_must_be_a_read_tool(self) -> None:
        snapshot, find = snapshot_tools("code.repos", list_repos)
        bad = ToolSpec(**{**_fields(snapshot), "bulk_source": FIND})
        with pytest.raises(ConfigError, match="list of items"):
            ToolRegistry.from_specs((*ADO_TOOLS, bad, find))


def _fields(spec: ToolSpec) -> dict[str, Any]:
    return {name: getattr(spec, name) for name in ToolSpec.__slots__}


class TestStart:
    async def test_a_bulk_caller_under_the_manifest_queues_a_job(self) -> None:
        rig = Rig()
        job = await rig.start()
        assert job.state == "queued"
        assert job.job_id == job_id("contoso-poc", "run_0007", SNAPSHOT, args_digest(PAYMENTS))
        assert rig.replay.requests == []

    async def test_starting_again_returns_the_same_job(self) -> None:
        rig = Rig()
        first = await rig.start()
        assert await rig.start() == first
        assert len(rig.jobs.rows) == 1

    async def test_the_dry_run_plans_a_create_then_nothing(self) -> None:
        rig = Rig()
        dry = bulk(manifest_hash=None, operation_id=None, dry_run=True)
        plan = await rig.call(SNAPSHOT, dry)
        assert plan.data.would is WouldAction.CREATE
        assert plan.data.request_preview.path == f"/bulk/{SNAPSHOT}"
        await rig.start()
        assert (await rig.call(SNAPSHOT, dry)).data.would is WouldAction.NOOP
        assert len(rig.jobs.rows) == 1

    @pytest.mark.parametrize(
        "caller_token",
        [
            pytest.param(lambda: token(SERVICE), id="service"),
            pytest.param(lambda: token(caller()), id="agent"),
            pytest.param(lambda: token(worker(principal="worker:discovery")), id="execute-role"),
        ],
    )
    async def test_only_the_bulk_role_may_start_a_job(self, caller_token: Any) -> None:
        rig = Rig()
        result = await rig.call(SNAPSHOT, caller_token())
        assert result.error.code is ToolErrorCode.AUTHZ_DENIED
        assert rig.jobs.rows == {}

    async def test_a_job_outside_the_manifest_is_refused(self) -> None:
        rig = Rig()
        other = make_operation_id(run_id="run_0007", target_entity="ado:x", action="snapshot")
        result = await rig.call(SNAPSHOT, bulk(operation_id=other))
        assert result.error.code is ToolErrorCode.AUTHZ_DENIED
        assert rig.jobs.rows == {}

    async def test_arguments_other_than_the_approved_ones_are_refused(self) -> None:
        rig = Rig()
        result = await rig.call(SNAPSHOT, bulk(), project="Checkout")
        assert result.error.code is ToolErrorCode.AUTHZ_DENIED
        assert rig.jobs.rows == {}

    async def test_a_denied_project_is_refused(self) -> None:
        rig = Rig()
        denied = ProjectArgs(project="test1")
        approved = {HASH: {OPERATION: ApprovedOperation(args_digest(denied))}}
        rig.gateway = gateway(approved=approved, specs=SPECS, jobs=rig.jobs)
        result = await rig.call(SNAPSHOT, bulk(), project="test1")
        assert result.error.code is ToolErrorCode.SCOPE_DENIED


class TestFind:
    async def test_nothing_is_found_before_the_job_starts(self) -> None:
        result = await Rig().find()
        assert result.error.code is ToolErrorCode.NOT_FOUND

    async def test_the_run_finds_its_job(self) -> None:
        rig = Rig()
        job = await rig.start()
        assert (await rig.find()).data == job

    async def test_another_run_does_not_see_the_job(self) -> None:
        rig = Rig()
        await rig.start()
        assert (await rig.find("run_0008")).error.code is ToolErrorCode.NOT_FOUND


class TestRunner:
    async def test_the_runner_writes_every_item_and_the_job_succeeds(self) -> None:
        rig = Rig()
        await rig.start()
        assert await rig.runner.run_once()
        job = await rig.job()
        assert job.state == "succeeded"
        assert job.artifact is not None
        listed = await _listed()
        assert job.artifact.records == len(listed.items)
        assert rig.rows(job) == listed.model_dump(mode="json", by_alias=True)["items"]

    async def test_the_find_tool_shows_the_artifact(self) -> None:
        rig = Rig()
        await rig.start()
        await rig.runner.run_once()
        found = (await rig.find()).data
        assert found.state == "succeeded"
        assert found.artifact.key.startswith(f"run_0007/{SNAPSHOT}/")

    async def test_each_attempt_is_one_ledger_row(self) -> None:
        rig = Rig()
        await rig.start()
        await rig.runner.run_once()
        (row,) = [r for r in rig.ledger.rows() if r.entry.principal == BULK_RUNNER]
        entry = row.entry
        assert (entry.tool, entry.role, entry.outcome) == (SNAPSHOT, "bulk", "ok")
        assert (entry.manifest_hash, entry.operation_id) == (HASH, OPERATION)
        assert entry.artifact_ref is not None
        assert entry.artifact_ref.startswith(f"s3://{BUCKET}/")

    async def test_nothing_to_claim_returns_false(self) -> None:
        rig = Rig()
        assert not await rig.runner.run_once()
        await rig.start()
        await rig.runner.run_once()
        assert not await rig.runner.run_once()

    async def test_a_retryable_failure_queues_the_job_again_until_the_last_attempt(self) -> None:
        rig = Rig({REPOS_PATH: httpx.Response(503)})
        await rig.start()
        for _ in range(MAX_ATTEMPTS - 1):
            await rig.runner.run_once()
            assert (await rig.job()).state == "queued"
        await rig.runner.run_once()
        job = await rig.job()
        assert job.state == "failed"
        assert job.error is not None
        assert job.error.code is ToolErrorCode.PROVIDER_5XX
        assert len(rig.replay.requests) == MAX_ATTEMPTS

    async def test_a_final_failure_fails_the_job_at_once(self) -> None:
        rig = Rig({REPOS_PATH: httpx.Response(404, json={"message": "no project"})})
        await rig.start()
        await rig.runner.run_once()
        job = await rig.job()
        assert job.state == "failed"
        assert job.error is not None
        assert job.error.code is ToolErrorCode.NOT_FOUND
        assert [r.entry.outcome for r in rig.ledger.rows() if r.entry.principal == BULK_RUNNER] == [
            "error:NOT_FOUND"
        ]

    async def test_the_runner_checks_the_scope_again(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job("test1"))
        await rig.runner.run_once()
        job = await rig.jobs.find("contoso-poc", "run_0007", SNAPSHOT, new_job("test1").args_sha256)
        assert job is not None
        assert job.error is not None
        assert job.error.code is ToolErrorCode.SCOPE_DENIED
        assert rig.replay.requests == []

    async def test_the_runner_refuses_arguments_that_differ_from_their_hash(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job(args={"project": "Checkout"}))
        await rig.runner.run_once()
        job = await rig.job()
        assert job.error is not None
        assert job.error.code is ToolErrorCode.AUTHZ_DENIED
        assert rig.replay.requests == []


class TestLeases:
    async def test_a_running_job_is_not_claimed_twice(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job())
        assert await rig.jobs.claim(frozenset({SNAPSHOT}), timedelta(minutes=1)) is not None
        assert await rig.jobs.claim(frozenset({SNAPSHOT}), timedelta(minutes=1)) is None

    async def test_an_expired_lease_is_claimed_again_and_the_old_attempt_changes_nothing(
        self,
    ) -> None:
        rig = Rig()
        await rig.jobs.start(new_job())
        lease = timedelta(minutes=1)
        first = await rig.jobs.claim(frozenset({SNAPSHOT}), lease)
        rig.clock.now += lease
        second = await rig.jobs.claim(frozenset({SNAPSHOT}), lease)
        assert first is not None
        assert second is not None
        assert second.attempt == first.attempt + 1
        assert not await rig.jobs.heartbeat(first, lease)
        assert not await rig.jobs.fail(first, ABANDONED, retry=False)
        assert (await rig.job()).state == "running"

    async def test_a_heartbeat_keeps_the_lease(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job())
        lease = timedelta(minutes=1)
        claimed = await rig.jobs.claim(frozenset({SNAPSHOT}), lease)
        assert claimed is not None
        rig.clock.now += lease / 2
        assert await rig.jobs.heartbeat(claimed, lease)
        rig.clock.now += lease * 3 / 4
        assert await rig.jobs.claim(frozenset({SNAPSHOT}), lease) is None

    async def test_a_job_abandoned_on_its_last_attempt_fails(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job())
        lease = timedelta(minutes=1)
        for _ in range(MAX_ATTEMPTS):
            rig.clock.now += lease
            assert await rig.jobs.claim(frozenset({SNAPSHOT}), lease) is not None
        rig.clock.now += lease
        assert await rig.jobs.claim(frozenset({SNAPSHOT}), lease) is None
        job = await rig.job()
        assert (job.state, job.error) == ("failed", ABANDONED)

    async def test_the_runner_claims_only_its_tools(self) -> None:
        rig = Rig()
        await rig.jobs.start(new_job(tool="bulk.other.snapshot"))
        assert not await rig.runner.run_once()


async def _listed() -> Repositories:
    ctx = ToolContext(
        caller=SERVICE,
        tool="ado.git.list_repos",
        endpoint_class="ado.rest.read",
        clients={"ado": ado_client(AdoReplay({REPOS_PATH: "list_repos"}))},
    )
    listed: ContractModel = await list_repos.fn(ctx, PAYMENTS)
    assert isinstance(listed, Repositories)
    return listed


def test_the_fixture_lists_several_repositories() -> None:
    assert len(fixture("list_repos")["body"]["value"]) > 1


def test_the_snapshot_key_is_the_scope_of_the_source() -> None:
    snapshot = REGISTRY.get(SNAPSHOT)
    assert snapshot is not None
    assert snapshot.natural_key is not None
    assert snapshot.natural_key(PAYMENTS) == ("Payments",)
    assert snapshot.scope(PAYMENTS) == project_scope(PAYMENTS)
    assert snapshot.domain is Domain.CODE
