from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from psycopg import AsyncConnection, OperationalError, sql
from psycopg.errors import ForeignKeyViolation
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel
from urmp_contracts.checklist import ChecklistItem
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.errors import ConfigError, RunConflictError, StoreUnavailableError
from urmp_contracts.identity_map import IdentityLink, settled
from urmp_contracts.manifests import Manifest
from urmp_contracts.mapping_run import MappingContext
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.plan_seal import PlanApproval, RecordPlanApproval
from urmp_contracts.providers import ProviderResolution
from urmp_contracts.reconcile import ReconcileAnswer, ReconcileItem
from urmp_contracts.runs import RunRecord
from urmp_contracts.scope import ScopeExclusion
from urmp_contracts.target_snapshot import TargetFingerprint
from urmp_contracts.topology import TopologyDecision, TopologyEvidence

from urmp_control.llm.types import JsonObject

Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

# Fields fixed when a run starts; restarting it with another value is a conflict.
FIXED = ("source", "target", "skill_pack", "started_by", "workflow_id", "kind")
# A validation run starts validating, a migration discovering (ADR-065).
_INSERT_RUN = """
INSERT INTO control.runs
    (tenant, run_id, source, target, skill_pack, started_by, workflow_id, kind, status)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
        CASE WHEN %s = 'rule_validation' THEN 'validating' ELSE 'discovering' END)
ON CONFLICT DO NOTHING
"""
_FIND_RUN = """
SELECT source, target, skill_pack, started_by, workflow_id, kind FROM control.runs
WHERE tenant = %s AND run_id = %s
"""
_SET_STATUS = """
UPDATE control.runs SET status = %s, updated_at = now() WHERE tenant = %s AND run_id = %s
"""
# Columns a run's workflow fills once (ADR-040, ADR-041). The decision also sets topology.
OnceColumn = Literal["providers", "topology_evidence", "topology_decision", "mapping_context"]
_FIND_ONCE = "SELECT {column} FROM control.runs WHERE tenant = %s AND run_id = %s"
_SET_ONCE = """
UPDATE control.runs SET {column} = %s{also}, updated_at = now()
WHERE tenant = %s AND run_id = %s AND {column} IS NULL
"""
_FIND_READS = """
SELECT project_id, reads FROM control.topology_reads WHERE tenant = %s AND run_id = %s
"""
_INSERT_READS = """
INSERT INTO control.topology_reads (tenant, run_id, project_id, reads) VALUES (%s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
# Items keep the order they were raised in, across saves.
_INSERT_ITEM = """
INSERT INTO control.checklist_items (tenant, run_id, item_id, position, blocking, item)
SELECT %s, %s, %s,
    (SELECT count(*) FROM control.checklist_items WHERE tenant = %s AND run_id = %s), %s, %s
ON CONFLICT DO NOTHING
"""
_FIND_ITEMS = """
SELECT item FROM control.checklist_items WHERE tenant = %s AND run_id = %s ORDER BY position
"""
_FIND_LINKS = """
SELECT link FROM control.identity_map WHERE tenant = %s ORDER BY identity_id COLLATE "C"
"""
_UPSERT_LINK = """
INSERT INTO control.identity_map (tenant, identity_id, run_id, link) VALUES (%s, %s, %s, %s)
ON CONFLICT (tenant, identity_id)
DO UPDATE SET run_id = EXCLUDED.run_id, link = EXCLUDED.link, updated_at = now()
"""
_DELETE_FINGERPRINTS = """
DELETE FROM control.target_fingerprints WHERE tenant = %s AND run_id = %s
"""
_INSERT_FINGERPRINT = """
INSERT INTO control.target_fingerprints (tenant, run_id, entity, target_key, fingerprint, line)
VALUES (%s, %s, %s, %s, %s, %s)
"""
_FIND_FINGERPRINTS = """
SELECT entity, target_key, fingerprint, line FROM control.target_fingerprints
WHERE tenant = %s AND run_id = %s AND (%s::text IS NULL OR entity = %s)
ORDER BY line
"""
_DELETE_RECONCILE = """
DELETE FROM control.reconcile_items WHERE tenant = %s AND run_id = %s
"""
_INSERT_RECONCILE = """
INSERT INTO control.reconcile_items (tenant, run_id, entity, target_key, classification, item)
VALUES (%s, %s, %s, %s, %s, %s)
"""
_FIND_RECONCILE = """
SELECT item FROM control.reconcile_items WHERE tenant = %s AND run_id = %s
ORDER BY entity, target_key COLLATE "C"
"""
_ANSWER_RECONCILE = """
UPDATE control.reconcile_items SET item = item || %s
WHERE tenant = %s AND run_id = %s AND entity = %s AND target_key = %s
"""
_DELETE_SCOPE = """
DELETE FROM control.scope_exclusions WHERE tenant = %s AND run_id = %s
"""
_INSERT_SCOPE = """
INSERT INTO control.scope_exclusions
    (tenant, run_id, entity, target_key, excluded_by, reason, excluded_at)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""
