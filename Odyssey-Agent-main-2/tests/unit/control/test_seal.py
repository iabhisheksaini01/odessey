from datetime import UTC, datetime
from typing import Any

import pytest
from urmp_contracts.digest import canonical_json, sha256_digest
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import WouldAction
from urmp_contracts.human import HumanAnswer
from urmp_contracts.manifests import Manifest, ManifestOperation, PlanContext
from urmp_contracts.org_dag import DagEdge, PlannedOp
from urmp_control.engines.seal import op_key, plan_diff, seal_plan, sealed_decisions

pytestmark = pytest.mark.unit

# Doc 10, 10.4 (ADR-060): the plan manifest seals what would be written, in id order, with the
# context it was planned under; a re-plan is compared with the last approved plan by what each
# operation does, since operation ids belong to their run.
RUN, OTHER = "run_0007", "run_0008"
DIGEST = "sha256:" + "a" * 64
AT = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
CONTEXT = PlanContext(
    source="ado:contoso-ado", target="github:contoso-mig", topology="A",
    excluded=("project:test1",), skill_pack="urmp-skills@0.21.0#" + DIGEST,
    rules=("map:ado__canonical/policy#min_reviewers@1.12.0",),
    gateway_version="0.1.0", gateway_policy=DIGEST, approvals_required=1,
)  # fmt: skip


def op_id(run: str, n: int) -> str:
    return f"op:{run}:{n:016x}"


def planned(n: int, target: str, *after: int, run: str = RUN, level: int = 3) -> PlannedOp:
    edges = tuple(DagEdge(before=op_id(run, b), type="reference", why="w") for b in after)
    return PlannedOp(operation_id=op_id(run, n), kind="create", entity="code.repo", target=target,
                     level=level, order=n, item={}, after=edges)  # fmt: skip


def result(op: PlannedOp, would: WouldAction, args: str = "b", **more: Any) -> OpDryRun:
    sends = would in (WouldAction.CREATE, WouldAction.UPDATE)
    return OpDryRun(operation_id=op.operation_id, kind=op.kind, entity=op.entity, target=op.target,
                    would=would, tool="bulk.gei.migrate_repo" if sends else None,
                    args_sha256="sha256:" + args * 64 if sends else None,
                    body_sha256="sha256:" + "c" * 64 if sends else None, **more)  # fmt: skip


def creates(*ops: PlannedOp, run: str = RUN) -> Manifest:
    return sealed(*((op, result(op, WouldAction.CREATE)) for op in ops), run=run)


def sealed(*pairs: tuple[PlannedOp, OpDryRun], run: str = RUN) -> Manifest:
    found = seal_plan("contoso", run, [p for p, _ in pairs], [r for _, r in pairs], CONTEXT)
    assert found is not None
    return found


def test_only_what_would_send_is_sealed_in_id_order() -> None:
    a, b, c = planned(2, "api"), planned(1, "web"), planned(3, "billing")
    blocked = result(c, WouldAction.BLOCKED_PRECONDITION, detail="disabled")
    manifest = sealed((a, result(a, WouldAction.CREATE)), (b, result(b, WouldAction.CREATE)),
                      (c, blocked))  # fmt: skip
    assert [o.operation_id for o in manifest.operations] == [op_id(RUN, 1), op_id(RUN, 2)]
    assert manifest.kind == "plan"
    assert manifest.plan == CONTEXT


def test_a_sealed_operation_names_what_it_does_and_what_it_waits_for() -> None:
    team, repo = planned(1, "payments", level=2), planned(2, "api", 1)
    manifest = sealed(
        (team, result(team, WouldAction.CREATE)), (repo, result(repo, WouldAction.CREATE))
    )
    op = manifest.operations[1]
    assert (op.level, op.entity, op.kind, op.target) == (3, "code.repo", "create", "api")
    assert op.depends_on == (op_id(RUN, 1),)
    assert op.body_sha256 == "sha256:" + "c" * 64


def test_nothing_to_write_seals_nothing() -> None:
    a = planned(1, "api")
    assert seal_plan("contoso", RUN, [a], [result(a, WouldAction.NOOP)], CONTEXT) is None


def test_decisions_are_sealed_sorted_with_who_when_and_why() -> None:
    answers = [
        HumanAnswer(kind="decision", key="dec:topology", choice="A", by="user:a", at=AT),
        HumanAnswer(kind="checklist", key="chk:wiki", choice="done", by="user:o", at=AT),
        HumanAnswer(
            kind="decision",
            key="dec:reconcile:1",
            choice="delete_existing",
            by="user:a",
            at=AT,
            reason="an old copy",
        ),
    ]
    found = sealed_decisions(answers)
    assert [d.id for d in found] == ["chk:wiki", "dec:reconcile:1", "dec:topology"]
    assert found[1].reason == "an old copy"


def test_a_plan_manifest_needs_its_context_and_others_do_not_take_one() -> None:
    op = ManifestOperation(operation_id=op_id(RUN, 1), tool="github.teams.put", args_sha256=DIGEST)
    with pytest.raises(ValueError, match="plan context"):
        Manifest(tenant="contoso", run_id=RUN, kind="plan", operations=(op,))
    with pytest.raises(ValueError, match="plan context"):
        Manifest(tenant="contoso", run_id=RUN, kind="foundation", operations=(op,), plan=CONTEXT)


