import asyncio

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from urmp_control.agents.template import checkpoint_serializer

CheckpointPool = AsyncConnectionPool[AsyncConnection[DictRow]]

# Agent checkpoints live in the control schema (ADR-030). LangGraph names its tables without a
# schema, so the pool's search_path places them; the saver needs autocommit, dict rows and no
# prepared statements.
CHECKPOINT_SCHEMA = "control"
_SETUP_LOCK = "urmp.control.checkpoints"


def checkpoint_pool(conninfo: str, *, max_size: int) -> CheckpointPool:
    return AsyncConnectionPool(
        conninfo,
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": 0,
            "options": f"-c search_path={CHECKPOINT_SCHEMA}",
        },
    )


# LangGraph's setup takes no lock, so two workers starting together could both run its
# migrations. Its migrations build indexes CONCURRENTLY, which waits for every open transaction,
# so a worker blocked in pg_advisory_lock would deadlock with the one holding it: waiters poll
# pg_try_advisory_lock and hold no transaction in between. Run it after the control migrations,
# which create the schema.
async def setup_checkpoints(pool: CheckpointPool, *, poll_seconds: float = 0.2) -> None:
    async with pool.connection() as conn:
        while not await _try_lock(conn):
            await asyncio.sleep(poll_seconds)
        try:
            await AsyncPostgresSaver(conn, serde=checkpoint_serializer()).setup()
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_SETUP_LOCK,))


async def _try_lock(conn: AsyncConnection[DictRow]) -> bool:
    cursor = await conn.execute(
        "SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (_SETUP_LOCK,)
    )
    row = await cursor.fetchone()
    return row is not None and bool(row["locked"])


def postgres_checkpointer(pool: CheckpointPool) -> AsyncPostgresSaver:
    return AsyncPostgresSaver(pool, serde=checkpoint_serializer())