_FIND_SCOPE = """
SELECT entity, target_key, excluded_by, reason, excluded_at FROM control.scope_exclusions
WHERE tenant = %s AND run_id = %s ORDER BY entity, target_key COLLATE "C"
"""
_DELETE_PLAN = """
DELETE FROM control.plan_operations WHERE tenant = %s AND run_id = %s
"""
_INSERT_PLAN = """
INSERT INTO control.plan_operations
    (tenant, run_id, operation_id, level, position, kind, entity, target, operation)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_FIND_PLAN = """
SELECT operation FROM control.plan_operations WHERE tenant = %s AND run_id = %s ORDER BY position
"""
_INSERT_MANIFEST = """
INSERT INTO control.manifests (manifest_hash, tenant, run_id, kind, manifest)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_FIND_MANIFEST = """
SELECT manifest, approved_by FROM control.manifests
WHERE manifest_hash = %s AND tenant = %s AND run_id = %s
"""
_APPROVE_MANIFEST = """
UPDATE control.manifests SET approved_by = %s, approved_at = now()
WHERE manifest_hash = %s AND tenant = %s AND run_id = %s AND approved_at IS NULL
"""
_INSERT_APPROVAL = """
INSERT INTO control.manifest_approvals
    (manifest_hash, approver, choice, reason, answered_at, acknowledged)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""
_LAST_APPROVED_PLAN = """
SELECT m.manifest FROM control.manifests m
JOIN control.runs r ON r.tenant = m.tenant AND r.run_id = m.run_id
WHERE m.tenant = %s AND m.kind = 'plan' AND m.approved_at IS NOT NULL
    AND r.source = %s AND r.target = %s AND m.run_id <> %s
ORDER BY m.approved_at DESC LIMIT 1
"""
_FIND_OUTPUT = """
SELECT output, output_sha256 FROM control.agent_outputs
WHERE tenant = %s AND run_id = %s AND agent = %s AND output_key = %s
"""
_INSERT_OUTPUT = """
INSERT INTO control.agent_outputs
    (tenant, run_id, agent, output_key, source, reason, output, output_sha256)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
