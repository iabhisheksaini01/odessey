from datetime import datetime

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from urmp_gateway.pipeline.ledger import GENESIS_HASH, LedgerEntry, LedgerRow

_INSERT = """
INSERT INTO gateway.tool_calls (
    ledger_id, prev_hash, row_hash, at, run_id, tenant, principal, role, skill, tool, dry_run,
    operation_id, manifest_hash, args_sha256, outcome, provider_status, latency_ms, artifact_ref
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_SELECT = """
SELECT ledger_id, prev_hash, row_hash, at, run_id, tenant, principal, role, skill, tool, dry_run,
    operation_id, manifest_hash, args_sha256, outcome, provider_status, latency_ms, artifact_ref
FROM gateway.tool_calls WHERE ledger_id > %s ORDER BY ledger_id LIMIT %s
"""


def _to_row(values: TupleRow) -> LedgerRow:
    ledger_id, prev_hash, row_hash, at, *rest = values
    if not isinstance(at, datetime):
        raise TypeError("tool_calls.at must read back as a datetime")
    entry = LedgerEntry(at, *rest)
    return LedgerRow(int(ledger_id), entry, str(prev_hash), str(row_hash))


# The tool_calls ledger in Postgres (doc 10, 2.9; ADR-012). The table lock serializes appends,
# so each row's id and prev_hash come from the row committed just before it.
class PostgresLedger:
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[TupleRow]]) -> None:
        self._pool = pool

    async def append(self, entry: LedgerEntry) -> LedgerRow:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute("LOCK TABLE gateway.tool_calls IN EXCLUSIVE MODE")
            cursor = await conn.execute(
                "SELECT ledger_id, row_hash FROM gateway.tool_calls ORDER BY ledger_id DESC LIMIT 1"
            )
            last = await cursor.fetchone()
            ledger_id = int(last[0]) + 1 if last else 1
            row = LedgerRow.build(ledger_id, entry, str(last[1]) if last else GENESIS_HASH)
            e = row.entry
            await conn.execute(
                _INSERT,
                (
                    row.ledger_id, row.prev_hash, row.row_hash,
                    e.at, e.run_id, e.tenant, e.principal, e.role, e.skill, e.tool, e.dry_run,
                    e.operation_id, e.manifest_hash, e.args_sha256, e.outcome,
                    e.provider_status, e.latency_ms, e.artifact_ref,
                ),
            )  # fmt: skip
            return row

    # Ids are assigned under the table lock and committed in order, so a read never skips a
    # row that commits later.
    async def read(self, after: int = 0, limit: int | None = None) -> list[LedgerRow]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(_SELECT, (after, limit))
            return [_to_row(values) for values in await cursor.fetchall()]
