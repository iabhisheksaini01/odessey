import asyncio
import os
import re
from pathlib import Path

import pytest
from discovery_fakes import (
    CASES,
    ByScope,
    UnreadableWikis,
    agentic_pack,
    pack_without_rule,
    unmapping_pack,
)
from discovery_rig import (
    APPROVER,
    DENIED,
    DISCOVER_SECONDS,
    OPERATOR,
    RULE_APPROVER,
    SECOND_RULE_APPROVER,
    WITH_DENIED,
    Handle,
    Rig,
    answer,
    approve_waiting_plan,
    approved_run,
    decide_domains,
    decide_foundation,
    default,
    eventually,
    execute_input,
    pending,
    rig,
    run_input,
    seed_input,
    settle,
    waiting,
)
from extraction_rig import PACK, TENANT
from github_replay import GitHubTarget
from replay_histories import HISTORIES, save
from rule_fakes import RESERVED_SIGNATURE, approve_rule, judged, library_rule
from temporalio.client import WorkflowExecutionStatus
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.execution import RollbackInput
from urmp_contracts.human import (
    Abort,
    AnswerChecklist,
    AnswerDecision,
    Decision,
    Pause,
    Resume,
)
from urmp_contracts.rule_validation import (
    ApproveRuleVersion,
    ApproveScenario,
    PromoteRuleInput,
    RevalidateRuleInput,
    ValidationReport,
    validation_run_id,
    validation_workflow_id,
)
from urmp_contracts.rules import RuleRef
from urmp_control.temporal.execution_workflow import ExecuteLevels, RollbackExecution
from urmp_control.temporal.human import APPROVE
from urmp_control.temporal.rule_workflow import (
    PromoteRule,
    RevalidateRule,
    SeedRules,
    ValidateRule,
)
from urmp_control.temporal.worker import discovery_workflow_id, start_discovery
from urmp_control.temporal.workflows import (
    ACCEPT,
    ACCEPT_ADMIN,
    APPLY,
    CATALOG,
    DOMAIN_DECISION,
    FOUNDATION_DECISION,
    OWN_ORG,
    SKIP,
    SNAPSHOT_DECISION,
    STOP,
    TOPOLOGY_DECISION,
    DiscoverPlanOrg,
)

# Records a new set of histories for the replay tests (doc 10, 5.5; ADR-039), one scenario per
# test, on the rig's contoso data. From the repo root:
#   URMP_RECORD_HISTORIES=<set> uv run pytest -m integration \
#     tests/integration/test_record_histories.py
# A set is never recorded over: a refactor must replay the histories that runs on the old code
# made, so changing them would hide exactly what the replay tests are for.
SET_ENV = "URMP_RECORD_HISTORIES"
SET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get(SET_ENV), reason=f"set {SET_ENV} to record histories"),
]


@pytest.fixture
def recorded_set() -> Path:
    name = os.environ[SET_ENV]
    if not SET_NAME.match(name):
        raise ValueError(f"{SET_ENV} must match {SET_NAME.pattern}")
    return HISTORIES / name


# A run left waiting for a decision fails the scenario rather than hangs it.
async def record(r: Rig, handle: Handle, folder: Path) -> None:
    await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
    await save(r.client, handle.id, folder)


async def test_record_completed(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input())
        await record(r, handle, recorded_set / "completed")


async def test_record_agentic(recorded_set: Path, tmp_path: Path) -> None:
    async with rig(agentic_pack(tmp_path), ByScope()) as r:
        handle = await r.begin(run_input())
        await record(r, handle, recorded_set / "agentic")


