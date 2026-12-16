from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg import AsyncConnection, OperationalError
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from urmp_contracts.discovery import EntitySetRef, entity_set_digest, invocation_id, record_hash
from urmp_contracts.errors import ConfigError, EntityConflictError, StoreUnavailableError
from urmp_contracts.mapping_run import MappingIssue, UnmappedItem, UnmappedRef, unmapped_id

from urmp_control.llm.types import JsonObject

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

# Column order of _FIND_SET is the field order _ref reads.
SET_FIELDS = (
    "tenant", "run_id", "invocation_id", "skill", "entity", "count", "digest", "source",
    "fallback_reason", "prompt_version", "model_alias", "unmapped", "mapping_failed",
)  # fmt: skip
_FIND_SET = """
SELECT tenant, run_id, invocation_id, skill, entity, count, digest, source, fallback_reason,
    prompt_version, model_alias, unmapped, mapping_failed
FROM control.entity_sets
WHERE tenant = %s AND run_id = %s AND invocation_id = %s
"""
_INSERT_SET = """
INSERT INTO control.entity_sets (
    tenant, run_id, invocation_id, skill, entity, count, digest, source, fallback_reason,
    prompt_version, model_alias, unmapped, mapping_failed, scope
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_INSERT_ENTITY = """
INSERT INTO control.entities
    (tenant, run_id, entity_id, entity, status, record, record_sha256, invocation_id,
     rules_applied)
