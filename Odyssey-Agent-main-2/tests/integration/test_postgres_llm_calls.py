from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from decimal import Decimal

import psycopg
import pytest
from llm_fakes import NOW, MemoryLlmCallStore, Scripted, gateway
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import BudgetExceededError, LlmRecordUnavailableError
from urmp_control.llm.records import LlmCall, LlmCallStore
from urmp_control.llm.types import CallContext, ChatRequest, ChatResponse, Message, Text, Usage
from urmp_control.storage.llm_calls import PostgresLlmCallStore
from urmp_control.storage.migrations import CONTROL_MIGRATIONS, apply_migrations
from urmp_gateway.storage.migrations import apply_migrations as apply_gateway_migrations

pytestmark = pytest.mark.integration

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
CALL = CallContext(
    tenant="contoso-poc",
    run_id="run_0007",
    agent="mapping_agent",
    invocation_id="inv-1",
    prompt_version="mapping_agent@1",
)


def row(index: int, **changes: object) -> LlmCall:
    base = LlmCall(
        id=f"llm_{index}",
        at=NOW,
        tenant="contoso-poc",
        run_id="run_0007",
        agent="mapping_agent",
        invocation_id="inv-1",
        prompt_version="mapping_agent@1",
        model_alias="fast",
        provider="gemini",
        model_id="model-f",
        usage=Usage(input_tokens=100, output_tokens=10, cache_read_tokens=5, cache_write_tokens=1),
        cost_usd=Decimal("0.000123"),
        latency_ms=40,
        attempts=1,
        stop_reason="end",
        output_sha256="sha256:" + "a" * 64,
        guardrail_action="NONE",
        outcome="ok",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=4, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


class TestMigrations:
    async def test_first_run_applies_every_migration_and_second_run_none(
        self, database: str
    ) -> None:
        async with await AsyncConnection.connect(database) as conn:
            assert await apply_migrations(conn) == [m.version for m in CONTROL_MIGRATIONS]
            assert await apply_migrations(conn) == []

    async def test_control_and_gateway_schemas_live_side_by_side(self, database: str) -> None:
        async with await AsyncConnection.connect(database) as conn:
            await apply_gateway_migrations(conn)
            await apply_migrations(conn)
            cursor = await conn.execute(
                "SELECT table_schema FROM information_schema.tables"
                " WHERE table_name = 'schema_migrations' ORDER BY 1"
            )
            assert [r[0] for r in await cursor.fetchall()] == ["control", "gateway"]


class TestStore:
    async def test_recorded_row_reads_back_unchanged(self, pool: Pool) -> None:
        stored = row(1)
        await PostgresLlmCallStore(pool).record(stored)
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT id, at, tenant, run_id, agent, invocation_id, prompt_version, model_alias,"
                " provider, model_id, input_tokens, output_tokens, cache_read_tokens,"
                " cache_write_tokens, cost_usd, latency_ms, attempts, stop_reason, output_sha256,"
                " guardrail_action, outcome FROM control.llm_calls"
            )
            (values,) = await cursor.fetchall()
        assert values == (
            "llm_1",
            NOW,
            "contoso-poc",
            "run_0007",
            "mapping_agent",
            "inv-1",
            "mapping_agent@1",
            "fast",
            "gemini",
            "model-f",
            100,
            10,
            5,
            1,
            Decimal("0.000123"),
            40,
            1,
            "end",
            "sha256:" + "a" * 64,
            "NONE",
            "ok",
        )

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE control.llm_calls SET outcome = 'ok'",
            "DELETE FROM control.llm_calls",
            "TRUNCATE control.llm_calls",
        ],
    )
    async def test_rows_cannot_change(self, pool: Pool, statement: str) -> None:
        await PostgresLlmCallStore(pool).record(row(1))
        async with pool.connection() as conn:
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                await conn.execute(statement.encode("utf-8"))

    async def test_outcome_must_be_ok_or_an_error_code(self, pool: Pool) -> None:
        with pytest.raises(psycopg.errors.CheckViolation):
            await PostgresLlmCallStore(pool).record(row(1, outcome="fine"))

    async def test_unreachable_database_is_a_retryable_record_error(self, database: str) -> None:
        unreachable = make_conninfo(database, port="1", connect_timeout="1")
        closed: Pool = AsyncConnectionPool(
            unreachable, min_size=0, max_size=1, timeout=1, open=False
        )
        await closed.open()
        try:
            with pytest.raises(LlmRecordUnavailableError) as caught:
                await PostgresLlmCallStore(closed).spend(CALL)
            assert caught.value.retryable
        finally:
            await closed.close()


SPEND_ROWS = [
    row(1),
    row(2, invocation_id="inv-2", cost_usd=Decimal("1.5")),
    row(3, agent="plan_reviewer", prompt_version="plan_reviewer@1", invocation_id="inv-3"),
    row(4, attempts=0, outcome="error:BUDGET_EXCEEDED", usage=Usage(0, 0), cost_usd=Decimal(0)),
    row(5, run_id="run_0008"),
    row(6, tenant="other-tenant"),
]


# The in-memory store used by the unit tests must count exactly as the Postgres store does.
@pytest.mark.parametrize("kind", ["memory", "postgres"])
async def test_spend_counts_the_run_the_agent_type_and_the_invocation(
    pool: Pool, kind: str
) -> None:
    store: LlmCallStore = MemoryLlmCallStore() if kind == "memory" else PostgresLlmCallStore(pool)
    for stored in SPEND_ROWS:
        await store.record(stored)
    spent = await store.spend(CALL)
    assert spent.run_usd == Decimal("0.000123") * 2 + Decimal("1.5")
    assert spent.agent_calls == 2
    assert spent.invocation_tokens == 116


async def test_gateway_stops_a_run_once_its_spend_is_recorded(pool: Pool) -> None:
    costly = ChatResponse(
        message=Message(role="assistant", blocks=(Text("a"),)),
        stop_reason="end",
        usage=Usage(input_tokens=5_000_000, output_tokens=0),
        model="m",
    )
    provider = Scripted(costly)
    request = ChatRequest(messages=(Message.user("hi"),), max_output_tokens=10)
    llm = gateway(provider, PostgresLlmCallStore(pool))
    await llm.invoke("fast", request, CALL)
    with pytest.raises(BudgetExceededError, match="run_0007"):
        await llm.invoke("fast", request, CALL)
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT outcome, attempts, cost_usd FROM control.llm_calls ORDER BY id"
        )
        assert await cursor.fetchall() == [
            ("ok", 1, Decimal("5")),
            ("error:BUDGET_EXCEEDED", 0, Decimal("0")),
        ]