async def test_record_decision_excluded(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        await answer(handle, decision, "exclude")
        await record(r, handle, recorded_set / "excluded")


async def test_record_decision_retried(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (first,) = await pending(handle)
        await answer(handle, first, "retry")
        (second,) = await pending(handle, decided=1)
        await answer(handle, second, "exclude")
        await record(r, handle, recorded_set / "retried")


# An unreadable read raises a checklist item, answered while a decision waits (ADR-049).
async def test_record_checklist_answered(recorded_set: Path) -> None:
    async with rig(recordings=UnreadableWikis(CASES[0].scope["project"])) as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        (item,) = await handle.query(DiscoverPlanOrg.pending_checklist)
        given = AnswerChecklist(item_id=item.id, answer="collected", by=OPERATOR)
        await handle.execute_update(DiscoverPlanOrg.answer_checklist, given)
        await answer(handle, decision, "exclude")
        await record(r, handle, recorded_set / "checklist-answered")


# The full pack's unknown (the seeded status policy) is investigated and confirmed (ADR-050).
async def test_record_unknown_confirmed(recorded_set: Path) -> None:
    async with rig(PACK) as r:
        handle = await r.begin(run_input())
        await settle(handle)
        await record(r, handle, recorded_set / "unknown-confirmed")


# An item no rule maps goes to the mapping queue and the run goes on (ADR-051).
async def test_record_item_unmapped(recorded_set: Path, tmp_path: Path) -> None:
    async with rig(unmapping_pack(tmp_path)) as r:
        handle = await r.begin(run_input())
        (asked,) = await pending(handle)
        await answer(handle, asked, "reject")
        await record(r, handle, recorded_set / "item-unmapped")


# The Mapping Agent proposes for the doc's reserved-names item; a human approves (ADR-052).
async def test_record_mapping_approved(recorded_set: Path, tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        handle = await r.begin(run_input())
        await settle(handle)
        await record(r, handle, recorded_set / "mapping-approved")


# The approved pending rule is stored and validated in the sandbox: a rule approver approves
# the pack's scenario and the steps run (ADR-065). The validation is the run's child.
async def test_record_rule_validated(recorded_set: Path, tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        handle = await r.begin(run_input())
        result, _ = await settle(handle)
        (decided,) = result.mappings
        rule = RuleRef(rule_id=f"rule:{decided.proposed.proposal.source_signature}", version=1)
        validation = r.client.get_workflow_handle(
            validation_workflow_id(TENANT, validation_run_id(result.run_id, rule)),
            result_type=ValidationReport,
        )
        await eventually(lambda: validation.query(ValidateRule.pending_scenario))
        await validation.execute_update(ValidateRule.approve_scenario, ApproveScenario(
            rule_id=rule.rule_id, version=1, choice="approve", by=RULE_APPROVER))  # fmt: skip
        await eventually(lambda: validation.query(ValidateRule.pending_rule))
        approval = ApproveRuleVersion(
            rule_id=rule.rule_id, version=1, choice="approve", by=SECOND_RULE_APPROVER
        )
        await validation.execute_update(ValidateRule.approve_rule, approval)
        assert (await validation.result()).status == "approved"
        await record(r, handle, recorded_set / "rule-validated")


# The pack's seed rules are stored and each gets its own validation (ADR-066).
async def test_record_rules_seeded(recorded_set: Path) -> None:
    async with rig(PACK) as r:
        task = seed_input(r)
        handle = await r.client.start_workflow(
            SeedRules.run, task, id=task.workflow_id, task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "rules-seeded")


# An approved, tenant-free rule is promoted to global and validated again (ADR-066).
async def test_record_rule_promoted(recorded_set: Path) -> None:
    async with rig(PACK) as r:
        await approve_rule(r.pool, library_rule("rule:push.clean", "ado.policy.clean"))
        task = PromoteRuleInput(
            **seed_input(r).model_dump(exclude={"workflow_id"}), workflow_id="promote-recorded",
            rule=RuleRef(rule_id="rule:push.clean", version=1),
        )  # fmt: skip
        handle = await r.client.start_workflow(
            PromoteRule.run, task, id=f"{task.workflow_id}-{task.run_id}", task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "rule-promoted")


# A version its cases rejected under an older pack is validated again as the next (ADR-066).
async def test_record_rule_revalidated(recorded_set: Path) -> None:
    async with rig(PACK) as r:
        source = await judged(r.pool, library_rule("rule:push.again", "ado.policy.again"),
                              ["failed", "passed"])  # fmt: skip
        task = RevalidateRuleInput(
            **seed_input(r).model_dump(exclude={"workflow_id"}), workflow_id="again-recorded",
            rule=source,
        )  # fmt: skip
        handle = await r.client.start_workflow(
            RevalidateRule.run, task, id=f"{task.workflow_id}-{task.run_id}", task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "rule-revalidated")


# Doc 10, 12.2 (ADR-068): the planted run's approved plan, executed for its teams.
async def test_record_execution_completed(recorded_set: Path) -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        task = execute_input(r, await approved_run(r))
        handle = await r.client.start_workflow(
            ExecuteLevels.run, task, id=task.workflow_id, task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "execution-completed")


# Doc 10, 12.4 (ADR-078): the executed teams rolled back by an approver, children first.
async def test_record_rollback_completed(recorded_set: Path) -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        task = execute_input(r, await approved_run(r))
        done = await r.client.start_workflow(
            ExecuteLevels.run, task, id=task.workflow_id, task_queue=r.queue
        )
        await asyncio.wait_for(done.result(), timeout=DISCOVER_SECONDS)
        ask = RollbackInput(
            execution=task.model_copy(update={"workflow_id": f"{task.workflow_id}-rollback"}),
            requested_by=APPROVER, reason="the target org was the wrong one",
        )  # fmt: skip
        handle = await r.client.start_workflow(
            RollbackExecution.run, ask, id=ask.execution.workflow_id, task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "rollback-completed")


# A team GitHub refuses waits for a human, who skips it; its children are skipped too.
async def test_record_execution_skipped(recorded_set: Path) -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        task = execute_input(r, await approved_run(r))
        ops = await r.deps.execution.operations(task.manifest_hash)
        parents = {str(d) for o in ops for d in o.depends_on}
        parent = next(o for o in ops if o.tool == "github.teams.put" and o.operation_id in parents)
        target.refuse_teams.add(str(parent.args["slug"]))
        handle = await r.client.start_workflow(
            ExecuteLevels.run, task, id=task.workflow_id, task_queue=r.queue
        )

        async def asked() -> tuple[Decision, ...] | None:
            return await handle.query(ExecuteLevels.pending_decisions) or None

        (decision,) = await eventually(asked)
        await handle.execute_update(ExecuteLevels.answer_decision, AnswerDecision(
            decision_id=decision.id, choice="skip", by=APPROVER, reason="named differently",
        ))  # fmt: skip
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "execution-skipped")


# An approved library rule for the item's exact signature proposes instead of the Mapping
# Agent; a human approves it, preselected (ADR-064).
async def test_record_rule_found(recorded_set: Path, tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        await approve_rule(r.pool, library_rule("rule:push.reserved-names", RESERVED_SIGNATURE))
        handle = await r.begin(run_input())
        result, _ = await settle(handle)
        (decided,) = result.mappings
        assert (decided.status, decided.proposed.source) == ("approved", "rule")
        await record(r, handle, recorded_set / "rule-found")


# The full pack's one widening principal is given admin by a human, not downgraded (ADR-054).
async def test_record_access_accepted(recorded_set: Path) -> None:
    def accept_admin(decision: Decision) -> str:
        return ACCEPT_ADMIN if decision.id.startswith("dec:access:") else default(decision)

    async with rig(PACK) as r:
        handle = await r.begin(run_input())
        result, _ = await settle(handle, choose=accept_admin)
        assert result.access is not None
        assert result.access.downgraded == ()
        await record(r, handle, recorded_set / "access-accepted")


# The target snapshot reads the planted cases of doc 10, 9.1 (ADR-055).
async def test_record_target_planted(recorded_set: Path) -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        handle = await r.begin(run_input())
        result, _ = await settle(handle)
        assert result.target_snapshot is not None
        await record(r, handle, recorded_set / "target-planted")


# A human deletes the planted non-empty repository, with the reason it needs (ADR-056).
async def test_record_reconcile_reasoned(recorded_set: Path) -> None:
    def delete_with_reason(decision: Decision) -> str:
        return (
            "delete_existing" if "code.repo:common-lib" in decision.question else default(decision)
        )

    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        handle = await r.begin(run_input())
        for _ in range(DISCOVER_SECONDS * 10):
            if (await handle.describe()).status != WorkflowExecutionStatus.RUNNING:
                break
            for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
                if decision.id.startswith("dec:source:"):
                    continue  # the rig answers a disabled source's default (ADR-070)
                choice = delete_with_reason(decision)
                reason = "an old copy, archived" if choice == "delete_existing" else None
                await answer(handle, decision, choice, reason=reason)
            await asyncio.sleep(0.1)
        await record(r, handle, recorded_set / "reconcile-reasoned")


# Doc 10, 12.3 (ADR-070): a human imports the disabled legacy-billing, with a reason, so the plan
# enables the source for its import and disables it again.
async def test_record_source_chosen(recorded_set: Path) -> None:
    async with rig(PACK, target=GitHubTarget(planted=True), approve_plans=False) as r:
        handle = await r.begin(run_input())
        for _ in range(DISCOVER_SECONDS * 10):
            if (await handle.describe()).status != WorkflowExecutionStatus.RUNNING:
                break
            for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
                if decision.id.startswith("dec:source:"):
                    await answer(handle, decision, "enable_import", reason="its history is needed")
                else:
                    await answer(handle, decision, default(decision))
            await approve_waiting_plan(handle)
            await asyncio.sleep(0.1)
        await record(r, handle, recorded_set / "source-chosen")


# Doc 10, 12.3 L3 (ADR-070): the repositories as GEI jobs, the LFS push and the placeholder.
async def test_record_execution_imported(recorded_set: Path) -> None:
    target = GitHubTarget(planted=True)
    target.git.lfs("https://dev.azure.com/contoso-source/Payments/_git/payments-api", 3000, 1000)
    async with rig(PACK, target=target) as r:
        task = execute_input(r, await approved_run(r), entities=("code.repo",))
        handle = await r.client.start_workflow(
            ExecuteLevels.run, task, id=task.workflow_id, task_queue=r.queue
        )
        await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        await save(r.client, handle.id, recorded_set / "execution-imported")


async def test_record_reminded(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(reminder_seconds=1), WITH_DENIED)
        (decision,) = await pending(handle)
        for _ in range(100):
            if await r.rows("SELECT 1 FROM control.notifications"):
                break
            await asyncio.sleep(0.1)
        await answer(handle, decision, "exclude")
        await record(r, handle, recorded_set / "reminded")


async def test_record_aborted(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        await pending(handle)
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        await record(r, handle, recorded_set / "aborted")


async def test_record_paused(recorded_set: Path) -> None:
    async with rig() as r:
        run = run_input()
        handle = await r.client.start_workflow(
            DiscoverPlanOrg.run,
            run,
            id=discovery_workflow_id(run.tenant, run.run_id),
            task_queue=r.queue,
            start_signal="pause",
            start_signal_args=[Pause(by=OPERATOR)],
        )
        await asyncio.sleep(1)
        await handle.signal(DiscoverPlanOrg.resume, Resume(by=OPERATOR))
        await r.decide_topology(handle, run)
        await record(r, handle, recorded_set / "paused")


# Provider resolution's hard stop, answered both ways (doc 10, 6.1; ADR-040).
async def test_record_constraint_accepted(recorded_set: Path) -> None:
    async with rig() as r:
        run = run_input(accepted=())
        handle = await start_discovery(r.client, r.queue, run)
        (decision,) = await pending(handle)
        await answer(handle, decision, ACCEPT)
        await r.decide_topology(handle, run)
        await record(r, handle, recorded_set / "constraint-accepted")


async def test_record_constraint_stopped(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input(accepted=()))
        (decision,) = await pending(handle)
        await answer(handle, decision, STOP)
        await record(r, handle, recorded_set / "constraint-stopped")


# The topology decision (doc 10, 6.2; ADR-041): C with the denied project in an org of its own,
# the catalog fallback when the model cannot be reached, and an abort while the decision waits.
# A project with an org of its own is still discovered, so the denied one fails and is excluded.
async def test_record_topology_hybrid(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), {DENIED["project"]: OWN_ORG}, topology="C")
        (decision,) = await pending(handle)
        await answer(handle, decision, "exclude")
        await record(r, handle, recorded_set / "topology-hybrid")


async def test_record_topology_fallback(recorded_set: Path) -> None:
    async with rig(topology_failure=LlmBlockedError("no model")) as r:
        handle = await r.begin(run_input())
        await record(r, handle, recorded_set / "topology-fallback")


async def test_record_topology_aborted(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input())
        await waiting(handle, [TOPOLOGY_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        await record(r, handle, recorded_set / "topology-aborted")


# The target foundation (doc 10, 6.3; ADR-043): the manifest applied, and an abort while it
# waits. Every other scenario skips it, as the rig's default answer.
async def test_record_foundation_applied(recorded_set: Path) -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), foundation=APPLY)
        await record(r, handle, recorded_set / "foundation-applied")


async def test_record_foundation_aborted(recorded_set: Path) -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await waiting(handle, [FOUNDATION_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        await record(r, handle, recorded_set / "foundation-aborted")


# Bulk snapshots (doc 10, 7.1; ADR-044): the domain supervisor picks bulk, and the run's one
# snapshot decision is approved, skipped, or aborted while it waits.
async def test_record_snapshot_approved(recorded_set: Path) -> None:
    async with rig(mode="bulk") as r:
        handle = await r.begin(run_input(), snapshot=APPROVE)
        await record(r, handle, recorded_set / "snapshot-approved")


async def test_record_snapshot_skipped(recorded_set: Path) -> None:
    async with rig(mode="bulk") as r:
        handle = await r.begin(run_input(), snapshot=SKIP)
        await record(r, handle, recorded_set / "snapshot-skipped")


async def test_record_snapshot_aborted(recorded_set: Path) -> None:
    async with rig(mode="bulk") as r:
        handle = await r.begin(run_input())
        await waiting(handle, [SNAPSHOT_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="not now", by=OPERATOR))
        await record(r, handle, recorded_set / "snapshot-aborted")


# The org plan (doc 10, 7.2; ADR-045): the catalog's hierarchy chosen, a proposed skip skipped,
# and an abort while the hierarchy decision waits.
async def test_record_hierarchy_catalog(recorded_set: Path) -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await decide_domains(handle, hierarchy=CATALOG)
        await record(r, handle, recorded_set / "hierarchy-catalog")


async def test_record_domain_skipped(recorded_set: Path) -> None:
    async with rig(org_skips=("entity:code.repo",)) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await decide_domains(handle, skips={"code.repo": SKIP})
        await record(r, handle, recorded_set / "domain-skipped")


async def test_record_hierarchy_aborted(recorded_set: Path) -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await waiting(handle, [DOMAIN_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="not now", by=OPERATOR))
        await record(r, handle, recorded_set / "hierarchy-aborted")