VALUES (%s, %s, %s, %s, 'extracted', %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
# An entity two invocations found is stored once, under the first, so it is returned once.
_COUNT_BY_ENTITY = """
SELECT entity, count(*) FROM control.entities WHERE tenant = %s AND run_id = %s GROUP BY entity
"""
# The names a tenant's records carry, across its runs: what an anonymized rule must not hold
# (doc 10, 11.4; ADR-066).
_KNOWN_NAMES = """
SELECT DISTINCT value FROM control.entities, jsonb_each_text(record)
WHERE tenant = %s AND entity = ANY(%s) AND key = ANY(%s) AND value IS NOT NULL
"""
NAMED_ENTITIES = ["project", "repository", "group", "team", "identity"]
NAME_KEYS = ["name", "display_name", "project", "principal_name", "email"]
_FIND_RULES = """
SELECT DISTINCT rule COLLATE "C" FROM control.entities, unnest(rules_applied) AS rule
WHERE tenant = %s AND run_id = %s ORDER BY 1
"""
_FIND_RECORDS = """
SELECT e.entity_id, e.record FROM control.entities e
JOIN control.entity_sets s
    ON s.tenant = e.tenant AND s.run_id = e.run_id AND s.invocation_id = e.invocation_id
WHERE e.tenant = %s AND e.run_id = %s AND s.skill = %s
ORDER BY e.entity_id COLLATE "C"
"""
_INSERT_ISSUE = """
INSERT INTO control.mapping_queue
    (tenant, run_id, invocation_id, item_key, kind, source_signature, detail, item, call,
     emitted, record_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_FIND_UNMAPPED = """
SELECT q.invocation_id, s.skill, s.entity, q.item_key, q.source_signature, q.detail, q.item,
    q.call, q.emitted, q.record_id
FROM control.mapping_queue q
JOIN control.entity_sets s
    ON s.tenant = q.tenant AND s.run_id = q.run_id AND s.invocation_id = q.invocation_id
WHERE q.tenant = %s AND q.run_id = %s AND q.kind = 'unmapped' AND q.status = 'queued'
ORDER BY q.invocation_id, q.item_key
"""
_FIND_ITEM = """
SELECT q.invocation_id, s.skill, s.entity, q.item_key, q.source_signature, q.detail, q.item,
    q.call, q.emitted, q.record_id
FROM control.mapping_queue q
JOIN control.entity_sets s
    ON s.tenant = q.tenant AND s.run_id = q.run_id AND s.invocation_id = q.invocation_id
WHERE q.tenant = %s AND q.run_id = %s AND q.invocation_id = %s AND q.item_key = %s
    AND q.kind = 'unmapped'
"""
_MARK_PROPOSED = """
UPDATE control.mapping_queue SET status = 'proposed'
WHERE tenant = %s AND run_id = %s AND invocation_id = %s AND item_key = %s
"""
_FIND_BY_ENTITY = """
SELECT record FROM control.entities WHERE tenant = %s AND run_id = %s AND entity = %s
ORDER BY entity_id COLLATE "C"
"""
_STORED_HASHES = """
SELECT entity_id, record_sha256 FROM control.entities
WHERE tenant = %s AND run_id = %s AND entity_id = ANY(%s)
"""


def _hashes(
    ref: EntitySetRef, scope: Mapping[str, str], records: Sequence[JsonObject]
) -> dict[str, str]:
    if ref.invocation_id != invocation_id(ref.skill, scope):
        raise ConfigError(f"set {ref.invocation_id} was not extracted in this scope")
    ids = [str(r.get("id")) for r in records]
    repeated = sorted(i for i, n in Counter(ids).items() if n > 1)
    if repeated:
        raise ConfigError(f"set {ref.invocation_id} holds {', '.join(repeated)} more than once")
    hashes = {i: record_hash(r) for i, r in zip(ids, records, strict=True)}
    if ref.count != len(records):
        raise ConfigError(f"set {ref.invocation_id} count {ref.count} is not {len(records)}")
    if ref.digest != entity_set_digest(hashes.values()):
        raise ConfigError(f"set {ref.invocation_id} digest does not match its records")
    return hashes


def _check_issues(ref: EntitySetRef, issues: Sequence[MappingIssue]) -> None:
    counts = Counter(issue.kind for issue in issues)
    if (ref.unmapped, ref.mapping_failed) != (counts["unmapped"], counts["mapping_failed"]):
        raise ConfigError(
            f"set {ref.invocation_id} counts {ref.unmapped} unmapped and {ref.mapping_failed} "
            f"mapping_failed, but carries {counts['unmapped']} and {counts['mapping_failed']}"
        )


def _unmapped(row: tuple[Any, ...]) -> UnmappedItem:
    invocation, skill, entity, key, signature, detail, item, call, emitted, record_id = row
    issue = MappingIssue(
        item_key=key, kind="unmapped", source_signature=signature, detail=detail, item=item,
        call=call, emitted=emitted, record_id=record_id,
    )  # fmt: skip
    return UnmappedItem(
        id=unmapped_id(invocation, key),
        invocation_id=invocation,
        skill=skill,
        entity=entity,
        issue=issue,
    )


def _ref(row: tuple[Any, ...]) -> EntitySetRef:
    return EntitySetRef.model_validate(dict(zip(SET_FIELDS, row, strict=True)))


# Extracted records (doc 10, 5.4; ADR-035). A set and its records are written in one
# transaction. Saving the same set again writes nothing; anything that differs from what is
# stored is a conflict, never an overwrite.
class PostgresEntityStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def find_set(self, tenant: str, run_id: str, invocation: str) -> EntitySetRef | None:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_SET, (tenant, run_id, invocation))
                row = await cursor.fetchone()
        except OperationalError as error:
            raise StoreUnavailableError(f"entity_sets: {type(error).__name__}") from None
        return None if row is None else _ref(row)

    async def find_records(self, tenant: str, run_id: str, skill: str) -> list[JsonObject]:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_RECORDS, (tenant, run_id, skill))
                found = await cursor.fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None
        return [row[1] for row in found]

    # Every record of one canonical type in the run, whichever skill found it (ADR-053).
    async def find_entity_records(self, tenant: str, run_id: str, entity: str) -> list[JsonObject]:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_BY_ENTITY, (tenant, run_id, entity))
                found = await cursor.fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None
        return [row[0] for row in found]

    # Every mapping rule a record of the run was mapped by, for the plan manifest (ADR-060).
    async def find_rules_applied(self, tenant: str, run_id: str) -> list[str]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_RULES, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None
        return [row[0] for row in found]

    async def known_names(self, tenant: str) -> set[str]:
        try:
            async with self._pool.connection() as conn:
                found = await (
                    await conn.execute(_KNOWN_NAMES, (tenant, NAMED_ENTITIES, NAME_KEYS))
                ).fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None
        return {str(row[0]) for row in found}

    async def count_entities(self, tenant: str, run_id: str) -> dict[str, int]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_COUNT_BY_ENTITY, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None
        return {entity: count for entity, count in sorted(found)}

    # The Mapping Agent's input (doc 10, 8.2; ADR-052): unmapped items not yet proposed for.
    async def find_unmapped(self, tenant: str, run_id: str) -> list[UnmappedItem]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_UNMAPPED, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise StoreUnavailableError(f"mapping_queue: {type(error).__name__}") from None
        return [_unmapped(row) for row in found]

    # One unmapped item by its reference, queued or proposed.
    async def find_item(self, tenant: str, run_id: str, ref: UnmappedRef) -> UnmappedItem | None:
        values = (tenant, run_id, ref.invocation_id, ref.item_key)
        try:
            async with self._pool.connection() as conn:
                row = await (await conn.execute(_FIND_ITEM, values)).fetchone()
        except OperationalError as error:
            raise StoreUnavailableError(f"mapping_queue: {type(error).__name__}") from None
        return None if row is None else _unmapped(row)

    async def mark_proposed(self, tenant: str, run_id: str, item: UnmappedRef) -> None:
        values = (tenant, run_id, item.invocation_id, item.item_key)
        try:
            async with self._pool.connection() as conn:
                await conn.execute(_MARK_PROPOSED, values)
        except OperationalError as error:
            raise StoreUnavailableError(f"mapping_queue: {type(error).__name__}") from None

    async def save_set(
        self,
        ref: EntitySetRef,
        scope: Mapping[str, str],
        records: Sequence[JsonObject],
        *,
        rules: Mapping[str, Sequence[str]] | None = None,
        issues: Sequence[MappingIssue] = (),
    ) -> None:
        hashes = _hashes(ref, scope, records)
        _check_issues(ref, issues)
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await self._insert(conn, ref, scope, records, hashes, rules or {}, issues)
        except OperationalError as error:
            raise StoreUnavailableError(f"entities: {type(error).__name__}") from None

    async def _insert(
        self,
        conn: AsyncConnection[TupleRow],
        ref: EntitySetRef,
        scope: Mapping[str, str],
        records: Sequence[JsonObject],
        hashes: Mapping[str, str],
        rules: Mapping[str, Sequence[str]],
        issues: Sequence[MappingIssue],
    ) -> None:
        values = (
            ref.tenant, ref.run_id, ref.invocation_id, ref.skill, ref.entity, ref.count,
            ref.digest, ref.source, ref.fallback_reason, ref.prompt_version, ref.model_alias,
            ref.unmapped, ref.mapping_failed, Jsonb(dict(scope)),
        )  # fmt: skip
        cursor = await conn.execute(_INSERT_SET, values)
        if cursor.rowcount == 0:
            stored = await (await conn.execute(_FIND_SET, values[:3])).fetchone()
            if stored is None or _ref(stored) != ref:
                raise EntityConflictError(f"invocation {ref.invocation_id} stored another set")
            return
        async with conn.cursor() as batch:
            await batch.executemany(
                _INSERT_ENTITY,
                [
                    (ref.tenant, ref.run_id, entity_id, ref.entity, Jsonb(record),
                     hashes[entity_id], ref.invocation_id, list(rules.get(entity_id, ())))
                    for entity_id, record in zip(hashes, records, strict=True)
                ],
            )  # fmt: skip
            await batch.executemany(
                _INSERT_ISSUE,
                [
                    (ref.tenant, ref.run_id, ref.invocation_id, issue.item_key, issue.kind,
                     issue.source_signature, issue.detail, Jsonb(issue.item), Jsonb(issue.call),
                     Jsonb(issue.emitted), issue.record_id)
                    for issue in issues
                ],
            )  # fmt: skip
        found = await conn.execute(_STORED_HASHES, (ref.tenant, ref.run_id, list(hashes)))
        differ = sorted(i for i, digest in await found.fetchall() if hashes[i] != digest)
        if differ:
            raise EntityConflictError(
                f"invocation {ref.invocation_id} found entities that differ from stored ones: "
                f"{', '.join(differ)}"
            )
