from psycopg import AsyncConnection, OperationalError
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import StoreUnavailableError
from urmp_contracts.human import REQUEST_ROLES, Reminder

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

_INSERT = """
INSERT INTO control.notifications (tenant, run_id, kind, item_key, role, reminder)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""


# The reminder outbox (doc 10, 5.3; ADR-037). Adding the same reminder again adds nothing, so a
# retried activity sends each reminder once.
class PostgresNotificationStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def add(self, reminder: Reminder) -> int:
        role = REQUEST_ROLES[reminder.kind]
        rows = [
            (reminder.tenant, reminder.run_id, reminder.kind, key, role, reminder.number)
            for key in reminder.keys
        ]
        added = 0
        try:
            async with self._pool.connection() as conn, conn.transaction():
                for row in rows:
                    cursor = await conn.execute(_INSERT, row)
                    added += cursor.rowcount
        except OperationalError as error:
            raise StoreUnavailableError(f"notifications: {type(error).__name__}") from None
        return added