"""


def _unavailable(table: str, error: OperationalError) -> StoreUnavailableError:
    return StoreUnavailableError(f"{table}: {type(error).__name__}")


# Runs and agent outputs (doc 10, 5.4; ADR-038). Nothing stored is overwritten: a run keeps the
# facts it started with, and an agent's output is saved once.
class PostgresRunStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def start(self, record: RunRecord) -> None:
        values = (record.tenant, record.run_id, *(getattr(record, f) for f in FIXED), record.kind)
        try:
            async with self._pool.connection() as conn, conn.transaction():
                inserted = (await conn.execute(_INSERT_RUN, values)).rowcount
                if inserted:
                    return
                stored = await (await conn.execute(_FIND_RUN, values[:2])).fetchone()
                differ = [
                    f for f, v in zip(FIXED, stored or (), strict=True) if getattr(record, f) != v
                ]
                if differ:
                    raise RunConflictError(
                        f"run {record.run_id} was started with another {', '.join(differ)}"
                    )
                status = "validating" if record.kind == "rule_validation" else "discovering"
                await conn.execute(_SET_STATUS, (status, record.tenant, record.run_id))
        except OperationalError as error:
            raise _unavailable("runs", error) from None

    async def set_status(self, tenant: str, run_id: str, status: str) -> None:
        try:
            async with self._pool.connection() as conn:
                updated = (await conn.execute(_SET_STATUS, (status, tenant, run_id))).rowcount
        except OperationalError as error:
            raise _unavailable("runs", error) from None
        if not updated:
            raise ConfigError(f"run {run_id} of {tenant} was never recorded")

    async def _find_once[M: BaseModel](
        self, column: OnceColumn, model: type[M], tenant: str, run_id: str
    ) -> M | None:
        query = sql.SQL(_FIND_ONCE).format(column=sql.Identifier(column))
        try:
            async with self._pool.connection() as conn:
                row = await (await conn.execute(query, (tenant, run_id))).fetchone()
        except OperationalError as error:
            raise _unavailable("runs", error) from None
        if row is None or row[0] is None:
            return None
        return model.model_validate(row[0])

    # Saving the stored value again writes nothing; another value is a conflict.
    async def _save_once(
        self,
        column: OnceColumn,
        value: BaseModel,
        tenant: str,
        run_id: str,
        topology: str | None = None,
    ) -> None:
        also = sql.SQL(", topology = %s") if topology is not None else sql.SQL("")
        update = sql.SQL(_SET_ONCE).format(column=sql.Identifier(column), also=also)
        find = sql.SQL(_FIND_ONCE).format(column=sql.Identifier(column))
        params = (Jsonb(value.model_dump(mode="json")), *([topology] if topology else []))
        try:
            async with self._pool.connection() as conn, conn.transaction():
                if (await conn.execute(update, (*params, tenant, run_id))).rowcount:
                    return
                row = await (await conn.execute(find, (tenant, run_id))).fetchone()
        except OperationalError as error:
            raise _unavailable("runs", error) from None
        if row is None:
            raise ConfigError(f"run {run_id} of {tenant} was never recorded")
        if type(value).model_validate(row[0]) != value:
            raise RunConflictError(f"run {run_id} stored another {column}")

    async def find_providers(self, tenant: str, run_id: str) -> ProviderResolution | None:
        return await self._find_once("providers", ProviderResolution, tenant, run_id)

    async def save_providers(self, resolution: ProviderResolution) -> None:
        await self._save_once("providers", resolution, resolution.tenant, resolution.run_id)

    async def find_mapping_context(self, tenant: str, run_id: str) -> MappingContext | None:
        return await self._find_once("mapping_context", MappingContext, tenant, run_id)

    async def save_mapping_context(self, context: MappingContext) -> None:
        await self._save_once("mapping_context", context, context.tenant, context.run_id)

    async def find_topology_evidence(self, tenant: str, run_id: str) -> TopologyEvidence | None:
        return await self._find_once("topology_evidence", TopologyEvidence, tenant, run_id)

    async def save_topology_evidence(self, evidence: TopologyEvidence) -> None:
        await self._save_once("topology_evidence", evidence, evidence.tenant, evidence.run_id)

    async def find_topology_decision(self, tenant: str, run_id: str) -> TopologyDecision | None:
        return await self._find_once("topology_decision", TopologyDecision, tenant, run_id)

    async def save_topology_decision(self, decision: TopologyDecision) -> None:
        await self._save_once(
            "topology_decision", decision, decision.tenant, decision.run_id, decision.topology
        )

    async def find_topology_reads(self, tenant: str, run_id: str) -> dict[UUID, JsonObject]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_READS, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise _unavailable("topology_reads", error) from None
        return {project: reads for project, reads in found}

    async def save_topology_reads(
        self, tenant: str, run_id: str, project: UUID, reads: JsonObject
    ) -> None:
        try:
            async with self._pool.connection() as conn:
                await conn.execute(_INSERT_READS, (tenant, run_id, project, Jsonb(reads)))
        except ForeignKeyViolation:
            raise ConfigError(f"run {run_id} of {tenant} was never recorded") from None
        except OperationalError as error:
            raise _unavailable("topology_reads", error) from None

    # An item saved again under its id writes nothing (ADR-049).
    async def save_checklist(
        self, tenant: str, run_id: str, items: Sequence[ChecklistItem]
    ) -> None:
        try:
            async with self._pool.connection() as conn, conn.transaction():
                for item in items:
                    values = (
                        tenant, run_id, item.id, tenant, run_id, item.blocking,
                        Jsonb(item.model_dump(mode="json")),
                    )  # fmt: skip
                    await conn.execute(_INSERT_ITEM, values)
        except ForeignKeyViolation:
            raise ConfigError(f"run {run_id} of {tenant} was never recorded") from None
        except OperationalError as error:
            raise _unavailable("checklist_items", error) from None

    async def find_checklist(self, tenant: str, run_id: str) -> tuple[ChecklistItem, ...]:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_ITEMS, (tenant, run_id))
                found = await cursor.fetchall()
        except OperationalError as error:
            raise _unavailable("checklist_items", error) from None
        return tuple(ChecklistItem.model_validate(row[0]) for row in found)

    # The tenant's settled identity links, by identity id (ADR-053).
    async def find_identity_links(self, tenant: str) -> dict[str, IdentityLink]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_LINKS, (tenant,))).fetchall()
        except OperationalError as error:
            raise _unavailable("identity_map", error) from None
        links = [IdentityLink.model_validate(row[0]) for row in found]
        return {link.identity_id: link for link in links}

    # Only settled links are saved; a later run's link for the same identity replaces it.
    async def save_identity_links(
        self, tenant: str, run_id: str, links: Sequence[IdentityLink]
    ) -> None:
        rows = [
            (tenant, link.identity_id, run_id, Jsonb(link.model_dump(mode="json")))
            for link in links
            if settled(link)
        ]
        try:
            async with self._pool.connection() as conn, conn.transaction():
                for row in rows:
                    await conn.execute(_UPSERT_LINK, row)
        except OperationalError as error:
            raise _unavailable("identity_map", error) from None

    # A retried snapshot replaces the run's fingerprints whole (ADR-055).
    async def save_target_fingerprints(
        self, tenant: str, run_id: str, rows: Sequence[TargetFingerprint]
    ) -> None:
        values = [(tenant, run_id, r.entity, r.key, r.fingerprint, r.line) for r in rows]
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(_DELETE_FINGERPRINTS, (tenant, run_id))
                for value in values:
                    await conn.execute(_INSERT_FINGERPRINT, value)
        except OperationalError as error:
            raise _unavailable("target_fingerprints", error) from None

    async def find_target_fingerprints(
        self, tenant: str, run_id: str, entity: str | None = None
    ) -> list[TargetFingerprint]:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_FINGERPRINTS, (tenant, run_id, entity, entity))
                found = await cursor.fetchall()
        except OperationalError as error:
            raise _unavailable("target_fingerprints", error) from None
        return [TargetFingerprint(entity=e, key=k, fingerprint=f, line=n) for e, k, f, n in found]

    # A retried classification replaces the run's items whole (ADR-056).
    async def save_reconcile_items(
        self, tenant: str, run_id: str, items: Sequence[ReconcileItem]
    ) -> None:
        rows = [
            (tenant, run_id, i.entity, i.key, i.classification, Jsonb(i.model_dump(mode="json")))
            for i in items
        ]
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(_DELETE_RECONCILE, (tenant, run_id))
                for row in rows:
                    await conn.execute(_INSERT_RECONCILE, row)
        except OperationalError as error:
            raise _unavailable("reconcile_items", error) from None

    async def answer_reconcile_items(
        self, tenant: str, run_id: str, answers: Sequence[ReconcileAnswer]
    ) -> None:
        try:
            async with self._pool.connection() as conn, conn.transaction():
                for a in answers:
                    given = Jsonb({"choice": a.choice, "reason": a.reason, "by": a.by})
                    await conn.execute(_ANSWER_RECONCILE, (given, tenant, run_id, a.entity, a.key))
        except OperationalError as error:
            raise _unavailable("reconcile_items", error) from None

    async def find_reconcile_items(self, tenant: str, run_id: str) -> list[ReconcileItem]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_RECONCILE, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise _unavailable("reconcile_items", error) from None
        return [ReconcileItem.model_validate(row[0]) for row in found]

    # A human's choice replaces the run's whole set (ADR-079).
    async def save_scope_exclusions(
        self, tenant: str, run_id: str, exclusions: Sequence[ScopeExclusion]
    ) -> None:
        rows = [(tenant, run_id, e.entity, e.key, e.by, e.reason, e.at) for e in exclusions]
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(_DELETE_SCOPE, (tenant, run_id))
                for row in rows:
                    await conn.execute(_INSERT_SCOPE, row)
        except OperationalError as error:
            raise _unavailable("scope_exclusions", error) from None

    async def find_scope_exclusions(self, tenant: str, run_id: str) -> list[ScopeExclusion]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_SCOPE, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise _unavailable("scope_exclusions", error) from None
        return [ScopeExclusion(entity=e, key=k, by=b, reason=r, at=a) for e, k, b, r, a in found]

    # A retried build replaces the run's operations whole (ADR-057).
    async def save_plan_operations(
        self, tenant: str, run_id: str, operations: Sequence[PlannedOp]
    ) -> None:
        rows = [
            (tenant, run_id, o.operation_id, o.level, o.order, o.kind, o.entity, o.target,
             Jsonb(o.model_dump(mode="json")))
            for o in operations
        ]  # fmt: skip
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(_DELETE_PLAN, (tenant, run_id))
                for row in rows:
                    await conn.execute(_INSERT_PLAN, row)
        except OperationalError as error:
            raise _unavailable("plan_operations", error) from None

    async def find_plan_operations(self, tenant: str, run_id: str) -> list[PlannedOp]:
        try:
            async with self._pool.connection() as conn:
                found = await (await conn.execute(_FIND_PLAN, (tenant, run_id))).fetchall()
        except OperationalError as error:
            raise _unavailable("plan_operations", error) from None
        return [PlannedOp.model_validate(row[0]) for row in found]

    # A manifest is keyed by its hash, so saving it again writes nothing (ADR-043).
    async def save_manifest(self, manifest: Manifest) -> None:
        values = (
            manifest.manifest_hash(),
            manifest.tenant,
            manifest.run_id,
            manifest.kind,
            Jsonb(manifest.model_dump(mode="json")),
        )
        try:
            async with self._pool.connection() as conn:
                await conn.execute(_INSERT_MANIFEST, values)
        except ForeignKeyViolation:
            raise ConfigError(
                f"run {manifest.run_id} of {manifest.tenant} was never recorded"
            ) from None
        except OperationalError as error:
            raise _unavailable("manifests", error) from None

    async def find_manifest(
        self, tenant: str, run_id: str, manifest_hash: str
    ) -> tuple[Manifest, str | None] | None:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_MANIFEST, (manifest_hash, tenant, run_id))
                row = await cursor.fetchone()
        except OperationalError as error:
            raise _unavailable("manifests", error) from None
        if row is None:
            return None
        return Manifest.model_validate(row[0]), row[1]

    # The first approval is kept; approving again changes nothing.
    async def approve_manifest(
        self, tenant: str, run_id: str, manifest_hash: str, approved_by: str
    ) -> None:
        values = (approved_by, manifest_hash, tenant, run_id)
        try:
            async with self._pool.connection() as conn:
                updated = (await conn.execute(_APPROVE_MANIFEST, values)).rowcount
        except OperationalError as error:
            raise _unavailable("manifests", error) from None
        if not updated and await self.find_manifest(tenant, run_id, manifest_hash) is None:
            raise ConfigError(f"run {run_id} has no manifest {manifest_hash}")

    # Each approver's answer is kept; the manifest is approved for the gateway only when enough
    # distinct approvers approved and nobody sent it back (ADR-060). Recording again adds nothing.
    async def record_plan_approval(self, task: RecordPlanApproval) -> PlanApproval:
        rows = [(task.manifest_hash, a.by, a.choice, a.reason, a.at, list(a.acknowledged))
                for a in task.answers]  # fmt: skip
        try:
            async with self._pool.connection() as conn:
                for row in rows:
                    await conn.execute(_INSERT_APPROVAL, row)
        except ForeignKeyViolation:
            raise ConfigError(f"run {task.run_id} has no manifest {task.manifest_hash}") from None
        except OperationalError as error:
            raise _unavailable("manifest_approvals", error) from None
        approvals = [a for a in task.answers if a.choice == "approve"]
        if any(a.choice == "send_back" for a in task.answers):
            return PlanApproval(manifest_hash=task.manifest_hash, outcome="sent_back",
                                answers=task.answers)  # fmt: skip
        if len({a.by for a in approvals}) < task.approvals_required:
            raise ConfigError(f"plan {task.manifest_hash} has too few approvals to record")
        last = max(approvals, key=lambda a: a.at)
        await self.approve_manifest(task.tenant, task.run_id, task.manifest_hash, last.by)
        return PlanApproval(manifest_hash=task.manifest_hash, outcome="approved",
                            answers=task.answers)  # fmt: skip

    # The plan a re-plan is compared with: the last one approved for the same tenant, source
    # and target in another run.
    async def find_last_approved_plan(
        self, tenant: str, source: str, target: str, run_id: str
    ) -> Manifest | None:
        try:
            async with self._pool.connection() as conn:
                values = (tenant, source, target, run_id)
                row = await (await conn.execute(_LAST_APPROVED_PLAN, values)).fetchone()
        except OperationalError as error:
            raise _unavailable("manifests", error) from None
        return Manifest.model_validate(row[0]) if row else None

    async def find_output(
        self, tenant: str, run_id: str, agent: str, key: str
    ) -> JsonObject | None:
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.execute(_FIND_OUTPUT, (tenant, run_id, agent, key))
                row = await cursor.fetchone()
        except OperationalError as error:
            raise _unavailable("agent_outputs", error) from None
        if row is None:
            return None
        output: JsonObject = row[0]
        return output

    # output is a supervisor's plan: it says whether an agent or the catalog fallback made it.
    async def save_output(
        self, tenant: str, run_id: str, agent: str, key: str, output: JsonObject
    ) -> None:
        digest = sha256_digest(canonical_json(output))
        values = (
            tenant, run_id, agent, key, output.get("source"), output.get("reason"), Jsonb(output),
            digest,
        )  # fmt: skip
        try:
            async with self._pool.connection() as conn, conn.transaction():
                if (await conn.execute(_INSERT_OUTPUT, values)).rowcount:
                    return
                stored = await (await conn.execute(_FIND_OUTPUT, values[:4])).fetchone()
        except OperationalError as error:
            raise _unavailable("agent_outputs", error) from None
        if stored is None or stored[1] != digest:
            raise RunConflictError(f"{agent} {key} of run {run_id} stored another output")
