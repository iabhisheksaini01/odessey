import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import JsonValue
from urmp_contracts.bulk import BulkJob, JobState
from urmp_contracts.digest import canonical_json, sha256_hex
from urmp_contracts.envelopes import ArtifactRef, ToolError, ToolErrorCode

# Bulk jobs (doc 10, 7.1; ADR-044). A job is one bulk tool call of one run: the same tool and
# arguments in the same run are the same job, so its id is derived from them and starting it
# again finds it. The runner claims a queued job, or a running one whose lease ran out, and
# every later change names the attempt it claimed, so a runner that lost its lease changes
# nothing. A job whose last attempt's runner stopped fails rather than running forever.
JOB_LEASE = timedelta(minutes=5)
MAX_ATTEMPTS = 3
JOB_ID_LENGTH = 24
ABANDONED = ToolError(
    code=ToolErrorCode.UNREADABLE, message="the job runner stopped during the last attempt"
)


def job_id(tenant: str, run_id: str, tool: str, args_sha256: str) -> str:
    digest = sha256_hex(canonical_json([tenant, run_id, tool, args_sha256]))
    return f"job_{digest[:JOB_ID_LENGTH]}"


@dataclass(frozen=True, slots=True)
class NewJob:
    tenant: str
    run_id: str
    tool: str
    args: dict[str, JsonValue]
    args_sha256: str
    manifest_hash: str
    operation_id: str

    @property
    def job_id(self) -> str:
        return job_id(self.tenant, self.run_id, self.tool, self.args_sha256)


# A claim hands over when the job was queued and the checkpoint its earlier attempts saved
# (ADR-070), so an action job resumes its work rather than starting it again.
@dataclass(frozen=True, slots=True)
class ClaimedJob:
    job: NewJob
    attempt: int
    queued_at: datetime
    progress: Mapping[str, JsonValue] = field(default_factory=dict)

    @property
    def job_id(self) -> str:
        return self.job.job_id


class BulkJobStore(Protocol):
    # Queues the job, or returns the one already there for the same run, tool and arguments.
    async def start(self, job: NewJob) -> BulkJob: ...

    async def find(
        self, tenant: str, run_id: str, tool: str, args_sha256: str
    ) -> BulkJob | None: ...

    # Queues a failed job again as new: no attempts, no checkpoint, queued now (ADR-070). A job
    # in any other state is returned as it is.
    async def restart(self, job: NewJob) -> BulkJob: ...

    async def claim(self, tools: frozenset[str], lease: timedelta) -> ClaimedJob | None: ...

    async def heartbeat(self, claimed: ClaimedJob, lease: timedelta) -> bool: ...

    # Replaces the job's checkpoint; false when this attempt no longer holds the job.
    async def checkpoint(self, claimed: ClaimedJob, progress: Mapping[str, JsonValue]) -> bool: ...

    async def succeed(self, claimed: ClaimedJob, artifact: ArtifactRef) -> bool: ...

    # retry puts the job back in the queue; otherwise it fails for good.
    async def fail(self, claimed: ClaimedJob, error: ToolError, *, retry: bool) -> bool: ...


class LeaseLostError(Exception):
    def __init__(self, job_id: str) -> None:
        super().__init__(f"bulk job {job_id}: another attempt holds the job")
        self.job_id = job_id


Attach = Callable[[str, Sequence[JsonValue]], Awaitable[ArtifactRef]]


# What an action job's function gets besides its arguments: the checkpoint earlier attempts
# saved, a way to save one, and a way to store a part of its result (a log) as its own artifact.
class JobProgress:
    def __init__(self, claimed: ClaimedJob, store: BulkJobStore, attach: Attach) -> None:
        self._claimed = claimed
        self._store = store
        self._attach = attach
        self.saved: dict[str, JsonValue] = dict(claimed.progress)

    @property
    def queued_at(self) -> datetime:
        return self._claimed.queued_at

    async def save(self, values: Mapping[str, JsonValue]) -> None:
        merged = {**self.saved, **values}
        if not await self._store.checkpoint(self._claimed, merged):
            raise LeaseLostError(self._claimed.job_id)
        self.saved = merged

    async def attach(self, part: str, rows: Sequence[JsonValue]) -> ArtifactRef:
        return await self._attach(part, rows)


@dataclass(slots=True)
class _Row:
    job: NewJob
    queued_at: datetime
    state: JobState = "queued"
    attempts: int = 0
    lease_until: datetime | None = None
    artifact: ArtifactRef | None = None
    error: ToolError | None = None
    progress: dict[str, JsonValue] = field(default_factory=dict)

    def public(self) -> BulkJob:
        return BulkJob(
            job_id=self.job.job_id,
            tool=self.job.tool,
            state=self.state,
            artifact=self.artifact,
            error=self.error,
        )


# For unit tests, with the clock the test controls.
@dataclass
class InMemoryBulkJobStore:
    clock: Callable[[], datetime]
    rows: dict[str, _Row] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def start(self, job: NewJob) -> BulkJob:
        async with self._lock:
            row = self.rows.setdefault(job.job_id, _Row(job, self.clock()))
            return row.public()

    async def find(self, tenant: str, run_id: str, tool: str, args_sha256: str) -> BulkJob | None:
        row = self.rows.get(job_id(tenant, run_id, tool, args_sha256))
        return row.public() if row is not None else None

    async def restart(self, job: NewJob) -> BulkJob:
        async with self._lock:
            row = self.rows[job.job_id]
            if row.state == "failed":
                self.rows[job.job_id] = _Row(row.job, self.clock(), progress=row.progress)
            return self.rows[job.job_id].public()

    async def claim(self, tools: frozenset[str], lease: timedelta) -> ClaimedJob | None:
        now = self.clock()
        async with self._lock:
            for row in self.rows.values():
                expired = row.state == "running" and (row.lease_until or now) <= now
                if expired and row.attempts >= MAX_ATTEMPTS:
                    row.state, row.error, row.lease_until = "failed", ABANDONED, None
                    continue
                if row.job.tool in tools and (row.state == "queued" or expired):
                    row.state, row.attempts, row.lease_until = (
                        "running",
                        row.attempts + 1,
                        now + lease,
                    )
                    return ClaimedJob(row.job, row.attempts, row.queued_at, dict(row.progress))
        return None

    def _held(self, claimed: ClaimedJob) -> _Row | None:
        row = self.rows.get(claimed.job_id)
        if row is None or row.state != "running" or row.attempts != claimed.attempt:
            return None
        return row

    async def heartbeat(self, claimed: ClaimedJob, lease: timedelta) -> bool:
        async with self._lock:
            row = self._held(claimed)
            if row is not None:
                row.lease_until = self.clock() + lease
            return row is not None

    async def checkpoint(self, claimed: ClaimedJob, progress: Mapping[str, JsonValue]) -> bool:
        async with self._lock:
            row = self._held(claimed)
            if row is not None:
                row.progress = dict(progress)
            return row is not None

    async def succeed(self, claimed: ClaimedJob, artifact: ArtifactRef) -> bool:
        async with self._lock:
            row = self._held(claimed)
            if row is not None:
                row.state, row.artifact, row.lease_until = "succeeded", artifact, None
            return row is not None

    async def fail(self, claimed: ClaimedJob, error: ToolError, *, retry: bool) -> bool:
        async with self._lock:
            row = self._held(claimed)
            if row is not None:
                row.lease_until = None
                if retry:
                    row.state = "queued"
                else:
                    row.state, row.error = "failed", error
            return row is not None
