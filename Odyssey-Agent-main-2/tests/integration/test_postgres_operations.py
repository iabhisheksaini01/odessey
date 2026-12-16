import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace

import psycopg
import pytest
from gateway_fakes import APPROVED, HASH, NOW, OPERATION, RepoOut, gateway, token, worker
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.envelopes import ToolError, ToolErrorCode
from urmp_gateway.pipeline.idempotency import OperationRecord, OperationStatus, idempotency_key
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.storage.migrations import apply_migrations
from urmp_gateway.storage.operations import PostgresOperationStore

pytestmark = pytest.mark.integration

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
KEY = idempotency_key(OPERATION, HASH)
STARTED = OperationRecord(
    key=KEY,
    operation_id=OPERATION,
    manifest_hash=HASH,
    tool="github.repos.update",
    args_sha256="sha256:" + "c" * 64,
    status=OperationStatus.STARTED,
    version=1,
    updated_at=NOW,
)


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=5, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


async def test_missing_record_reads_as_none(pool: Pool) -> None:
    assert await PostgresOperationStore(pool).get(KEY) is None


async def test_records_read_back_as_written(pool: Pool) -> None:
    store = PostgresOperationStore(pool)
    assert await store.save(STARTED)
    done = replace(STARTED, status=OperationStatus.SUCCEEDED, version=2, output={"name": "x"})
    assert await store.save(done)
    assert await store.get(KEY) == done


async def test_stored_error_round_trips(pool: Pool) -> None:
    store = PostgresOperationStore(pool)
    await store.save(STARTED)
    error = ToolError(code=ToolErrorCode.CRITICAL_PARTIAL_WRITE, message="differs")
    failed = replace(STARTED, status=OperationStatus.FAILED, version=2, error=error)
    await store.save(failed)
    assert await store.get(KEY) == failed


async def test_save_is_compare_and_set_on_version(pool: Pool) -> None:
    store = PostgresOperationStore(pool)
    assert await store.save(STARTED)
    assert not await store.save(STARTED)
    second = replace(STARTED, status=OperationStatus.AMBIGUOUS, version=2)
    assert await store.save(second)
    assert not await store.save(replace(second, status=OperationStatus.DEFERRED))


async def test_concurrent_first_saves_let_one_win(pool: Pool) -> None:
    store = PostgresOperationStore(pool)
    results = await asyncio.gather(*(store.save(STARTED) for _ in range(10)))
    assert results.count(True) == 1


async def test_succeeded_without_output_is_refused_by_the_table(pool: Pool) -> None:
    store = PostgresOperationStore(pool)
    await store.save(STARTED)
    with pytest.raises(psycopg.errors.CheckViolation):
        await store.save(replace(STARTED, status=OperationStatus.SUCCEEDED, version=2))


async def test_gateway_write_is_stored_and_replayed_from_postgres(pool: Pool) -> None:
    gw = gateway(approved=APPROVED, ledger=PostgresLedger(pool))
    gw.operations = PostgresOperationStore(pool)
    args = {"repo": "payments-api", "new_name": "payments"}
    first = await gw.handle_tool_call(token(worker()), "github.repos.update", args)
    again = await gw.handle_tool_call(token(worker()), "github.repos.update", args)
    assert first.data == again.data == RepoOut(name="payments")
    record = await gw.operations.get(KEY)
    assert record is not None
    assert record.status is OperationStatus.SUCCEEDED
    assert [r.entry.outcome for r in await PostgresLedger(pool).read()] == ["started", "ok", "ok"]
