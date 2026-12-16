import asyncio
import gzip
import json
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
from ado_replay import AdoReplay, ado_client, real_now
from gateway_fakes import HASH, SCOPES
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.envelopes import ArtifactRef, ToolError, ToolErrorCode
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import args_digest
from urmp_contracts.tools.ado import ProjectArgs
from urmp_gateway.jobs import ABANDONED, MAX_ATTEMPTS, NewJob
from urmp_gateway.pipeline.shape import InMemoryArtifactStore, ResponseShaper
from urmp_gateway.registry import ToolRegistry
from urmp_gateway.runner import BULK_RUNNER, JobRunner
from urmp_gateway.storage.jobs import PostgresBulkJobStore
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.storage.migrations import apply_migrations
from urmp_gateway.toolboxes import GATEWAY_TOOLS

pytestmark = pytest.mark.integration

# The bulk job store in Postgres (ADR-044): one job per run, tool and arguments; claims that
# never hand one job to two runners; changes fenced by the claimed attempt.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
SNAPSHOT = "bulk.code.repos.snapshot"
TOOLS = frozenset({SNAPSHOT})
LEASE = timedelta(minutes=5)
OPERATION = make_operation_id(run_id="run_0007", target_entity="ado:Payments", action="snapshot")
ARTIFACT = ArtifactRef(
    bucket="contoso-poc-artifacts",
    key="run_0007/bulk.code.repos.snapshot/x.jsonl.gz",
    sha256="sha256:" + "a" * 64,
    size_bytes=10,
    media_type="application/x-ndjson+gzip",
    records=4,
)


def new_job(project: str = "Payments", run_id: str = "run_0007") -> NewJob:
    args = ProjectArgs(project=project)
    return NewJob(
        tenant="contoso-poc",
        run_id=run_id,
        tool=SNAPSHOT,
        args=args.model_dump(mode="json"),
        args_sha256=args_digest(args),
        manifest_hash=HASH,
        operation_id=OPERATION,
    )


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=8, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


async def state(store: PostgresBulkJobStore, job: NewJob) -> Any:
    found = await store.find(job.tenant, job.run_id, job.tool, job.args_sha256)
    assert found is not None
    return found


async def expire(pool: Pool, job: NewJob) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE gateway.bulk_jobs SET lease_until = now() - interval '1 second'"
            " WHERE job_id = %s",
            (job.job_id,),
        )


