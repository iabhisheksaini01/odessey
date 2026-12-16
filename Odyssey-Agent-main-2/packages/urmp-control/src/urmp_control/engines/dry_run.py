from collections.abc import Mapping

from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import Precondition, PreconditionStatus, WouldAction
from urmp_contracts.org_dag import PlannedOp

# The dry run's rules (doc 10, 10.3; ADR-059). Pure: the activity sends the operations.
STOPS = {WouldAction.BLOCKED_PRECONDITION: "is blocked", WouldAction.CONFLICT: "is a conflict"}
SENDS = frozenset({WouldAction.CREATE, WouldAction.UPDATE, WouldAction.DELETE})


# An operation cannot run when one it waits for is blocked or a conflict.
def blocked_by(op: PlannedOp, done: Mapping[str, OpDryRun]) -> str | None:
    for edge in op.after:
        before = done.get(edge.before)
        if before is not None and before.would in STOPS:
            return f"needs {before.entity} {before.target}, which {STOPS[before.would]}"
    return None


# A human's replace deletes the existing object first, so its create, which reads the target as
# it is now, finds the name held; it is a create once the delete earlier in the plan has run.
def settle_replace(op: PlannedOp, found: OpDryRun, done: Mapping[str, OpDryRun]) -> OpDryRun:
    if found.would is not WouldAction.CONFLICT:
        return found
    deleted = any(
        (d := done.get(e.before)) is not None and d.kind == "delete" and d.target == op.target
        and d.would is WouldAction.DELETE
        for e in op.after
    )  # fmt: skip
    if not deleted:
        return found
    freed = Precondition(check="target name free", status=PreconditionStatus.PENDING,
                         detail=f"{op.target} is deleted earlier in the plan")  # fmt: skip
    return found.model_copy(update={"would": WouldAction.CREATE, "preconditions": (freed,)})
