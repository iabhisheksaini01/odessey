import gzip
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from ado_replay import SERVICE
from gateway_fakes import HASH, NOW, SCOPES, gateway, token, worker
from gei_fake import ADO_ORG, ADO_PAT, GEI_PAT, GITHUB_ORG, GeiGitHub, gei_clients
from urmp_contracts.bulk import BulkJob
from urmp_contracts.envelopes import (
    ToolError,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.github import RepoImport
from urmp_gateway.jobs import InMemoryBulkJobStore
from urmp_gateway.pipeline.authz import ApprovedOperation
from urmp_gateway.pipeline.ledger import InMemoryLedger
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.runner import JobRunner
from urmp_gateway.toolboxes.github.gei import MIGRATE_REPO, gei_tools
from urmp_gateway.toolboxes.github.repo_writes import import_body

pytestmark = pytest.mark.unit

# GitHub Enterprise Importer as a bulk job (doc 10, 12.3; ADR-070): start once, resume or adopt
# rather than start twice, read until the migration ends, keep its log; tokens go where GEI
# wants them and nowhere else.
STATUS = f"{MIGRATE_REPO}_status"
BUCKET = "contoso-poc-artifacts"
OPERATION = make_operation_id(run_id="run_0007", target_entity="payments-api", action="create")


def importing(**changes: Any) -> RepoImport:
    base: dict[str, Any] = {"org": GITHUB_ORG, "repo": "payments-api", "source_org": ADO_ORG,
                            "source_project": "Payments", "source_repository": "payments-api",
                            "source_size_bytes": 4_200_000}  # fmt: skip
    return RepoImport.model_validate({**base, **changes})


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


async def no_sleep(seconds: float) -> None:
    return None


class Rig:
    def __init__(self, args: RepoImport | None = None) -> None:
        self.args = args or importing()
        self.clock = Clock()
        self.fake = GeiGitHub(self.clock)
        self.jobs = InMemoryBulkJobStore(self.clock)
        self.artifacts = InMemoryArtifactStore(BUCKET)
        clients = gei_clients(self.fake, self.clock)
        specs = gei_tools(sleep=no_sleep, poll=1)
        approved = {HASH: {OPERATION: ApprovedOperation(
            args_digest(self.args), request_body_hash(import_body(self.args)))}}  # fmt: skip
        self.gateway = gateway(approved=approved, specs=specs, jobs=self.jobs,
                               artifacts=self.artifacts, clients=clients)  # fmt: skip
        self.runner = JobRunner(registry=ToolRegistry.from_specs(specs), jobs=self.jobs,
                                shaper=ResponseShaper(self.artifacts), scopes=SCOPES,
                                ledger=InMemoryLedger(), clock=self.clock,
                                clients=clients)  # fmt: skip

    def _args(self) -> dict[str, Any]:
        return self.args.model_dump(mode="json")

    async def start(self, **caller: Any) -> Any:
        who = worker(role="bulk", principal="worker:execute", operation_id=OPERATION, **caller)
        return await self.gateway.handle_tool_call(token(who), MIGRATE_REPO, self._args())

    async def started(self, **caller: Any) -> BulkJob:
        result = await self.start(**caller)
        assert result.status == "ok", result.error
        assert result.data is not None
        return BulkJob.model_validate(result.data.model_dump())

    async def status(self) -> BulkJob:
        result = await self.gateway.handle_tool_call(token(SERVICE), STATUS, self._args())
        assert result.status == "ok", result.error
        assert result.data is not None
        return BulkJob.model_validate(result.data.model_dump())

    async def run(self) -> BulkJob:
        await self.started()
        while await self.runner.run_once():
            pass
        return await self.status()

    def rows(self, key: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in
                gzip.decompress(self.artifacts.objects[key]).splitlines()]  # fmt: skip


class TestImport:
    async def test_the_job_starts_a_migration_waits_for_it_and_keeps_its_log(self) -> None:
        rig = Rig()
        job = await rig.run()
        assert job.state == "succeeded", job.error
        assert job.artifact is not None
        (row,) = rig.rows(job.artifact.key)
        assert (row["migration_id"], row["state"], row["repo"]) == ("RM_1", "SUCCEEDED",
                                                                     "payments-api")  # fmt: skip
        assert [r["line"] for r in rig.rows(row["log"]["key"])] == [
            "migration started", "migration done",
        ]  # fmt: skip

    async def test_the_start_names_the_ado_source_and_hands_over_both_tokens(self) -> None:
        rig = Rig()
        await rig.run()
        (start,) = rig.fake.starts
        assert start["sourceRepositoryUrl"] == (
            f"https://dev.azure.com/{ADO_ORG}/Payments/_git/payments-api"
        )
        assert (start["accessToken"], start["githubPat"]) == (ADO_PAT, GEI_PAT)
        assert (start["repositoryName"], start["targetRepoVisibility"]) == ("payments-api",
                                                                            "private")  # fmt: skip
        (source,) = rig.fake.sources
        assert (source["url"], source["type"]) == ("https://dev.azure.com", "AZURE_DEVOPS")

    async def test_the_log_link_is_fetched_without_a_token(self) -> None:
        rig = Rig()
        await rig.run()
        (download,) = rig.fake.downloads
        assert "authorization" not in download.headers

    # Live, the link answers 307 to GitHub's importer storage; the log is read from there.
    async def test_the_log_is_read_through_githubs_redirect_to_its_storage(self) -> None:
        rig = Rig()
        await rig.run()
        (download,) = rig.fake.downloads
        assert download.url.host == "octoshiftstorageprod.blob.core.windows.net"

    async def test_a_name_with_spaces_is_escaped_in_the_source_url(self) -> None:
        rig = Rig(importing(source_project="Payments Team", source_repository="api core",
                            repo="api-core"))  # fmt: skip
        await rig.run()
        assert rig.fake.starts[0]["sourceRepositoryUrl"].endswith(
            "/Payments%20Team/_git/api%20core"
        )


class TestOnce:
    async def test_a_retried_attempt_resumes_its_saved_migration(self) -> None:
        rig = Rig()
        rig.fake.failing_reads = 1
        job = await rig.run()
        assert job.state == "succeeded"
        assert len(rig.fake.starts) == 1

    async def test_a_retried_attempt_reads_its_saved_id_without_a_lookup_by_name(self) -> None:
        rig = Rig()
        rig.fake.failing_reads = 1
        await rig.run()
        assert rig.fake.lookups == 1

    # A migration of the name that succeeded before this job was queued is an earlier one, of a
    # repository deleted since: not this job's.
    async def test_an_earlier_successful_migration_of_the_name_is_not_adopted(self) -> None:
        rig = Rig()
        rig.fake.planted("payments-api", states=["SUCCEEDED"], age=timedelta(days=2))
        job = await rig.run()
        assert job.state == "succeeded"
        assert len(rig.fake.starts) == 1

    async def test_an_attempt_that_stopped_before_saving_adopts_its_migration(self) -> None:
        rig = Rig()
        await rig.started()
        rig.clock.now += timedelta(minutes=1)
        rig.fake.planted("payments-api", states=["IN_PROGRESS", "SUCCEEDED"],
                         age=timedelta(seconds=30))  # fmt: skip
        rig.fake.repos.add("payments-api")
        while await rig.runner.run_once():
            pass
        job = await rig.status()
        assert job.state == "succeeded", job.error
        assert rig.fake.starts == []

    async def test_a_migration_from_before_the_job_is_not_adopted(self) -> None:
        rig = Rig()
        rig.fake.planted("payments-api", states=["FAILED"], age=timedelta(days=2))
        job = await rig.run()
        assert job.state == "succeeded"
        assert len(rig.fake.starts) == 1

    async def test_an_existing_target_repository_is_left_alone(self) -> None:
        rig = Rig()
        rig.fake.repos.add("payments-api")
        job = await rig.run()
        assert job.error is not None
        assert job.error.code is ToolErrorCode.PRECONDITION_FAILED
        assert rig.fake.starts == []


class TestFailure:
    async def test_a_failed_migration_fails_the_job_and_keeps_why_in_the_log(self) -> None:
        rig = Rig()
        rig.fake.states = ["QUEUED", "FAILED"]
        rig.fake.failure_reason = "Git source migration failed for some-internal-reason"
        job = await rig.run()
        assert job.state == "failed"
        assert job.error is not None
        assert job.error.code is ToolErrorCode.PROVIDER_REJECTED
        assert "RM_1" in job.error.message
        assert "ended FAILED" in job.error.message
        assert "internal-reason" not in job.error.message
        key = job.error.message.rsplit("log ", 1)[1]
        assert rig.rows(key)[0] == {"failure_reason": rig.fake.failure_reason}

    async def test_graphql_errors_keep_only_their_type(self) -> None:
        rig = Rig()
        rig.fake.graphql_errors["startRepositoryMigration"] = [
            {"type": "FORBIDDEN", "message": "token of someone@example.invalid lacks a scope"}
        ]
        job = await rig.run()
        assert job.error is not None
        assert "FORBIDDEN" in job.error.message
        assert "example.invalid" not in job.error.message

    async def test_a_log_link_off_githubs_hosts_is_noted_not_fetched(self) -> None:
        rig = Rig()
        rig.fake.log_host = "logs.example.invalid"
        job = await rig.run()
        assert job.state == "succeeded"
        assert job.artifact is not None
        (row,) = rig.rows(job.artifact.key)
        assert "log_unavailable" in rig.rows(row["log"]["key"])[0]
        assert rig.fake.downloads == []

    async def test_a_redirect_off_githubs_hosts_is_noted_not_followed(self) -> None:
        rig = Rig()
        rig.fake.storage_host = "logs.example.invalid"
        job = await rig.run()
        assert job.state == "succeeded"
        assert job.artifact is not None
        (row,) = rig.rows(job.artifact.key)
        assert "log_unavailable" in rig.rows(row["log"]["key"])[0]
        assert rig.fake.downloads == []

    async def test_a_redirect_loop_is_noted_not_followed_forever(self) -> None:
        rig = Rig()
        rig.fake.storage_host = rig.fake.log_host
        job = await rig.run()
        assert job.state == "succeeded"
        assert job.artifact is not None
        (row,) = rig.rows(job.artifact.key)
        assert "redirect" in rig.rows(row["log"]["key"])[0]["log_unavailable"]
        hops = [path for path, _ in rig.fake.auth_seen if "/migration-logs/" in path]
        assert len(hops) == 4

    async def test_a_source_outside_the_gateways_ado_org_is_refused(self) -> None:
        rig = Rig(importing(source_org="someone-else"))
        job = await rig.run()
        assert job.error is not None
        assert job.error.code is ToolErrorCode.AUTHZ_DENIED
        assert rig.fake.starts == []


class TestRerun:
    async def test_starting_a_failed_job_again_returns_it_failed(self) -> None:
        rig = Rig()
        rig.fake.states = ["FAILED"]
        await rig.run()
        assert (await rig.started()).state == "failed"

    async def test_a_humans_rerun_requeues_it_and_starts_a_new_migration(self) -> None:
        rig = Rig()
        rig.fake.states = ["FAILED"]
        await rig.run()
        rig.fake.states = ["QUEUED", "SUCCEEDED"]
        rig.fake.repos.discard("payments-api")
        rig.clock.now += timedelta(minutes=5)
        assert (await rig.started(rerun_failed=True)).state == "queued"
        while await rig.runner.run_once():
            pass
        job = await rig.status()
        assert job.state == "succeeded", job.error
        assert [s["repositoryName"] for s in rig.fake.starts] == ["payments-api"] * 2

    # A failed import can leave its repository behind (ADR-078). This job's start found the name
    # free, so the leftover is the failed import's: the rerun deletes it and imports again.
    async def test_a_humans_rerun_deletes_what_the_failed_import_left_and_imports_again(
        self,
    ) -> None:
        rig = Rig()
        rig.fake.states = ["FAILED"]
        await rig.run()
        assert "payments-api" in rig.fake.repos
        rig.fake.states = ["QUEUED", "SUCCEEDED"]
        rig.clock.now += timedelta(minutes=5)
        await rig.started(rerun_failed=True)
        while await rig.runner.run_once():
            pass
        job = await rig.status()
        assert job.state == "succeeded", job.error
        assert rig.fake.deleted == ["payments-api"]
        assert [s["repositoryName"] for s in rig.fake.starts] == ["payments-api"] * 2

    # The migration succeeded and a later step failed: a retry reads the same migration again
    # rather than import a repository that now exists.
    async def test_a_humans_rerun_after_a_successful_migration_keeps_it(self) -> None:
        rig = Rig()
        await rig.started()
        claimed = await rig.jobs.claim(frozenset({MIGRATE_REPO}), timedelta(minutes=5))
        assert claimed is not None
        done = rig.fake.planted("payments-api", states=["SUCCEEDED"], age=timedelta(minutes=1))
        rig.fake.repos.add("payments-api")
        await rig.jobs.checkpoint(claimed, {"migration_id": done.id})
        why = ToolError(code=ToolErrorCode.PROVIDER_REJECTED, message="the log was not read")
        await rig.jobs.fail(claimed, why, retry=False)
        rig.clock.now += timedelta(minutes=5)
        assert (await rig.started(rerun_failed=True)).state == "queued"
        while await rig.runner.run_once():
            pass
        job = await rig.status()
        assert job.state == "succeeded", job.error
        assert rig.fake.starts == []


class TestDryRun:
    async def test_the_dry_run_is_the_importers_preflight(self) -> None:
        rig = Rig()
        dry = worker(role="bulk", principal="worker:plan", manifest_hash=None,
                     operation_id=None, dry_run=True)  # fmt: skip
        result = await rig.gateway.handle_tool_call(token(dry), MIGRATE_REPO, rig._args())
        plan = WouldResult.model_validate(result.data.model_dump() if result.data else None)
        assert plan.would is WouldAction.CREATE
        assert plan.request_preview is not None
        assert plan.request_preview.body_hash == request_body_hash(import_body(rig.args))
        rig.fake.repos.add("payments-api")
        result = await rig.gateway.handle_tool_call(token(dry), MIGRATE_REPO, rig._args())
        again = WouldResult.model_validate(result.data.model_dump() if result.data else None)
        assert again.would is WouldAction.CONFLICT
        assert rig.fake.starts == []
