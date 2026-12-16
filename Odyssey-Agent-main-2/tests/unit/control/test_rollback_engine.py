from typing import Any

import pytest
from urmp_contracts.errors import ConfigError
from urmp_contracts.execution import Compensation, ExecOperation
from urmp_contracts.manifests import (
    Manifest,
    ManifestOperation,
    PlanContext,
    RollbackContext,
    arguments_digest,
)
from urmp_control.engines.execution import exec_operations
from urmp_control.engines.rollback import rollback_plan, undo_id

pytestmark = pytest.mark.unit

# Doc 10, 12.4 (ADR-078): a rollback undoes what an executed plan created, from a level up, in
# reverse: what needed an object is undone before it.
RUN = "run_0007"
TEAM, GRANT, RULESET = (
    "op:run_0007:1b2e000000000000", "op:run_0007:4c4c000000000000", "op:run_0007:7f3c2a19b0c4d5e6",
)  # fmt: skip
TEAM_ARGS: dict[str, Any] = {"org": "contoso-target", "slug": "payments-leads"}
GRANT_ARGS: dict[str, Any] = {"org": "contoso-target", "slug": "payments-leads", "repos": []}
RULESET_ARGS: dict[str, Any] = {"org": "contoso-target", "scope": "payments-api",
                                "name": "[urmp] main"}  # fmt: skip
TEAM_REF: dict[str, Any] = {"org": "contoso-target", "slug": "payments-leads"}
CONTEXT = PlanContext(
    source="azure-devops:contoso-source", target="github:contoso-target",
    skill_pack="urmp-skills@0.26.0#sha256:" + "0" * 64, gateway_version="0.1.0",
    gateway_policy="sha256:" + "1" * 64,
)  # fmt: skip


def _op(op_id: str, tool: str, args: dict[str, Any], level: int, entity: str,
        after: tuple[str, ...] = ()) -> ManifestOperation:  # fmt: skip
    return ManifestOperation(operation_id=op_id, tool=tool, args_sha256=arguments_digest(args),
                             level=level, entity=entity, kind="create",
                             depends_on=after)  # fmt: skip


PLAN = Manifest(
    tenant="contoso-poc", run_id=RUN, kind="plan", plan=CONTEXT,
    operations=(
        _op(TEAM, "github.teams.put", TEAM_ARGS, 2, "identity.team"),
        _op(GRANT, "github.teams.grant_repos", GRANT_ARGS, 4, "identity.team", (TEAM,)),
        _op(RULESET, "github.rulesets.put", RULESET_ARGS, 5, "code.ruleset", (TEAM,)),
    ),
)  # fmt: skip
UNDO = {
    TEAM: Compensation(tool="github.teams.delete", args=TEAM_REF),
    RULESET: Compensation(tool="github.rulesets.delete", args=RULESET_ARGS),
}


def executed(*, created: bool = True, failed: tuple[str, ...] = ()) -> list[ExecOperation]:
    args = {TEAM: TEAM_ARGS, GRANT: GRANT_ARGS, RULESET: RULESET_ARGS}
    found = []
    for op in exec_operations(PLAN, args, UNDO):
        if op.operation_id in failed:
            found.append(op.model_copy(update={"status": "failed", "error": "PROVIDER_REJECTED"}))
        else:
            found.append(op.model_copy(update={"status": "succeeded", "output": {"ok": True},
                                               "created": created}))  # fmt: skip
    return found


def ask(from_level: int = 0) -> RollbackContext:
    return RollbackContext(
        undoes=PLAN.manifest_hash(), from_level=from_level, requested_by="user:approver-1",
        reason="target org chosen wrongly",
    )  # fmt: skip


def test_the_rollback_deletes_each_created_object_after_what_needed_it() -> None:
    found = rollback_plan(PLAN, executed(), ask())
    assert found.manifest is not None
    assert found.manifest.kind == "rollback"
    by_target = {op.target: op for op in found.manifest.operations}
    assert set(by_target) == {TEAM, RULESET}
    assert by_target[TEAM].tool == "github.teams.delete"
    # The grant needed the team but has no undo of its own; the ruleset needed it and has one.
    assert by_target[TEAM].depends_on == (undo_id(RUN, RULESET),)
    assert by_target[RULESET].depends_on == ()
    assert [k.operation_id for k in found.kept] == [GRANT]


def test_the_operations_to_run_carry_the_sealed_undo_arguments() -> None:
    found = rollback_plan(PLAN, executed(), ask())
    assert found.manifest is not None
    ops = {op.operation_id: op for op in found.operations}
    team = ops[undo_id(RUN, TEAM)]
    assert (team.tool, team.args, team.level) == ("github.teams.delete", TEAM_REF, 2)
    assert {op.manifest_hash for op in found.operations} == {found.manifest.manifest_hash()}
    assert {op.status for op in found.operations} == {"pending"}


def test_an_object_that_was_there_before_the_run_is_never_undone() -> None:
    found = rollback_plan(PLAN, executed(created=False), ask())
    assert found.manifest is None
    assert {k.why for k in found.kept if k.operation_id != GRANT} == {
        "the object was there before this run; left as it is"
    }


def test_a_rollback_from_a_level_keeps_what_came_before_it() -> None:
    found = rollback_plan(PLAN, executed(), ask(from_level=5))
    assert found.manifest is not None
    assert [op.target for op in found.manifest.operations] == [RULESET]


def test_a_failed_operation_made_nothing_to_undo() -> None:
    found = rollback_plan(PLAN, executed(failed=(RULESET,)), ask())
    assert found.manifest is not None
    assert [op.target for op in found.manifest.operations] == [TEAM]


def test_the_hash_covers_who_asked_and_why() -> None:
    first = rollback_plan(PLAN, executed(), ask()).manifest
    other = ask().model_copy(update={"reason": "another reason"})
    second = rollback_plan(PLAN, executed(), other).manifest
    assert first is not None
    assert second is not None
    assert first.manifest_hash() != second.manifest_hash()


def test_a_rollback_names_the_plan_it_undoes() -> None:
    wrong = ask().model_copy(update={"undoes": "sha256:" + "9" * 64})
    with pytest.raises(ConfigError, match="undoes the plan"):
        rollback_plan(PLAN, executed(), wrong)
