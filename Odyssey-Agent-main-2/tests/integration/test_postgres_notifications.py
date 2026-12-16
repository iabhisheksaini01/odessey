from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from postgres_helpers import scratch_database
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import StoreUnavailableError
from urmp_contracts.human import Reminder
from urmp_control.storage.migrations import apply_migrations
from urmp_control.storage.notifications import PostgresNotificationStore

pytestmark = pytest.mark.integration

# The reminder outbox (doc 10, 5.3; ADR-037): one row per open item per reminder, for the role
# that answers it. The portal and any mail sender read it; a retried activity adds nothing twice.
Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]
REMINDER = Reminder(
    tenant="contoso-poc",
    run_id="run_0007",
    kind="decision",
    keys=("dec:discover:a:1", "dec:discover:b:1"),
    number=1,
)


@pytest.fixture
def database() -> Iterator[str]:
    with scratch_database() as conninfo:
        yield conninfo


@pytest.fixture
async def pool(database: str) -> AsyncIterator[Pool]:
    opened: Pool = AsyncConnectionPool(database, min_size=1, max_size=2, open=False)
    await opened.open()
    async with opened.connection() as conn:
        await apply_migrations(conn)
    try:
        yield opened
    finally:
        await opened.close()


async def rows(pool: Pool) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT tenant, run_id, kind, item_key, role, reminder, sent_at"
            " FROM control.notifications ORDER BY item_key, reminder"
        )
        return await cursor.fetchall()


async def test_reminder_adds_one_row_per_open_item_for_its_role(pool: Pool) -> None:
    assert await PostgresNotificationStore(pool).add(REMINDER) == 2
    assert await rows(pool) == [
        ("contoso-poc", "run_0007", "decision", key, "approver", 1, None) for key in REMINDER.keys
    ]


async def test_same_reminder_again_adds_nothing(pool: Pool) -> None:
    store = PostgresNotificationStore(pool)
    await store.add(REMINDER)
    assert await store.add(REMINDER) == 0
    assert len(await rows(pool)) == 2


async def test_next_reminder_is_a_new_row(pool: Pool) -> None:
    store = PostgresNotificationStore(pool)
    await store.add(REMINDER)
    await store.add(REMINDER.model_copy(update={"number": 2, "keys": REMINDER.keys[:1]}))
    assert [(r[3], r[5]) for r in await rows(pool)] == [
        ("dec:discover:a:1", 1),
        ("dec:discover:a:1", 2),
        ("dec:discover:b:1", 1),
    ]


async def test_unreachable_database_is_a_retryable_store_error(database: str) -> None:
    unreachable = make_conninfo(database, port="1", connect_timeout="1")
    closed: Pool = AsyncConnectionPool(unreachable, min_size=0, max_size=1, timeout=1, open=False)
    await closed.open()
    try:
        with pytest.raises(StoreUnavailableError) as caught:
            await PostgresNotificationStore(closed).add(REMINDER)
        assert caught.value.retryable
    finally:
        await closed.close()
