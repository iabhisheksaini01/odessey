from collections.abc import Mapping

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError
from urmp_contracts.envelopes import CallerContext
from urmp_contracts.manifests import Manifest

from urmp_gateway.pipeline.authz import ApprovedOperation

# The control plane writes control.manifests and records approvals; the gateway only reads it,
# from the Postgres both share (ADR-043).
_APPROVED = """
SELECT manifest FROM control.manifests
WHERE manifest_hash = %s AND tenant = %s AND run_id = %s AND approved_at IS NOT NULL
"""


# A stored manifest that no longer parses, or whose content no longer gives its hash, admits
# nothing.
class PostgresApprovedManifests:
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[TupleRow]]) -> None:
        self._pool = pool

    async def operations(self, caller: CallerContext) -> Mapping[str, ApprovedOperation] | None:
        if caller.manifest_hash is None:
            return None
        values = (caller.manifest_hash, caller.tenant, caller.run_id)
        async with self._pool.connection() as conn:
            row = await (await conn.execute(_APPROVED, values)).fetchone()
        if row is None:
            return None
        try:
            manifest = Manifest.model_validate(row[0])
        except ValidationError:
            return None
        if manifest.manifest_hash() != caller.manifest_hash:
            return None
        return {
            op.operation_id: ApprovedOperation(op.args_sha256, op.body_sha256)
            for op in manifest.operations
        }
