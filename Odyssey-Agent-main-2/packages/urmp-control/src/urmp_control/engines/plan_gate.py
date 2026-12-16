from collections import Counter
from collections.abc import Iterable, Sequence

from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.human import HumanAnswer
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.plan_seal import PlanSummary
from urmp_contracts.waves import WavesSummary

from urmp_control.engines.dry_run import SENDS

# The plan's summary for the approval screen (doc 10, 10.6; ADR-062). Pure.


def plan_summary(
    ops: Sequence[PlannedOp],
    results: Sequence[OpDryRun],
    waves: WavesSummary | None,
    answers: Iterable[HumanAnswer],
    *,
    checklist_blocking: int,
    deferred: Sequence[str],
    excluded: Sequence[str],
    manifest_hash: str,
) -> PlanSummary:
    by_id = {op.operation_id: op for op in ops}
    sent = [by_id[r.operation_id] for r in results if r.would in SENDS]
    blocked = sum(1 for r in results if r.would not in SENDS and r.would.value != "noop")
    lanes = waves.repositories if waves else ()
    decisions = sum(1 for a in answers if a.kind == "decision")
    return PlanSummary(
        operations=len(sent),
        levels=tuple(sorted({op.level for op in sent})),
        waves=len({op.wave for op in sent if op.wave}),
        lanes=dict(sorted(Counter(lane.lane for lane in lanes).items())),
        human_decisions=decisions,
        checklist_blocking=checklist_blocking,
        status={
            "ready": len(sent),
            "pending": sum(lane.emulated for lane in lanes) + len(deferred),
            "kept": len(excluded),
            "blocked": blocked + sum(lane.gap for lane in lanes),
            "human": decisions,
        },
        manifest_hash=manifest_hash,
    )
