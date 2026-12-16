import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import ClassVar

import pytest
from gateway_fakes import HASH, NOW, OPERATION, worker
from pydantic import JsonValue
from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.envelopes import (
    RequestPreview,
    Role,
    ToolErrorCode,
    WouldAction,
    WouldResult,
    request_body_hash,
)
from urmp_gateway.errors import (
    GatewayError,
    provider_already_exists,
    provider_rate_limited,
    provider_rejected,
    provider_uncertain,
)
from urmp_gateway.pipeline.idempotency import (
    STARTED_LEASE,
    IdempotentWriter,
    InMemoryOperationStore,
    OperationRecord,
    OperationStatus,
    Written,
    args_digest,
    idempotency_key,
)
from urmp_gateway.pipeline.scope import Scope
from urmp_gateway.registry import ToolContext, ToolRegistry, ToolSpec, tool

pytestmark = pytest.mark.unit

KEY = idempotency_key(OPERATION, HASH)


class CreateIn(ContractModel):
    repo: str
    description: str


class FindIn(ContractModel):
    repo: str


class RepoOut(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    repo: str
    description: str


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


# A provider that can fail before or after the write lands.
class Target:
    def __init__(self) -> None:
        self.repos: dict[str, str] = {}
        self.failures: list[Exception] = []
        self.lands_before_failing = False
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.seen: list[tuple[str, str]] = []

    async def create(self, ctx: ToolContext, a: CreateIn) -> RepoOut:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.failures:
            if self.lands_before_failing:
                self.repos[a.repo] = a.description
            raise self.failures.pop(0)
        if a.repo in self.repos:
            raise provider_already_exists(409, "name already exists on this account")
        self.repos[a.repo] = a.description
        # What the provider session does on a POST answered 201.
        if ctx.effects is not None:
            ctx.effects.created = True
        return RepoOut(repo=a.repo, description=a.description)

    async def find(self, ctx: ToolContext, a: FindIn) -> RepoOut:
        self.seen.append(("find", ctx.endpoint_class))
        if a.repo not in self.repos:
            raise GatewayError(ToolErrorCode.NOT_FOUND, "no such repository")
        return RepoOut(repo=a.repo, description=self.repos[a.repo])

    async def plan(self, ctx: ToolContext, a: CreateIn) -> WouldResult:
        self.seen.append(("plan", ctx.endpoint_class))
        current = self.repos.get(a.repo)
        preview = RequestPreview(
            method="POST", path="/orgs/contoso-target/repos", body_hash=request_body_hash(a.repo)
        )
        if current is None:
            return WouldResult(
                tool="github.repos.create", would=WouldAction.CREATE, request_preview=preview
            )
        snapshot: dict[str, JsonValue] = {"repo": a.repo, "description": current}
        if current == a.description:
            return WouldResult(tool="github.repos.create", would=WouldAction.NOOP, current=snapshot)
        return WouldResult(tool="github.repos.create", would=WouldAction.CONFLICT, current=snapshot)


def specs(target: Target) -> tuple[ToolSpec, ToolSpec]:
    def scope(a: CreateIn | FindIn) -> Scope:
        return Scope(provider="github", repository=a.repo)

    find = tool(
        name="github.repos.find",
        description="Test tool.",
        domain=Domain.CODE,
        role=Role.READ,
        input_model=FindIn,
        output_model=RepoOut,
        endpoint_class="github.rest.read",
        scope=scope,
    )(target.find)
    create = tool(
        name="github.repos.create",
        description="Test tool.",
        domain=Domain.CODE,
        role=Role.EXECUTE,
        input_model=CreateIn,
        output_model=RepoOut,
        endpoint_class="github.rest.write",
        scope=scope,
        natural_key=lambda a: (a.repo,),
        read_back="github.repos.find",
        dry_run=target.plan,
    )(target.create)
    return create, find


# A database read yields to the event loop, so two attempts can both see no record.
class YieldingStore(InMemoryOperationStore):
    async def get(self, key: str) -> OperationRecord | None:
        found = await super().get(key)
        await asyncio.sleep(0)
        return found


class Harness:
    def __init__(self) -> None:
        self.target = Target()
        self.create, find = specs(self.target)
        self.registry = ToolRegistry.from_specs((self.create, find))
        self.store = InMemoryOperationStore()
        self.clock = Clock()
        self.writer = IdempotentWriter(self.registry, self.store, self.clock)
        self.ctx = ToolContext(
            caller=worker(), tool="github.repos.create", endpoint_class="github.rest.write"
        )

    async def run(self, description: str = "payments api") -> ContractModel:
        return (await self.written(description)).output

    async def written(self, description: str = "payments api") -> Written:
        args = CreateIn(repo="payments-api", description=description)
        return await self.writer.execute(self.create, self.ctx, args)

    async def fails(self, description: str = "payments api") -> GatewayError:
        with pytest.raises(GatewayError) as raised:
            await self.run(description)
        return raised.value

    async def status(self) -> OperationStatus:
        record = await self.store.get(KEY)
        assert record is not None
        return record.status


class TestFirstAttempt:
    async def test_success_is_stored_with_its_output(self) -> None:
        h = Harness()
        assert await h.run() == RepoOut(repo="payments-api", description="payments api")
        assert await h.status() is OperationStatus.SUCCEEDED

    async def test_retry_after_success_returns_the_stored_output_without_calling(self) -> None:
        h = Harness()
        first = await h.run()
        assert await h.run() == first
        assert h.target.calls == 1

    async def test_rejection_is_stored_and_returned_without_calling_again(self) -> None:
        h = Harness()
        h.target.failures = [provider_rejected(422, "description is too long")]
        first = await h.fails()
        assert first.code is ToolErrorCode.PROVIDER_REJECTED
        assert await h.status() is OperationStatus.FAILED
        again = await h.fails()
        assert (again.code, again.message) == (first.code, first.message)
        assert h.target.calls == 1

    # ADR-070: a human's retry (rerun_failed) sends a rejected write again, once.
    async def test_a_humans_rerun_sends_a_rejected_write_again(self) -> None:
        h = Harness()
        h.target.failures = [provider_rejected(422, "description is too long")]
        await h.fails()
        h.ctx = replace(h.ctx, caller=worker(rerun_failed=True))
        assert await h.run() == RepoOut(repo="payments-api", description="payments api")
        assert await h.status() is OperationStatus.SUCCEEDED
        assert h.target.calls == 2
        assert await h.run() == RepoOut(repo="payments-api", description="payments api")
        assert h.target.calls == 2

    async def test_rate_limit_defers_and_the_retry_calls_again(self) -> None:
        h = Harness()
        h.target.failures = [provider_rate_limited("secondary rate limit", 60)]
        error = await h.fails()
        assert (error.code, error.retry_after_seconds) == (ToolErrorCode.RATE_LIMITED, 60)
        assert await h.status() is OperationStatus.DEFERRED
        await h.run()
        assert h.target.calls == 2
        assert await h.status() is OperationStatus.SUCCEEDED

    async def test_gateway_rate_limit_before_sending_also_defers(self) -> None:
        h = Harness()
        busy = GatewayError(ToolErrorCode.RATE_LIMITED, "budget used up", retry_after_seconds=3)
        h.target.failures = [busy]
        await h.fails()
        assert await h.status() is OperationStatus.DEFERRED

    async def test_uncertain_outcome_is_ambiguous_and_retryable(self) -> None:
        h = Harness()
        h.target.failures = [provider_uncertain("read timeout")]
        error = await h.fails()
        assert error.code is ToolErrorCode.AMBIGUOUS_WRITE
        assert error.to_tool_error().retryable
        assert await h.status() is OperationStatus.AMBIGUOUS

    async def test_unexpected_exception_is_ambiguous_and_propagates(self) -> None:
        h = Harness()
        h.target.failures = [RuntimeError("bug in toolbox")]
        with pytest.raises(RuntimeError):
            await h.run()
        assert await h.status() is OperationStatus.AMBIGUOUS


class TestAlreadyExists:
    async def test_existing_match_is_a_success(self) -> None:
        h = Harness()
        h.target.repos["payments-api"] = "payments api"
        assert await h.run() == RepoOut(repo="payments-api", description="payments api")
        assert await h.status() is OperationStatus.SUCCEEDED

    async def test_existing_difference_is_a_stored_conflict(self) -> None:
        h = Harness()
        h.target.repos["payments-api"] = "someone else's repo"
        assert (await h.fails()).code is ToolErrorCode.CONFLICT
        assert await h.status() is OperationStatus.FAILED
        assert (await h.fails()).code is ToolErrorCode.CONFLICT
        assert h.target.calls == 1

    async def test_conflict_with_nothing_to_read_back_stays_ambiguous(self) -> None:
        h = Harness()
        h.target.failures = [provider_already_exists(422, "already exists")]
        assert (await h.fails()).code is ToolErrorCode.AMBIGUOUS_WRITE
        assert await h.status() is OperationStatus.AMBIGUOUS


class TestRetryAfterAmbiguity:
    async def test_write_that_landed_is_found_and_not_repeated(self) -> None:
        h = Harness()
        h.target.failures = [provider_uncertain("connection reset", status=502)]
        h.target.lands_before_failing = True
        await h.fails()
        assert await h.run() == RepoOut(repo="payments-api", description="payments api")
        assert h.target.calls == 1
        assert await h.status() is OperationStatus.SUCCEEDED

    async def test_write_that_did_not_land_is_sent_again(self) -> None:
        h = Harness()
        h.target.failures = [provider_uncertain("read timeout")]
        await h.fails()
        await h.run()
        assert h.target.calls == 2
        assert h.target.repos == {"payments-api": "payments api"}

    async def test_landed_write_that_differs_is_a_critical_partial_write(self) -> None:
        h = Harness()
        h.target.failures = [provider_uncertain("read timeout")]
        h.target.lands_before_failing = True
        await h.fails()
        h.target.repos["payments-api"] = "changed meanwhile"
        assert (await h.fails()).code is ToolErrorCode.CRITICAL_PARTIAL_WRITE
        assert (await h.fails()).code is ToolErrorCode.CRITICAL_PARTIAL_WRITE
        assert h.target.calls == 1

    async def test_started_record_from_a_live_call_is_reported_in_progress(self) -> None:
        h = Harness()
        await h.store.save(record(OperationStatus.STARTED, updated_at=NOW))
        h.clock.now = NOW + STARTED_LEASE - timedelta(seconds=1)
        error = await h.fails()
        assert error.code is ToolErrorCode.AMBIGUOUS_WRITE
        assert "in progress" in error.message
        assert h.target.calls == 0

    async def test_started_record_left_by_a_crash_is_read_back(self) -> None:
        h = Harness()
        await h.store.save(record(OperationStatus.STARTED, updated_at=NOW))
        h.target.repos["payments-api"] = "payments api"
        h.clock.now = NOW + STARTED_LEASE
        await h.run()
        assert h.target.calls == 0
        assert await h.status() is OperationStatus.SUCCEEDED


class TestEndpointClasses:
    async def test_read_back_and_planning_are_billed_as_reads(self) -> None:
        h = Harness()
        h.target.repos["payments-api"] = "payments api"
        await h.run()
        assert h.target.seen == [("find", "github.rest.read"), ("plan", "github.rest.read")]


class TestGuards:
    async def test_same_operation_with_other_arguments_is_refused(self) -> None:
        h = Harness()
        await h.run()
        error = await h.fails(description="another description")
        assert error.code is ToolErrorCode.CONFLICT
        assert "other arguments" in error.message

    async def test_concurrent_attempts_send_once(self) -> None:
        h = Harness()
        h.target.gate = asyncio.Event()
        first = asyncio.create_task(h.run())
        await asyncio.sleep(0)
        second = await h.fails()
        assert second.code is ToolErrorCode.AMBIGUOUS_WRITE
        h.target.gate.set()
        await first
        assert h.target.calls == 1

    async def test_attempts_that_both_saw_no_record_send_once(self) -> None:
        h = Harness()
        h.writer = IdempotentWriter(h.registry, YieldingStore(), h.clock)
        results = await asyncio.gather(h.run(), h.run(), return_exceptions=True)
        assert sum(isinstance(r, GatewayError) for r in results) == 1
        assert h.target.calls == 1

    async def test_write_without_an_operation_is_refused(self) -> None:
        h = Harness()
        admin = worker(
            principal="human:ops-1",
            role="admin",
            reason="break-glass",
            operation_id=None,
            manifest_hash=None,
        )
        h.ctx = ToolContext(caller=admin)
        assert (await h.fails()).code is ToolErrorCode.AUTHZ_DENIED
        assert h.target.calls == 0

    async def test_natural_key_that_does_not_fit_the_read_back_is_a_bug(self) -> None:
        h = Harness()
        h.create = replace(h.create, natural_key=lambda a: ("contoso-target", "payments-api"))
        h.target.failures = [provider_uncertain("read timeout")]
        await h.fails()
        with pytest.raises(TypeError, match="natural key"):
            await h.run()

    async def test_plan_that_disagrees_with_the_read_back_stays_ambiguous(self) -> None:
        h = Harness()
        h.target.failures = [provider_uncertain("read timeout")]
        h.target.lands_before_failing = True
        await h.fails()

        async def plan_create(ctx: ToolContext, a: ContractModel) -> WouldResult:
            preview = RequestPreview(method="POST", path="/x", body_hash=request_body_hash("x"))
            return WouldResult(
                tool="github.repos.create", would=WouldAction.CREATE, request_preview=preview
            )

        h.create = replace(h.create, dry_run=plan_create)
        assert (await h.fails()).code is ToolErrorCode.AMBIGUOUS_WRITE
        assert await h.status() is OperationStatus.AMBIGUOUS


def record(status: OperationStatus, updated_at: datetime) -> OperationRecord:
    args = CreateIn(repo="payments-api", description="payments api")
    return OperationRecord(
        key=KEY,
        operation_id=OPERATION,
        manifest_hash=HASH,
        tool="github.repos.create",
        args_sha256=args_digest(args),
        status=status,
        version=1,
        updated_at=updated_at,
    )


class TestInMemoryStore:
    async def test_save_is_compare_and_set_on_version(self) -> None:
        store = InMemoryOperationStore()
        first = record(OperationStatus.STARTED, NOW)
        assert await store.save(first)
        assert not await store.save(first)
        assert await store.save(replace(first, status=OperationStatus.SUCCEEDED, version=2))
        assert not await store.save(replace(first, status=OperationStatus.FAILED, version=2))


TOKEN = "ghp_" + "A1b2" * 9


class TestStoredOutcomesAreRedacted:
    async def test_stored_output_has_secrets_masked(self) -> None:
        h = Harness()
        await h.run(f"deploy key {TOKEN}")
        record = await h.store.get(KEY)
        assert record is not None
        assert record.output == {
            "repo": "payments-api",
            "description": "deploy key [redacted:github-token]",
        }

    async def test_stored_error_has_secrets_masked(self) -> None:
        h = Harness()
        h.target.failures = [provider_rejected(422, f"bad description {TOKEN}")]
        await h.fails()
        record = await h.store.get(KEY)
        assert record is not None
        assert record.error is not None
        assert TOKEN not in record.error.message
        assert "[redacted:github-token]" in record.error.message


async def test_a_write_that_makes_the_object_says_so_and_its_replay_too() -> None:
    h = Harness()
    assert (await h.written()).created
    assert (await h.written()).created
    record = await h.store.get(KEY)
    assert record is not None
    assert record.created


async def test_a_write_that_finds_its_object_already_there_did_not_make_it() -> None:
    h = Harness()
    h.target.repos["payments-api"] = "payments api"
    assert not (await h.written()).created


async def test_a_write_whose_outcome_was_unknown_is_not_counted_as_made() -> None:
    h = Harness()
    h.target.failures.append(provider_uncertain("github answered 502", 502))
    h.target.lands_before_failing = True
    await h.fails()
    assert not (await h.written()).created
