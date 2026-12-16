from collections.abc import Mapping
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import JsonValue
from urmp_contracts.bulk import BulkJob
from urmp_contracts.envelopes import ArtifactRef, ToolError

from urmp_gateway.jobs import ABANDONED, MAX_ATTEMPTS, ClaimedJob, NewJob

_INSERT = """
INSERT INTO gateway.bulk_jobs (
    job_id, tenant, run_id, tool, args, args_sha256, manifest_hash, operation_id, state
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'queued')
ON CONFLICT (job_id) DO NOTHING
"""
_BY_ID = "SELECT job_id, tool, state, artifact, error FROM gateway.bulk_jobs WHERE job_id = %s"
_FIND = """
SELECT job_id, tool, state, artifact, error FROM gateway.bulk_jobs
WHERE tenant = %s AND run_id = %s AND tool = %s AND args_sha256 = %s
"""
# A human's rerun keeps the checkpoint: the job decides what in it still holds (ADR-070).
_RESTART = """
UPDATE gateway.bulk_jobs SET state = 'queued', attempts = 0, error = NULL,
    created_at = now(), updated_at = now()
WHERE job_id = %s AND state = 'failed'
"""
_ABANDON = """
UPDATE gateway.bulk_jobs SET state = 'failed', error = %s, lease_until = NULL, updated_at = now()
WHERE state = 'running' AND lease_until <= now() AND attempts >= %s
"""
# Oldest first; SKIP LOCKED lets several runners claim at once without waiting on each other.
_CLAIM = """
UPDATE gateway.bulk_jobs SET
    state = 'running', attempts = attempts + 1, lease_until = now() + %s, updated_at = now()
WHERE job_id = (
    SELECT job_id FROM gateway.bulk_jobs
    WHERE tool = ANY(%s) AND (state = 'queued' OR (state = 'running' AND lease_until <= now()))
    ORDER BY created_at, job_id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
RETURNING job_id, tenant, run_id, tool, args, args_sha256, manifest_hash, operation_id, attempts,
    created_at, progress
"""
# Every change after the claim names the attempt, so a runner that lost its lease changes nothing.
_HEARTBEAT = """
UPDATE gateway.bulk_jobs SET lease_until = now() + %s, updated_at = now()
WHERE job_id = %s AND state = 'running' AND attempts = %s
"""
_CHECKPOINT = """
UPDATE gateway.bulk_jobs SET progress = %s, updated_at = now()
WHERE job_id = %s AND state = 'running' AND attempts = %s
"""
_SUCCEED = """
UPDATE gateway.bulk_jobs SET
    state = 'succeeded', artifact = %s, lease_until = NULL, updated_at = now()
WHERE job_id = %s AND state = 'running' AND attempts = %s
"""
_REQUEUE = """
UPDATE gateway.bulk_jobs SET state = 'queued', lease_until = NULL, updated_at = now()
WHERE job_id = %s AND state = 'running' AND attempts = %s
"""
_FAIL = """
UPDATE gateway.bulk_jobs SET state = 'failed', error = %s, lease_until = NULL, updated_at = now()
WHERE job_id = %s AND state = 'running' AND attempts = %s
"""


def _job(values: TupleRow) -> BulkJob:
    job_id, tool, state, artifact, error = values
    return BulkJob.model_validate(
        {"job_id": job_id, "tool": tool, "state": state, "artifact": artifact, "error": error}
    )


# Bulk jobs in Postgres (ADR-044). Times come from the database clock, which every runner shares.
class PostgresBulkJobStore:
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[TupleRow]]) -> None:
        self._pool = pool

    async def start(self, job: NewJob) -> BulkJob:
        async with self._pool.connection() as conn:
            await conn.execute(
                _INSERT,
                (
                    job.job_id, job.tenant, job.run_id, job.tool, Jsonb(job.args),
                    job.args_sha256, job.manifest_hash, job.operation_id,
                ),
            )  # fmt: skip
            cursor = await conn.execute(_BY_ID, (job.job_id,))
            values = await cursor.fetchone()
        if values is None:
            raise RuntimeError(f"bulk job {job.job_id} is missing after insert")
        return _job(values)

    async def find(self, tenant: str, run_id: str, tool: str, args_sha256: str) -> BulkJob | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(_FIND, (tenant, run_id, tool, args_sha256))
            values = await cursor.fetchone()
        return _job(values) if values is not None else None

    async def restart(self, job: NewJob) -> BulkJob:
        async with self._pool.connection() as conn:
            await conn.execute(_RESTART, (job.job_id,))
            cursor = await conn.execute(_BY_ID, (job.job_id,))
            values = await cursor.fetchone()
        if values is None:
            raise RuntimeError(f"bulk job {job.job_id} is missing")
        return _job(values)

    async def claim(self, tools: frozenset[str], lease: timedelta) -> ClaimedJob | None:
        async with self._pool.connection() as conn:
            await conn.execute(_ABANDON, (Jsonb(ABANDONED.model_dump(mode="json")), MAX_ATTEMPTS))
            cursor = await conn.execute(_CLAIM, (lease, sorted(tools)))
            values = await cursor.fetchone()
        if values is None:
            return None
        (_, tenant, run_id, tool, args, args_sha256, manifest_hash, operation_id, attempts,
         queued_at, progress) = values  # fmt: skip
        job = NewJob(
            tenant=tenant,
            run_id=run_id,
            tool=tool,
            args=args,
            args_sha256=args_sha256,
            manifest_hash=manifest_hash,
            operation_id=operation_id,
        )
        return ClaimedJob(job, int(attempts), queued_at, dict(progress))

    async def _change(self, query: str, params: tuple[object, ...]) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(query, params)
            return cursor.rowcount == 1

    async def heartbeat(self, claimed: ClaimedJob, lease: timedelta) -> bool:
        return await self._change(_HEARTBEAT, (lease, claimed.job_id, claimed.attempt))

    async def checkpoint(self, claimed: ClaimedJob, progress: Mapping[str, JsonValue]) -> bool:
        body = Jsonb(dict(progress))
        return await self._change(_CHECKPOINT, (body, claimed.job_id, claimed.attempt))

    async def succeed(self, claimed: ClaimedJob, artifact: ArtifactRef) -> bool:
        body = Jsonb(artifact.model_dump(mode="json"))
        return await self._change(_SUCCEED, (body, claimed.job_id, claimed.attempt))

    async def fail(self, claimed: ClaimedJob, error: ToolError, *, retry: bool) -> bool:
        if retry:
            return await self._change(_REQUEUE, (claimed.job_id, claimed.attempt))
        body = Jsonb(error.model_dump(mode="json"))
        return await self._change(_FAIL, (body, claimed.job_id, claimed.attempt))
