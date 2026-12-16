from datetime import UTC, datetime

import pytest
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import WouldAction
from urmp_contracts.human import HumanAnswer
from urmp_contracts.lanes import Lane
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.plan_seal import PlanSummary
from urmp_contracts.waves import RepoLane, WavesSummary
from urmp_control.engines.plan_gate import plan_summary

pytestmark = pytest.mark.unit

# Doc 10, 10.6 (ADR-062): the plan's summary for the approval screen, with a count per status:
# ready writes, pending (emulated or deferred), kept in Azure DevOps, blocked, and human decisions.
RUN = "run_0007"
AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
ARTIFACT = {
    "bucket": "urmp-test",
    "key": "contoso/run_0007/plan/waves.jsonl.gz",
    "sha256": DIGEST,
    "size_bytes": 1,
    "media_type": "application/x-ndjson+gzip",
    "records": 1,
}


def op(n: int, level: int, wave: int) -> PlannedOp:
    return PlannedOp(operation_id=f"op:{RUN}:{n:016x}", kind="create", entity="code.repo",
                     target=f"repo-{n}", level=level, order=n, item={}, wave=wave)  # fmt: skip


def result(planned: PlannedOp, would: WouldAction) -> OpDryRun:
    return OpDryRun(operation_id=planned.operation_id, kind=planned.kind, entity=planned.entity,
                    target=planned.target, would=would)  # fmt: skip


def lane(name: str, kind: Lane, wave: int, emulated: int = 0, gap: int = 0) -> RepoLane:
    return RepoLane(repository=f"P/{name}", project="P", target=name, lane=kind, why="w",
                    wave=wave, emulated=emulated, gap=gap)  # fmt: skip


WAVES = WavesSummary.model_validate({
    "tenant": "contoso", "run_id": RUN, "artifact": ARTIFACT,
    "repositories": [lane("a", "express", 1).model_dump(),
                     lane("b", "assisted", 1, emulated=2).model_dump(),
                     lane("c", "expert", 2, gap=1).model_dump()],
    "waves": [],
})  # fmt: skip
OPS = [op(1, 2, 0), op(2, 3, 1), op(3, 3, 2), op(4, 5, 1)]
RESULTS = [
    result(OPS[0], WouldAction.CREATE),
    result(OPS[1], WouldAction.CREATE),
    result(OPS[2], WouldAction.BLOCKED_PRECONDITION),
    result(OPS[3], WouldAction.NOOP),
]
ANSWERS = (
    HumanAnswer(kind="decision", key="dec:topology", choice="A", by="user:a", at=AT),
    HumanAnswer(kind="decision", key="dec:access:1", choice="downgrade", by="user:a", at=AT),
    HumanAnswer(kind="checklist", key="check:wiki", choice="done", by="user:o", at=AT),
)


def summary() -> PlanSummary:
    return plan_summary(OPS, RESULTS, WAVES, ANSWERS, checklist_blocking=1,
                        deferred=("push_policy#reserved_names",), excluded=("project:test1",),
                        manifest_hash=DIGEST)  # fmt: skip


# Waves count where writes run: wave 2 holds only a blocked write, so the plan runs in one.
def test_the_summary_counts_what_the_plan_writes() -> None:
    s = summary()
    assert (s.operations, s.levels, s.waves) == (2, (2, 3), 1)
    assert s.lanes == {"assisted": 1, "expert": 1, "express": 1}
    assert (s.human_decisions, s.checklist_blocking, s.manifest_hash) == (2, 1, DIGEST)


def test_each_status_counts_its_own_things() -> None:
    assert summary().status == {
        "ready": 2,  # the two writes that would create
        "pending": 3,  # 2 emulated rules and 1 deferred rule
        "kept": 1,  # the excluded project
        "blocked": 2,  # the blocked write and the rule gap
        "human": 2,  # the two decisions
    }
