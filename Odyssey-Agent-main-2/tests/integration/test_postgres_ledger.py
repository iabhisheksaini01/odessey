import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace

import psycopg
import pytest
from gateway_fakes import NOW, caller, gateway, token
from postgres_helpers import scratch_database, superuser_conninfo
from psycopg import AsyncConnection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import MigrationError
from urmp_gateway.pipeline.ledger import LedgerEntry, verify_chain
from urmp_gateway.storage.ledger import PostgresLedger
from urmp_gateway.storage.migrations import GATEWAY_MIGRATIONS, Migration, apply_migrations

pytestmark = pytest.mark.integration

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
NEXT = len(GATEWAY_MIGRATIONS) + 1


def entry(index: int = 0, outcome: str = "ok") -> LedgerEntry:
    return LedgerEntry(
        at=NOW,
        run_id="run_0007",
        tenant="contoso-poc",
        principal="agent:repo_agent",
        role="read",
        skill="ado/repo.core@0.1.0",
        tool=f"ado.git.tool_{index}",
        dry_run=False,
        operation_id=None,
        manifest_hash=None,
        args_sha256="sha256:" + "a" * 64,
        outcome=outcome,
        provider_status=200,
        latency_ms=index,
        artifact_ref=None,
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


class TestMigrations:
    async def test_first_run_applies_every_migration(self, database: str) -> None:
        async with await AsyncConnection.connect(database) as conn:
            applied = await apply_migrations(conn)
        assert applied == [m.version for m in GATEWAY_MIGRATIONS]

    async def test_second_run_applies_nothing(self, database: str) -> None:
        async with await AsyncConnection.connect(database) as conn:
            await apply_migrations(conn)
            assert await apply_migrations(conn) == []

    async def test_concurrent_runners_apply_once(self, database: str) -> None:
        async def run() -> list[int]:
            async with await AsyncConnection.connect(database) as conn:
                return await apply_migrations(conn)

        results = await asyncio.gather(run(), run(), run())
        assert sorted(len(r) for r in results) == [0, 0, len(GATEWAY_MIGRATIONS)]

    async def test_edited_applied_migration_is_refused(self, database: str) -> None:
        async with await AsyncConnection.connect(database) as conn:
            await apply_migrations(conn)
            edited = (replace(GATEWAY_MIGRATIONS[0], sql="SELECT 1;"),)
            with pytest.raises(MigrationError, match="0001"):
                await apply_migrations(conn, edited)

    async def test_database_ahead_of_the_code_is_refused(self, database: str) -> None:
        extra = Migration(version=NEXT, name="extra", sql="SELECT 1;")
        async with await AsyncConnection.connect(database) as conn:
            await apply_migrations(conn, (*GATEWAY_MIGRATIONS, extra))
            with pytest.raises(MigrationError, match=f"{NEXT:04d}"):
                await apply_migrations(conn, GATEWAY_MIGRATIONS)

    async def test_failed_migration_leaves_nothing_behind(self, database: str) -> None:
        broken = Migration(version=NEXT, name="broken", sql="CREATE TABLE gateway.x (id int); BAD;")
        async with await AsyncConnection.connect(database) as conn:
            await apply_migrations(conn)
            with pytest.raises(psycopg.Error):
                await apply_migrations(conn, (*GATEWAY_MIGRATIONS, broken))
            cursor = await conn.execute("SELECT to_regclass('gateway.x')")
            assert await cursor.fetchone() == (None,)
            assert await apply_migrations(conn) == []


class TestPostgresLedger:
    async def test_appended_rows_read_back_as_one_valid_chain(self, pool: Pool) -> None:
        ledger = PostgresLedger(pool)
        written = [await ledger.append(entry(i)) for i in range(5)]
        read = await ledger.read()
        assert read == written
        assert [r.ledger_id for r in read] == [1, 2, 3, 4, 5]
        assert verify_chain(read) == []

    async def test_concurrent_appends_keep_one_chain(self, pool: Pool) -> None:
        ledger = PostgresLedger(pool)
        await asyncio.gather(*(ledger.append(entry(i)) for i in range(40)))
        rows = await ledger.read()
        assert [r.ledger_id for r in rows] == list(range(1, 41))
        assert verify_chain(rows) == []

    @pytest.mark.parametrize(
        "statement",
        [
            "UPDATE gateway.tool_calls SET outcome = 'ok'",
            "DELETE FROM gateway.tool_calls",
            "TRUNCATE gateway.tool_calls",
        ],
    )
    async def test_rows_cannot_be_changed_or_removed(self, pool: Pool, statement: str) -> None:
        await PostgresLedger(pool).append(entry())
        async with pool.connection() as conn:
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                await conn.execute(statement)

    async def test_tampering_past_the_trigger_is_detected(self, pool: Pool, database: str) -> None:
        ledger = PostgresLedger(pool)
        for i in range(3):
            await ledger.append(entry(i))
        dbname = conninfo_to_dict(database)["dbname"]
        assert isinstance(dbname, str)
        with psycopg.connect(superuser_conninfo(dbname), autocommit=True) as admin:
            admin.execute("ALTER TABLE gateway.tool_calls DISABLE TRIGGER USER")
            admin.execute("UPDATE gateway.tool_calls SET outcome = 'error:X' WHERE ledger_id = 3")
        assert verify_chain(await ledger.read()) == [
            "ledger row 3: row_hash does not match its content"
        ]

    async def test_rows_after_an_id_return_the_tail(self, pool: Pool) -> None:
        ledger = PostgresLedger(pool)
        for i in range(4):
            await ledger.append(entry(i))
        assert [r.ledger_id for r in await ledger.read(after=2)] == [3, 4]


async def test_every_gateway_call_lands_in_tool_calls_on_a_valid_chain(pool: Pool) -> None:
    ledger = PostgresLedger(pool)
    gw = gateway(ledger=ledger)
    agent = token(caller())
    args = {"project": "Payments", "repository": "payments-api"}
    await gw.handle_tool_call(agent, "ado.git.get_repository", args)
    await gw.handle_tool_call(agent, "ado.git.list_refs", args)
    await gw.handle_tool_call("garbage", "ado.git.get_repository", args)
    rows = await ledger.read()
    assert [r.entry.outcome for r in rows] == ["ok", "error:AUTHZ_DENIED", "error:AUTHZ_DENIED"]
    assert verify_chain(rows) == []
