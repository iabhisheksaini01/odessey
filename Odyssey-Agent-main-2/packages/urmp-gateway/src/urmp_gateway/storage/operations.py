from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.envelopes import ToolError

from urmp_gateway.pipeline.idempotency import OperationRecord, OperationStatus

_INSERT = """
INSERT INTO gateway.operations (
    key, operation_id, manifest_hash, tool, args_sha256, status, version, updated_at, output, error,
    created
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (key) DO NOTHING
"""
_UPDATE = """
UPDATE gateway.operations
SET status = %s, version = %s, updated_at = %s, output = %s, error = %s, created = %s
WHERE key = %s AND version = %s
"""
_SELECT = """
SELECT key, operation_id, manifest_hash, tool, args_sha256, status, version, updated_at, output,
    error, created
FROM gateway.operations WHERE key = %s
"""


def _to_record(values: TupleRow) -> OperationRecord:
    key, operation_id, manifest_hash, tool, args_sha256, status, version, at, output, error = (
        values[:10]
    )
    return OperationRecord(
        key=str(key),
        operation_id=str(operation_id),
        manifest_hash=str(manifest_hash),
        tool=str(tool),
        args_sha256=str(args_sha256),
        status=OperationStatus(status),
        version=int(version),
        updated_at=at,
        output=output,
        error=ToolError.model_validate(error) if error is not None else None,
        created=bool(values[10]),
    )


# Idempotency records in Postgres (doc 10, 2.6; ADR-016).
class PostgresOperationStore:
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[TupleRow]]) -> None:
        self._pool = pool

    async def get(self, key: str) -> OperationRecord | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(_SELECT, (key,))
            values = await cursor.fetchone()
        return _to_record(values) if values is not None else None

    async def save(self, record: OperationRecord) -> bool:
        output = Jsonb(record.output) if record.output is not None else None
        error = Jsonb(record.error.model_dump(mode="json")) if record.error is not None else None
        async with self._pool.connection() as conn:
            if record.version == 1:
                cursor = await conn.execute(
                    _INSERT,
                    (
                        record.key, record.operation_id, record.manifest_hash, record.tool,
                        record.args_sha256, record.status.value, record.version,
                        record.updated_at, output, error, record.created,
                    ),
                )  # fmt: skip
            else:
                cursor = await conn.execute(
                    _UPDATE,
                    (
                        record.status.value, record.version, record.updated_at, output, error,
                        record.created, record.key, record.version - 1,
                    ),
                )  # fmt: skip
            return cursor.rowcount == 1
