from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection, OperationalError
from psycopg.errors import CheckViolation, ForeignKeyViolation, RaiseException
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import JsonValue, ValidationError
from urmp_contracts.errors import (
    ConfigError,
    ManifestMismatchError,
    RunConflictError,
    StoreUnavailableError,
)
from urmp_contracts.execution import ExecOperation, OperationStatus

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

COLUMNS = ("tenant", "run_id", "manifest_hash", "operation_id", "level", "tool", "args",
           "args_sha256", "body_sha256", "depends_on", "compensation", "status", "output",
           "ledger_id", "error", "created")  # fmt: skip
_INSERT = """
INSERT INTO control.execution_operations (tenant, run_id, manifest_hash, operation_id, level,
    tool, args, args_sha256, body_sha256, depends_on, compensation, status, output, ledger_id,
    error)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_FIND = """
SELECT tenant, run_id, manifest_hash, operation_id, level, tool, args, args_sha256,
       body_sha256, depends_on, compensation, status, output, ledger_id, error, created
FROM control.execution_operations WHERE manifest_hash = %s ORDER BY level, operation_id
"""
_GET = """
SELECT tenant, run_id, manifest_hash, operation_id, level, tool, args, args_sha256,
       body_sha256, depends_on, compensation, status, output, ledger_id, error, created
FROM control.execution_operations WHERE manifest_hash = %s AND operation_id = %s
"""
# Each object a succeeded create of this tenant made, as its plan wanted it (ADR-069).
_CREATED = """
SELECT p.operation->>'entity', p.operation->'item' FROM control.execution_operations e
JOIN control.plan_operations p
    ON p.tenant = e.tenant AND p.run_id = e.run_id AND p.operation_id = e.operation_id
WHERE e.tenant = %s AND e.status = 'succeeded' AND p.kind = 'create'
ORDER BY e.run_id, e.operation_id
"""
_SET_STATUS = """
UPDATE control.execution_operations
SET status = %s, output = %s, ledger_id = %s, error = %s, created = created OR %s,
    updated_at = now()
WHERE manifest_hash = %s AND operation_id = %s
"""
# What an operation is approved as; the rest of a row is where it stands.
_APPROVED_AS = ("tenant", "run_id", "manifest_hash", "operation_id", "level", "tool", "args",
                "args_sha256", "body_sha256", "depends_on", "compensation")  # fmt: skip


def _unavailable(error: OperationalError) -> StoreUnavailableError:
    return StoreUnavailableError(f"execution: {type(error).__name__}")


def _row(op: ExecOperation) -> tuple[Any, ...]:
    compensation = Jsonb(op.compensation.model_dump(mode="json")) if op.compensation else None
    return (
        op.tenant, op.run_id, op.manifest_hash, op.operation_id, op.level, op.tool,
        Jsonb(op.args), op.args_sha256, op.body_sha256, Jsonb(list(op.depends_on)), compensation,
        op.status, Jsonb(op.output) if op.output is not None else None, op.ledger_id, op.error,
    )  # fmt: skip


# A row whose arguments no longer hash to the approved hash is not run: the manifest no longer
# says what it would do (doc 10, 12.4: critical, no auto-fix).
def _operation(row: TupleRow) -> ExecOperation:
    fields = dict(zip(COLUMNS, row, strict=True))
    try:
        return ExecOperation.model_validate(fields)
    except ValidationError:
        raise ManifestMismatchError(
            f"operation {fields['operation_id']} no longer matches its approved manifest"
        ) from None


# Execution's operations (doc 10, 12.1; ADR-067). The database refuses a changed operation and a
# status that does not move forward; the store turns those refusals into ConfigError.
class PostgresExecutionStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def _write(self, sql: str, values: tuple[Any, ...]) -> int:
        try:
            async with self._pool.connection() as conn:
                return (await conn.execute(sql, values)).rowcount
        except RaiseException as error:
            raise ConfigError(str(error.diag.message_primary or error)) from None
        except CheckViolation:
            raise ConfigError(
                "a succeeded operation needs its output, a failed one its error"
            ) from None
        except ForeignKeyViolation:
            raise ConfigError("the manifest or run it names is not stored") from None
        except OperationalError as error:
            raise _unavailable(error) from None

    async def _read(self, sql: str, values: tuple[Any, ...]) -> list[TupleRow]:
        try:
            async with self._pool.connection() as conn:
                return await (await conn.execute(sql, values)).fetchall()
        except OperationalError as error:
            raise _unavailable(error) from None

    # Saving again is a no-op, so a retried seal adds nothing; other content under an operation
    # already stored is a conflict.
    async def save(self, operations: Sequence[ExecOperation]) -> None:
        for op in operations:
            if await self._write(_INSERT, _row(op)):
                continue
            stored = await self.get(op.manifest_hash, op.operation_id)
            approved = op.model_dump(include=set(_APPROVED_AS))
            if stored is None or stored.model_dump(include=set(_APPROVED_AS)) != approved:
                raise RunConflictError(f"{op.operation_id} is stored with other content")

    async def get(self, manifest_hash: str, operation_id: str) -> ExecOperation | None:
        rows = await self._read(_GET, (manifest_hash, operation_id))
        return _operation(rows[0]) if rows else None

    # A manifest's operations by level, then id.
    async def operations(self, manifest_hash: str) -> tuple[ExecOperation, ...]:
        return tuple(_operation(row) for row in await self._read(_FIND, (manifest_hash,)))

    # The objects earlier approved plans of the tenant created, each as (entity, item): the
    # reconciler counts them as the platform's own (doc 10, 12.3; ADR-069).
    async def created(self, tenant: str) -> list[tuple[str, dict[str, JsonValue]]]:
        rows = await self._read(_CREATED, (tenant,))
        return [(str(entity), item) for entity, item in rows if isinstance(item, dict)]

    async def set_status(
        self,
        manifest_hash: str,
        operation_id: str,
        status: OperationStatus,
        *,
        output: dict[str, JsonValue] | None = None,
        ledger_id: str | None = None,
        error: str | None = None,
        created: bool = False,
    ) -> None:
        values = (status, Jsonb(output) if output is not None else None, ledger_id, error,
                  created, manifest_hash, operation_id)  # fmt: skip
        if not await self._write(_SET_STATUS, values):
            raise ConfigError(f"{operation_id} is not stored under that manifest")
