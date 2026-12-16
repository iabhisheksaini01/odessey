from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

POOL_OPEN_TIMEOUT_SECONDS = 10.0


# The control plane's pool for its own tables (llm_calls, entities). Opening waits for a first
# connection, so an unreachable database stops startup.
async def open_control_pool(conninfo: str, *, max_size: int) -> Pool:
    pool: Pool = AsyncConnectionPool(conninfo, min_size=1, max_size=max_size, open=False)
    await pool.open(wait=True, timeout=POOL_OPEN_TIMEOUT_SECONDS)
    return pool
