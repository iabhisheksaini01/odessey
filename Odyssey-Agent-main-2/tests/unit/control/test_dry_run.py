from typing import Any

import pytest
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import Precondition, PreconditionStatus, WouldAction
from urmp_contracts.org_dag import DagEdge, PlannedOp
from urmp_control.engines.dry_run import blocked_by, settle_replace

pytestmark = pytest.mark.unit

# Doc 10, 10.3 (ADR-059): an operation that needs a blocked or conflicting one is blocked too, an
# import after its own delete expects the name freed. Sealing what would send is ADR-060's.
RUN = "run_0007"


def op(n: int, kind: str, target: str, *after: int, entity: str = "code.repo") -> PlannedOp:
    edges = tuple(DagEdge(before=f"op:{RUN}:{b:016x}", type="reference", why="w") for b in after)
    return PlannedOp(operation_id=f"op:{RUN}:{n:016x}", kind=kind, entity=entity, target=target,
                     level=3, order=n, item={}, after=edges)  # fmt: skip


def result(planned: PlannedOp, would: WouldAction, **more: Any) -> OpDryRun:
    return OpDryRun(operation_id=planned.operation_id, kind=planned.kind, entity=planned.entity,
                    target=planned.target, would=would, **more)  # fmt: skip


def test_an_operation_waiting_on_a_blocked_one_is_blocked_with_why() -> None:
    repo, rules = op(0, "create", "legacy-billing"), op(1, "create", "legacy/[urmp] main", 0)
    done = {repo.operation_id: result(repo, WouldAction.BLOCKED_PRECONDITION)}
    assert blocked_by(rules, done) == "needs code.repo legacy-billing, which is blocked"


def test_an_operation_waiting_on_a_conflict_is_blocked_too() -> None:
    repo, rules = op(0, "create", "api"), op(1, "create", "api/[urmp] main", 0)
    done = {repo.operation_id: result(repo, WouldAction.CONFLICT)}
    assert blocked_by(rules, done) == "needs code.repo api, which is a conflict"


def test_an_operation_waiting_on_creates_is_not_blocked() -> None:
    repo, rules = op(0, "create", "api"), op(1, "create", "api/[urmp] main", 0)
    assert blocked_by(rules, {repo.operation_id: result(repo, WouldAction.CREATE)}) is None


def test_an_import_after_its_own_delete_expects_the_name_freed() -> None:
    delete, create = op(0, "delete", "common-lib"), op(1, "create", "common-lib", 0)
    found = result(create, WouldAction.CONFLICT, tool="bulk.gei.migrate_repo")
    done = {delete.operation_id: result(delete, WouldAction.DELETE)}
    settled = settle_replace(create, found, done)
    assert settled.would is WouldAction.CREATE
    assert settled.preconditions == (
        Precondition(check="target name free", status=PreconditionStatus.PENDING,
                     detail="common-lib is deleted earlier in the plan"),
    )  # fmt: skip


def test_a_conflict_without_a_delete_stays_a_conflict() -> None:
    create = op(1, "create", "common-lib")
    found = result(create, WouldAction.CONFLICT)
    assert settle_replace(create, found, {}) == found
