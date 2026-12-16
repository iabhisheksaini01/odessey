from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection, OperationalError
from psycopg.errors import ForeignKeyViolation, RaiseException
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.errors import ConfigError, RunConflictError, StoreUnavailableError
from urmp_contracts.rule_scenarios import ChosenScenario
from urmp_contracts.rules import (
    EMBED_DIMENSIONS,
    RuleEmbedding,
    RuleKind,
    RuleNeighbour,
    RuleRef,
    RuleStatus,
    RuleValidation,
    RuleVersion,
    StoredRule,
)

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]


# A version's last sandbox run: who approved its scenario, the pack it ran under, and each
# case's result by scenario.
@dataclass(frozen=True, slots=True)
class LastValidation:
    scenario_by: str
    pack: str
    cases: tuple[tuple[str, str], ...]


_INSERT = """
INSERT INTO control.rules (rule_id, version, kind, source_signature, provider_pair, scope, emit,
                           lowering, origin, evidence)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_GET = "SELECT * FROM control.rule_versions WHERE rule_id = %s AND version = %s"
_SET_STATUS = """
UPDATE control.rules SET status = %s, approved_by = COALESCE(%s, approved_by),
                         approved_at = COALESCE(%s, approved_at)
WHERE rule_id = %s AND version = %s
"""
_DEPRECATE = """
UPDATE control.rules SET status = 'deprecated', deprecated_by_id = %s, deprecated_by_ver = %s
WHERE rule_id = %s AND version = %s
"""
_VALIDATE = """
INSERT INTO control.rule_validations
    (rule_id, version, sandbox_run_id, scenario, result, evidence_ref, validated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_EMBED = """
INSERT INTO control.rule_embeddings (rule_id, version, model, embedding, text_hash)
VALUES (%s, %s, %s, %s::vector, %s)
ON CONFLICT (rule_id, version, model) DO UPDATE
    SET embedding = EXCLUDED.embedding, text_hash = EXCLUDED.text_hash
"""
# Approved versions only, the tenant's own before global ones, newest version first.
_BY_SIGNATURE = """
SELECT * FROM control.rule_versions
WHERE source_signature = %s AND provider_pair = %s AND kind = %s AND status = 'approved'
    AND scope IN (%s, 'global')
ORDER BY (scope = 'global'), version DESC
"""
_NEAREST = """
SELECT r.*, 1 - (e.embedding <=> %s::vector) FROM control.rule_embeddings e
JOIN control.rule_versions r ON r.rule_id = e.rule_id AND r.version = e.version
WHERE e.model = %s AND r.provider_pair = %s AND r.kind = %s AND r.status = 'approved'
    AND r.scope IN (%s, 'global')
ORDER BY e.embedding <=> %s::vector
LIMIT %s
"""
_VERSIONS = "SELECT * FROM control.rule_versions WHERE rule_id = %s ORDER BY version"
_SAVE_VALIDATION_RUN = """
INSERT INTO control.rule_validation_runs
    (tenant, run_id, rule_id, version, scenario, scenario_sha256, origin)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_APPROVE_VALIDATION_RUN = """
UPDATE control.rule_validation_runs SET approved_by = %s, approved_at = %s
WHERE tenant = %s AND run_id = %s AND approved_by IS NULL
"""
# A rule version's last sandbox run with an approved scenario: who approved the scenario, and
# each case's result as recorded (ADR-066).
_LAST_VALIDATION = """
SELECT r.approved_by, run.skill_pack, v.scenario, v.result FROM control.rule_validation_runs r
JOIN control.runs run ON run.tenant = r.tenant AND run.run_id = r.run_id
JOIN control.rule_validations v
    ON v.rule_id = r.rule_id AND v.version = r.version AND v.sandbox_run_id = r.run_id
WHERE r.rule_id = %s AND r.version = %s AND r.approved_by IS NOT NULL
    AND r.created_at = (SELECT max(created_at) FROM control.rule_validation_runs x
                        WHERE x.rule_id = r.rule_id AND x.version = r.version
                            AND x.approved_by IS NOT NULL)
ORDER BY v.scenario
"""
_HAS_VECTORS = """
SELECT EXISTS (SELECT 1 FROM control.rule_embeddings e
               JOIN control.rules r ON r.rule_id = e.rule_id AND r.version = e.version
               WHERE e.model = %s AND r.provider_pair = %s AND r.kind = %s
                   AND r.status = 'approved' AND r.scope IN (%s, 'global'))
"""


def _stored(row: Sequence[Any]) -> StoredRule:
    rule = RuleVersion.model_validate({
        "rule_id": row[0], "version": row[1], "kind": row[2], "source_signature": row[3],
        "provider_pair": row[4], "scope": row[5], "emit": row[6], "lowering": row[7],
        "origin": row[8], "evidence": row[9],
    })  # fmt: skip
    successor = RuleRef(rule_id=row[13], version=row[14]) if row[13] is not None else None
    return StoredRule(rule=rule, status=row[10], approved_by=row[11], approved_at=row[12],
                      deprecated_by=successor, passed_validations=row[15],
                      failed_validations=row[16])  # fmt: skip


def _vector(values: Sequence[float]) -> str:
    if len(values) != EMBED_DIMENSIONS:
        raise ConfigError(f"a rule embedding has {EMBED_DIMENSIONS} values, not {len(values)}")
    return "[" + ",".join(repr(float(v)) for v in values) + "]"


def _unavailable(error: OperationalError) -> StoreUnavailableError:
    return StoreUnavailableError(f"rules: {type(error).__name__}")


# The rule library's storage (doc 10, 11.1; ADR-063). The database refuses what the library must
# never do (change a stored version, skip a status, approve without a passed validation); the
# store turns those refusals into ConfigError with the database's reason.
class PostgresRuleStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def _write(self, sql: str, values: tuple[Any, ...]) -> int:
        try:
            async with self._pool.connection() as conn:
                return (await conn.execute(sql, values)).rowcount
        except RaiseException as error:
            raise ConfigError(str(error.diag.message_primary or error)) from None
        except ForeignKeyViolation:
            raise ConfigError("the rule version it names does not exist") from None
        except OperationalError as error:
            raise _unavailable(error) from None

    # Storing a version again is a no-op; storing other content under its id is a conflict.
    async def add(self, rule: RuleVersion) -> None:
        values = (
            rule.rule_id, rule.version, rule.kind, rule.source_signature, rule.provider_pair,
            rule.scope, Jsonb(rule.emit), rule.lowering.value,
            Jsonb(rule.origin.model_dump(mode="json")), rule.evidence,
        )  # fmt: skip
        if await self._write(_INSERT, values):
            return
        stored = await self.get(RuleRef(rule_id=rule.rule_id, version=rule.version))
        if stored is None or stored.rule != rule:
            raise RunConflictError(f"{rule.rule_id}@{rule.version} is stored with other content")

    async def get(self, ref: RuleRef) -> StoredRule | None:
        try:
            async with self._pool.connection() as conn:
                row = await (await conn.execute(_GET, (ref.rule_id, ref.version))).fetchone()
        except OperationalError as error:
            raise _unavailable(error) from None
        return _stored(row) if row else None

    async def set_status(
        self,
        ref: RuleRef,
        status: RuleStatus,
        *,
        approved_by: str | None = None,
        at: datetime | None = None,
    ) -> None:
        if (status == "approved") != (approved_by is not None and at is not None):
            raise ConfigError("approving a rule names who approved it and when; nothing else does")
        values = (status, approved_by, at, ref.rule_id, ref.version)
        if not await self._write(_SET_STATUS, values):
            raise ConfigError(f"{ref} is not stored")

    async def deprecate(self, ref: RuleRef, successor: RuleRef) -> None:
        values = (successor.rule_id, successor.version, ref.rule_id, ref.version)
        if not await self._write(_DEPRECATE, values):
            raise ConfigError(f"{ref} is not stored")

    async def record_validation(self, validation: RuleValidation) -> None:
        values = (
            validation.rule_id, validation.version, validation.sandbox_run_id,
            validation.scenario, validation.result, validation.evidence_ref, validation.at,
        )  # fmt: skip
        await self._write(_VALIDATE, values)

    async def save_embedding(self, embedding: RuleEmbedding) -> None:
        values = (embedding.rule_id, embedding.version, embedding.model,
                  _vector(embedding.vector), embedding.text_sha256)  # fmt: skip
        await self._write(_EMBED, values)

    async def find_by_signature(
        self, signature: str, provider_pair: str, tenant: str, kind: RuleKind
    ) -> list[StoredRule]:
        values = (signature, provider_pair, kind, f"tenant:{tenant}")
        try:
            async with self._pool.connection() as conn:
                rows = await (await conn.execute(_BY_SIGNATURE, values)).fetchall()
        except OperationalError as error:
            raise _unavailable(error) from None
        return [_stored(row) for row in rows]

    async def nearest(
        self,
        vector: Sequence[float],
        *,
        model: str,
        provider_pair: str,
        tenant: str,
        kind: RuleKind,
        limit: int = 5,
    ) -> list[RuleNeighbour]:
        query = _vector(vector)
        values = (query, model, provider_pair, kind, f"tenant:{tenant}", query, limit)
        try:
            async with self._pool.connection() as conn:
                # HNSW yields ef_search candidates before the scope and status filters; scanning
                # on until the limit is met keeps a tenant's rule from hiding behind others'.
                await conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
                rows = await (await conn.execute(_NEAREST, values)).fetchall()
        except OperationalError as error:
            raise _unavailable(error) from None
        return [RuleNeighbour(rule=_stored(row[:17]), similarity=float(row[17])) for row in rows]

    # Whether any approved rule in scope has a vector of this model: an empty library costs no
    # embed call.
    async def has_vectors(
        self, *, model: str, provider_pair: str, tenant: str, kind: RuleKind
    ) -> bool:
        values = (model, provider_pair, kind, f"tenant:{tenant}")
        try:
            async with self._pool.connection() as conn:
                row = await (await conn.execute(_HAS_VECTORS, values)).fetchone()
        except OperationalError as error:
            raise _unavailable(error) from None
        return bool(row and row[0])

    async def versions(self, rule_id: str) -> list[StoredRule]:
        try:
            async with self._pool.connection() as conn:
                rows = await (await conn.execute(_VERSIONS, (rule_id,))).fetchall()
        except OperationalError as error:
            raise _unavailable(error) from None
        return [_stored(row) for row in rows]

    # A validation run's scenario, recorded once before a rule approver sees it (ADR-065).
    async def save_validation_run(self, tenant: str, run_id: str, chosen: ChosenScenario) -> None:
        values = (
            tenant, run_id, chosen.rule.rule_id, chosen.rule.version,
            Jsonb(chosen.scenario.model_dump(mode="json")), chosen.scenario_sha256, chosen.origin,
        )  # fmt: skip
        await self._write(_SAVE_VALIDATION_RUN, values)

    # The first approval is kept.
    async def approve_validation_run(
        self, tenant: str, run_id: str, approved_by: str, at: datetime
    ) -> None:
        await self._write(_APPROVE_VALIDATION_RUN, (approved_by, at, tenant, run_id))

    # What a rule approver decides on when the run's own workflow has ended, and what tells a
    # rule rejected by its cases from one a rule approver rejected.
    async def last_validation(self, ref: RuleRef) -> LastValidation | None:
        try:
            async with self._pool.connection() as conn:
                values = (ref.rule_id, ref.version)
                rows = await (await conn.execute(_LAST_VALIDATION, values)).fetchall()
        except OperationalError as error:
            raise _unavailable(error) from None
        if not rows:
            return None
        cases = tuple((str(row[2]), str(row[3])) for row in rows)
        return LastValidation(scenario_by=str(rows[0][0]), pack=str(rows[0][1]), cases=cases)
