from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from urmp_contracts.errors import ConfigError
from urmp_contracts.execution import Compensation, ExecOperation
from urmp_contracts.ids import make_operation_id
from urmp_contracts.manifests import (
    Manifest,
    ManifestOperation,
    RollbackContext,
    arguments_digest,
)

# Doc 10, 12.4 (ADR-078): the rollback of an executed plan, as a manifest of its own. Pure: it
# reads the plan and where its operations stand, and decides what is undone and in what order.
UNDO = "undo"


@dataclass(frozen=True, slots=True)
class Kept:
    operation_id: str
    why: str


@dataclass(frozen=True, slots=True)
class RollbackPlan:
    manifest: Manifest | None
    operations: tuple[ExecOperation, ...]
    kept: tuple[Kept, ...]


def undo_id(run_id: str, operation_id: str) -> str:
    return make_operation_id(run_id=run_id, target_entity=operation_id, action=UNDO)


# Every operation that needs op, directly or through others.
def _dependents(executed: Sequence[ExecOperation]) -> dict[str, set[str]]:
    needed_by: dict[str, set[str]] = {op.operation_id: set() for op in executed}
    for op in executed:
        for dep in op.depends_on:
            needed_by.setdefault(str(dep), set()).add(op.operation_id)
    found: dict[str, set[str]] = {}
    for start in needed_by:
        seen: set[str] = set()
        todo = list(needed_by[start])
        while todo:
            current = todo.pop()
            if current not in seen:
                seen.add(current)
                todo.extend(needed_by.get(current, ()))
        found[start] = seen
    return found


def _kept_why(op: ExecOperation) -> str | None:
    if op.compensation is None:
        return f"{op.tool} has no undo"
    if not op.created:
        return "the object was there before this run; left as it is"
    return None


def rollback_plan(
    plan: Manifest, executed: Sequence[ExecOperation], context: RollbackContext
) -> RollbackPlan:
    if plan.kind != "plan" or plan.manifest_hash() != context.undoes:
        raise ConfigError("a rollback undoes the plan manifest it names")
    entities: Mapping[str, str | None] = {op.operation_id: op.entity for op in plan.operations}
    done = [op for op in executed
            if op.status == "succeeded" and op.level >= context.from_level]  # fmt: skip
    kept = tuple(Kept(op.operation_id, why) for op in done if (why := _kept_why(op)))
    undone = [(op, op.compensation) for op in done
              if _kept_why(op) is None and op.compensation is not None]  # fmt: skip
    if not undone:
        return RollbackPlan(manifest=None, operations=(), kept=kept)
    dependents = _dependents(executed)
    ids = {op.operation_id: undo_id(plan.run_id, op.operation_id) for op, _ in undone}
    manifest_ops, args = [], {}
    undo: Compensation
    for op, undo in undone:
        after = sorted(ids[d] for d in dependents[op.operation_id] if d in ids)
        manifest_ops.append(ManifestOperation(
            operation_id=ids[op.operation_id], tool=undo.tool,
            args_sha256=arguments_digest(undo.args), level=op.level,
            entity=entities.get(op.operation_id), kind=UNDO, target=op.operation_id,
            depends_on=tuple(after),
        ))  # fmt: skip
        args[ids[op.operation_id]] = undo.args
    manifest = Manifest(
        tenant=plan.tenant, run_id=plan.run_id, kind="rollback", rollback=context,
        operations=tuple(sorted(manifest_ops, key=lambda o: o.operation_id)),
    )  # fmt: skip
    manifest_hash = manifest.manifest_hash()
    operations = tuple(
        ExecOperation(
            tenant=manifest.tenant,
            run_id=manifest.run_id,
            operation_id=op.operation_id,
            manifest_hash=manifest_hash,
            level=op.level or 0,
            tool=op.tool,
            args=args[op.operation_id],
            args_sha256=op.args_sha256,
            depends_on=op.depends_on or (),
        )
        for op in manifest.operations
    )
    return RollbackPlan(manifest=manifest, operations=operations, kept=kept)
