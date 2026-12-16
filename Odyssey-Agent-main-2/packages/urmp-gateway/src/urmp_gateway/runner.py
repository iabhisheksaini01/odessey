import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pydantic import JsonValue, ValidationError
from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef, CallerContext, ItemList, Role, ToolError
from urmp_contracts.errors import describe_validation_error
from urmp_contracts.manifests import args_digest
from urmp_contracts.tool_errors import ToolErrorCode

from urmp_gateway.errors import GatewayError, denied
from urmp_gateway.jobs import (
    JOB_LEASE,
    MAX_ATTEMPTS,
    Attach,
    BulkJobStore,
    ClaimedJob,
    JobProgress,
    LeaseLostError,
)
from urmp_gateway.pipeline.ledger import Ledger, LedgerEntry
from urmp_gateway.pipeline.redact import redact_error
from urmp_gateway.pipeline.scope import ScopePolicy
from urmp_gateway.pipeline.shape import ResponseShaper
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec
from urmp_gateway.toolboxes.http import ProviderHttp

# The bulk job runner (doc 10, 7.1; ADR-044). It runs in the gateway's package, as its own
# process, so a job reaches the provider through the same toolbox, credentials broker and rate
# budget as a tool call. The gateway authorized the job when it was started under the approved
# manifest; the runner checks the arguments against the stored hash and the scope again, runs the
# source read tool (a snapshot) or the tool's own job (an action, ADR-070), and writes the rows to
# the artifact store. Each attempt is one ledger row.
BULK_RUNNER = "worker:bulk-runner"
IDLE_SECONDS = 2.0

logger = logging.getLogger(__name__)


def _invalid(error: ValidationError) -> GatewayError:
    return GatewayError(
        ToolErrorCode.SCHEMA_INVALID,
        f"job arguments are invalid: {describe_validation_error(error)}",
    )