async def test_starting_twice_keeps_one_queued_job(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    first = await store.start(new_job())
    assert await store.start(new_job()) == first
    assert first.state == "queued"
    async with pool.connection() as conn:
        cursor = await conn.execute("SELECT count(*) FROM gateway.bulk_jobs")
        assert await cursor.fetchone() == (1,)


async def test_find_is_scoped_to_the_run(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    job = new_job(run_id="run_0008")
    assert await store.find(job.tenant, job.run_id, job.tool, job.args_sha256) is None


async def test_concurrent_claims_hand_each_job_to_one_runner(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    for project in ("Payments", "Checkout", "Platform"):
        await store.start(new_job(project))
    claims = await asyncio.gather(*(store.claim(TOOLS, LEASE) for _ in range(6)))
    claimed = [c.job_id for c in claims if c is not None]
    assert len(claimed) == len(set(claimed)) == 3


async def test_a_claim_skips_other_tools(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    assert await store.claim(frozenset({"bulk.other.snapshot"}), LEASE) is None


async def test_the_claimed_attempt_finishes_the_job(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    claimed = await store.claim(TOOLS, LEASE)
    assert claimed is not None
    assert claimed.job == new_job()
    assert await store.heartbeat(claimed, LEASE)
    assert await store.succeed(claimed, ARTIFACT)
    done = await state(store, new_job())
    assert (done.state, done.artifact) == ("succeeded", ARTIFACT)
    assert not await store.succeed(claimed, ARTIFACT)


async def test_an_expired_lease_is_claimed_again_and_fences_the_old_attempt(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    first = await store.claim(TOOLS, LEASE)
    assert await store.claim(TOOLS, LEASE) is None
    await expire(pool, new_job())
    second = await store.claim(TOOLS, LEASE)
    assert first is not None
    assert second is not None
    assert second.attempt == first.attempt + 1
    assert not await store.heartbeat(first, LEASE)
    assert not await store.succeed(first, ARTIFACT)
    assert (await state(store, new_job())).state == "running"


# ADR-070: an action job's checkpoint outlives its attempt; only the holder may change it.
async def test_a_checkpoint_reaches_the_next_attempt_and_is_fenced(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    first = await store.claim(TOOLS, LEASE)
    assert first is not None
    assert first.progress == {}
    assert first.queued_at.tzinfo is not None
    assert await store.checkpoint(first, {"migration_id": "RM_1"})
    await expire(pool, new_job())
    second = await store.claim(TOOLS, LEASE)
    assert second is not None
    assert second.progress == {"migration_id": "RM_1"}
    assert second.queued_at == first.queued_at
    assert not await store.checkpoint(first, {"migration_id": "RM_2"})
    assert await store.fail(second, ABANDONED, retry=True)
    third = await store.claim(TOOLS, LEASE)
    assert third is not None
    assert third.progress == {"migration_id": "RM_1"}


# ADR-070: a human's rerun of a failed job queues it again with its checkpoint, so a migration
# that succeeded before a later step failed is not started twice.
async def test_a_restart_queues_a_failed_job_again_and_keeps_its_checkpoint(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    claimed = await store.claim(TOOLS, LEASE)
    assert claimed is not None
    assert await store.checkpoint(claimed, {"migration_id": "RM_1"})
    assert await store.fail(claimed, ABANDONED, retry=False)
    assert (await store.restart(new_job())).state == "queued"
    again = await store.claim(TOOLS, LEASE)
    assert again is not None
    assert (again.attempt, again.progress) == (1, {"migration_id": "RM_1"})
    assert again.queued_at > claimed.queued_at


async def test_retry_queues_and_final_failure_keeps_the_error(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    error = ToolError(code=ToolErrorCode.PROVIDER_5XX, message="ado answered 503")
    claimed = await store.claim(TOOLS, LEASE)
    assert claimed is not None
    assert await store.fail(claimed, error, retry=True)
    assert (await state(store, new_job())).state == "queued"
    again = await store.claim(TOOLS, LEASE)
    assert again is not None
    assert await store.fail(again, error, retry=False)
    failed = await state(store, new_job())
    assert (failed.state, failed.error) == ("failed", error)


async def test_a_job_abandoned_on_its_last_attempt_fails(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    await store.start(new_job())
    for _ in range(MAX_ATTEMPTS):
        assert await store.claim(TOOLS, LEASE) is not None
        await expire(pool, new_job())
    assert await store.claim(TOOLS, LEASE) is None
    failed = await state(store, new_job())
    assert (failed.state, failed.error) == ("failed", ABANDONED)


async def test_the_runner_with_postgres_writes_the_snapshot_and_the_ledger(pool: Pool) -> None:
    store = PostgresBulkJobStore(pool)
    artifacts = InMemoryArtifactStore("contoso-poc-artifacts")
    ledger = PostgresLedger(pool)
    replay = AdoReplay({"/Payments/_apis/git/repositories": "list_repos"})
    runner = JobRunner(
        registry=ToolRegistry.from_specs(GATEWAY_TOOLS),
        jobs=store,
        shaper=ResponseShaper(artifacts),
        scopes=SCOPES,
        ledger=ledger,
        clock=real_now,
        clients={"ado": ado_client(replay, real_now)},
    )
    await store.start(new_job())
    assert await runner.run_once()
    done = await state(store, new_job())
    assert done.state == "succeeded"
    lines = gzip.decompress(artifacts.objects[done.artifact.key]).splitlines()
    assert [json.loads(line)["name"] for line in lines]
    assert done.artifact.records == len(lines)
    (row,) = await ledger.read()
    assert (row.entry.principal, row.entry.outcome) == (BULK_RUNNER, "ok")
