from collections.abc import Iterable, Mapping, Sequence

from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.human import HumanAnswer
from urmp_contracts.manifests import Manifest, ManifestOperation, PlanContext, SealedDecision
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.plan_seal import OpChange, PlanDiff

from urmp_control.engines.dry_run import SENDS

# The plan manifest and its diff (doc 10, 10.4; ADR-060). Pure: the activity reads the dry run,
# the answers and the pins, and saves what this returns.
COMPARED = ("tool", "args_sha256", "body_sha256", "level")


def op_key(op: PlannedOp | ManifestOperation) -> str:
    return f"{op.entity}:{op.kind}:{op.target}"


def sealed_decisions(answers: Iterable[HumanAnswer]) -> tuple[SealedDecision, ...]:
    found = [
        SealedDecision(id=a.key, kind=a.kind, choice=a.choice, by=a.by, at=a.at, reason=a.reason)
        for a in answers
        if a.kind != "plan"
    ]
    return tuple(sorted(found, key=lambda d: d.id))


# What would create, update or delete, sorted by id, each with what it does and the operations
# it waits for; None when nothing would be written.
def seal_plan(
    tenant: str,
    run_id: str,
    ops: Sequence[PlannedOp],
    results: Sequence[OpDryRun],
    context: PlanContext,
) -> Manifest | None:
    by_id = {op.operation_id: op for op in ops}
    sends = {r.operation_id: r for r in results if r.would in SENDS}
    sealed = []
    for op_id in sorted(sends):
        r, op = sends[op_id], by_id[op_id]
        if r.tool is None or r.args_sha256 is None:
            continue
        sealed.append(ManifestOperation(
            operation_id=op_id, tool=r.tool, args_sha256=r.args_sha256, level=op.level,
            entity=op.entity, kind=op.kind, target=op.target, body_sha256=r.body_sha256,
            depends_on=tuple(sorted({e.before for e in op.after if e.before in sends})),
        ))  # fmt: skip
    if not sealed:
        return None
    return Manifest(tenant=tenant, run_id=run_id, kind="plan", operations=tuple(sealed),
                    plan=context)  # fmt: skip


def _by_key(manifest: Manifest) -> dict[str, ManifestOperation]:
    return {op_key(op): op for op in manifest.operations}


def _depends(op: ManifestOperation, keys: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(sorted(keys[d] for d in op.depends_on or () if d in keys))


# Operation ids belong to their run, so a re-plan is matched with the last approved plan by what
# each operation does, and its dependencies by what they do.
def plan_diff(old: Manifest | None, new: Manifest) -> PlanDiff:
    now = _by_key(new)
    if old is None:
        return PlanDiff(against=None, added=tuple(sorted(now)))
    before = _by_key(old)
    old_keys = {op.operation_id: k for k, op in before.items()}
    new_keys = {op.operation_id: k for k, op in now.items()}
    changed: list[OpChange] = []
    for key in sorted(set(now) & set(before)):
        a, b = before[key], now[key]
        fields = [f for f in COMPARED if getattr(a, f) != getattr(b, f)]
        if _depends(a, old_keys) != _depends(b, new_keys):
            fields.append("depends_on")
        if fields:
            changed.append(OpChange(key=key, fields=tuple(fields)))
    common = len(set(now) & set(before))
    return PlanDiff(
        against=old.manifest_hash(),
        added=tuple(sorted(set(now) - set(before))),
        removed=tuple(sorted(set(before) - set(now))),
        changed=tuple(changed),
        unchanged=common - len(changed),
    )