def test_a_foundation_manifest_hash_is_unchanged_by_the_plan_fields() -> None:
    op = ManifestOperation(operation_id=op_id(RUN, 1), tool="github.teams.put", args_sha256=DIGEST)
    manifest = Manifest(tenant="contoso", run_id=RUN, kind="foundation", operations=(op,))
    body = {"tenant": "contoso", "run_id": RUN, "kind": "foundation",
            "operations": [{"operation_id": op.operation_id, "tool": op.tool,
                            "args_sha256": DIGEST}]}  # fmt: skip
    assert manifest.manifest_hash() == sha256_digest(canonical_json(body))


def test_any_change_to_the_context_changes_the_hash() -> None:
    a = planned(1, "api")
    first = sealed((a, result(a, WouldAction.CREATE)))
    changed = first.model_copy(
        update={"plan": CONTEXT.model_copy(update={"approvals_required": 2})}
    )
    assert first.manifest_hash() != changed.manifest_hash()


def test_the_first_plan_is_all_added() -> None:
    a = planned(1, "api")
    diff = plan_diff(None, sealed((a, result(a, WouldAction.CREATE))))
    assert (diff.against, diff.added, diff.removed, diff.changed) == (None, (op_key(a),), (), ())


def test_a_replan_is_matched_by_what_each_operation_does_not_its_id() -> None:
    old_a, old_b = planned(1, "api", run=OTHER), planned(2, "web", run=OTHER)
    old = sealed(
        (old_a, result(old_a, WouldAction.CREATE)),
        (old_b, result(old_b, WouldAction.CREATE)),
        run=OTHER,
    )
    a, c = planned(5, "api"), planned(6, "billing")
    new = sealed((a, result(a, WouldAction.CREATE, args="d")), (c, result(c, WouldAction.CREATE)))
    diff = plan_diff(old, new)
    assert diff.against == old.manifest_hash()
    assert (diff.added, diff.removed) == (("code.repo:create:billing",), ("code.repo:create:web",))
    assert [(c.key, c.fields) for c in diff.changed] == [("code.repo:create:api", ("args_sha256",))]
    assert diff.unchanged == 0


def test_an_identical_replan_has_no_differences() -> None:
    old_a, a = planned(1, "api", run=OTHER), planned(9, "api")
    old = sealed((old_a, result(old_a, WouldAction.CREATE)), run=OTHER)
    diff = plan_diff(old, sealed((a, result(a, WouldAction.CREATE))))
    assert (diff.added, diff.removed, diff.changed, diff.unchanged) == ((), (), (), 1)


def test_a_changed_dependency_counts_as_a_change() -> None:
    old_t, old_a = planned(1, "payments", run=OTHER, level=2), planned(2, "api", 1, run=OTHER)
    old = sealed(
        (old_t, result(old_t, WouldAction.CREATE)),
        (old_a, result(old_a, WouldAction.CREATE)),
        run=OTHER,
    )
    t, a = planned(1, "payments", level=2), planned(2, "api")
    diff = plan_diff(
        old, sealed((t, result(t, WouldAction.CREATE)), (a, result(a, WouldAction.CREATE)))
    )
    assert [(c.key, c.fields) for c in diff.changed] == [("code.repo:create:api", ("depends_on",))]


def test_a_refused_operation_is_not_sealed_even_with_its_arguments() -> None:
    a = planned(1, "api")
    refused = OpDryRun(operation_id=a.operation_id, kind=a.kind, entity=a.entity,
                       target=a.target, would=WouldAction.BLOCKED_PRECONDITION,
                       tool="bulk.gei.migrate_repo", args_sha256=DIGEST,
                       detail="refused it (SCOPE_DENIED)")  # fmt: skip
    assert seal_plan("contoso", RUN, [a], [refused], CONTEXT) is None


def test_a_dependency_on_an_unsealed_operation_is_left_out() -> None:
    team, repo = planned(1, "payments", level=2), planned(2, "api", 1)
    manifest = sealed(
        (team, result(team, WouldAction.NOOP)), (repo, result(repo, WouldAction.CREATE))
    )
    assert manifest.operations[0].depends_on == ()


def test_the_plan_approval_itself_is_not_a_sealed_decision() -> None:
    answers = [HumanAnswer(kind="plan", key=DIGEST, choice="approve", by="user:a", at=AT)]
    assert sealed_decisions(answers) == ()


def test_a_plan_manifest_out_of_id_order_is_refused() -> None:
    first = ManifestOperation(
        operation_id=op_id(RUN, 2), tool="github.teams.put", args_sha256=DIGEST
    )
    second = ManifestOperation(
        operation_id=op_id(RUN, 1), tool="github.teams.put", args_sha256=DIGEST
    )
    with pytest.raises(ValueError, match="by id"):
        Manifest(
            tenant="contoso", run_id=RUN, kind="plan", operations=(first, second), plan=CONTEXT
        )