@dataclass(frozen=True, slots=True)
class JobRunner:
    registry: ToolRegistry
    jobs: BulkJobStore
    shaper: ResponseShaper
    scopes: ScopePolicy
    ledger: Ledger
    clock: Callable[[], datetime]
    clients: Mapping[str, ProviderHttp] = field(default_factory=dict)
    lease: timedelta = JOB_LEASE

    @property
    def tools(self) -> frozenset[str]:
        specs = self.registry.all()
        return frozenset(s.name for s in specs if s.bulk_source or s.bulk_job is not None)

    async def run_once(self) -> bool:
        claimed = await self.jobs.claim(self.tools, self.lease)
        if claimed is None:
            return False
        await self._attempt(claimed)
        return True

    async def serve(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if not await self.run_once():
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), IDLE_SECONDS)

    def _caller(self, claimed: ClaimedJob) -> CallerContext:
        job = claimed.job
        return CallerContext(
            run_id=job.run_id,
            tenant=job.tenant,
            principal=BULK_RUNNER,
            role=Role.BULK,
            manifest_hash=job.manifest_hash,
            operation_id=job.operation_id,
        )

    async def _attempt(self, claimed: ClaimedJob) -> None:
        started = time.perf_counter()
        caller = self._caller(claimed)
        try:
            artifact = await self._beating(claimed, self._run(claimed, caller))
        except LeaseLostError:
            await self._record(claimed, caller, "error:LEASE_LOST", started)
            logger.warning("bulk job lease lost job_id=%s tool=%s attempt=%d",
                           claimed.job_id, claimed.job.tool, claimed.attempt)  # fmt: skip
            return
        except GatewayError as error:
            failure = redact_error(error.to_tool_error())
            retry = failure.retryable and claimed.attempt < MAX_ATTEMPTS
            await self.jobs.fail(claimed, failure, retry=retry)
            await self._record(claimed, caller, f"error:{error.code}", started)
            logger.warning(
                "bulk job failed job_id=%s tool=%s code=%s attempt=%d retry=%s",
                claimed.job_id, claimed.job.tool, error.code, claimed.attempt, retry,
            )  # fmt: skip
            return
        except Exception:
            failure = ToolError(code=ToolErrorCode.UNREADABLE, message="the job runner failed")
            await self.jobs.fail(claimed, failure, retry=False)
            await self._record(claimed, caller, "error:INTERNAL", started)
            logger.exception("bulk job crashed job_id=%s tool=%s", claimed.job_id, claimed.job.tool)
            return
        await self.jobs.succeed(claimed, artifact)
        uri = f"s3://{artifact.bucket}/{artifact.key}"
        await self._record(claimed, caller, "ok", started, uri)
        logger.info(
            "bulk job succeeded job_id=%s tool=%s records=%s",
            claimed.job_id, claimed.job.tool, artifact.records,
        )  # fmt: skip

    # Where an action job's attached parts go: the artifact store, under the job's tool.
    def attach_for(self, claimed: ClaimedJob) -> Attach:
        caller = self._caller(claimed)

        async def attach(part: str, rows: Sequence[JsonValue]) -> ArtifactRef:
            return await self.shaper.write_rows(caller, claimed.job.tool, part, rows)

        return attach

    async def _run(self, claimed: ClaimedJob, caller: CallerContext) -> ArtifactRef:
        spec = self.registry.get(claimed.job.tool)
        source = self.registry.get(spec.bulk_source or "") if spec is not None else None
        if spec is not None and spec.bulk_job is not None:
            args = self._checked(spec, claimed, caller)
            ctx = self._context(caller, spec)
            progress = JobProgress(claimed, self.jobs, self.attach_for(claimed))
            output: ContractModel = await spec.bulk_job(ctx, args, progress)
        elif spec is not None and source is not None:
            args = self._checked(source, claimed, caller)
            output = await source.fn(self._context(caller, source), args)
        else:
            raise denied(f"{claimed.job.tool} is not a bulk tool of this gateway")
        if not isinstance(output, ItemList):
            raise TypeError(f"{claimed.job.tool} returned {type(output).__name__}, not a list")
        return await self.shaper.snapshot(caller, claimed.job.tool, output)

    def _checked(self, spec: ToolSpec, claimed: ClaimedJob, caller: CallerContext) -> ContractModel:
        try:
            args = spec.input_model.model_validate(claimed.job.args)
        except ValidationError as error:
            raise _invalid(error) from None
        if args_digest(args) != claimed.job.args_sha256:
            raise denied("job arguments differ from the ones it was started with")
        self.scopes.check(caller, spec.scope(args))
        return args

    def _context(self, caller: CallerContext, spec: ToolSpec) -> ToolContext:
        return ToolContext(caller=caller, tool=spec.name, endpoint_class=spec.endpoint_class,
                           clients=self.clients, jobs=self.jobs)  # fmt: skip

    # Keeps the lease while the job runs. A lost lease changes nothing: the store refuses every
    # later change of this attempt.
    async def _beating(self, claimed: ClaimedJob, work: Awaitable[ArtifactRef]) -> ArtifactRef:
        async def beat() -> None:
            while await self._sleep_then_beat(claimed):
                pass

        beater = asyncio.create_task(beat())
        try:
            return await work
        finally:
            beater.cancel()
            with suppress(asyncio.CancelledError):
                await beater

    async def _sleep_then_beat(self, claimed: ClaimedJob) -> bool:
        await asyncio.sleep(self.lease.total_seconds() / 3)
        return await self.jobs.heartbeat(claimed, self.lease)

    async def _record(
        self,
        claimed: ClaimedJob,
        caller: CallerContext,
        outcome: str,
        started: float,
        artifact: str | None = None,
    ) -> None:
        await self.ledger.append(
            LedgerEntry(
                at=self.clock(),
                run_id=caller.run_id,
                tenant=caller.tenant,
                principal=caller.principal,
                role=str(caller.role),
                skill=None,
                tool=claimed.job.tool,
                dry_run=False,
                operation_id=caller.operation_id,
                manifest_hash=caller.manifest_hash,
                args_sha256=claimed.job.args_sha256,
                outcome=outcome,
                provider_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000),
                artifact_ref=artifact,
            )
        )
