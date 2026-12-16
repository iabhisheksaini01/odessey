import asyncio
import base64

import pytest
from discovery_rig import (
    APPROVER,
    OPERATOR,
    Rig,
    answer,
    approved_run,
    default,
    eventually,
    execute_input,
    rig,
    run_input,
    seed_input,
)
from extraction_rig import PACK, TENANT
from github_replay import GitHubTarget
from temporalio.client import WorkflowHandle
from temporalio.testing import ActivityEnvironment
from urmp_contracts.execution import ExecuteInput, ExecutionReport, RollbackInput, RunOperation
from urmp_contracts.human import Abort, AnswerDecision, Decision
from urmp_control.temporal.execution_activities import ExecutionActivities
from urmp_control.temporal.execution_workflow import ExecuteLevels, RollbackExecution
from urmp_control.temporal.workflows import DiscoverPlanOrg
from urmp_gateway.toolboxes.github.attested import AttestedMap

pytestmark = pytest.mark.integration

# Doc 10, 12.2 (ADR-068): an approved plan run level by level, here for its teams only: the
# planted org's run renames the payments team and creates the others under the project team.
TEAMS = ("identity.team",)


async def start(r: Rig, task: ExecuteInput) -> WorkflowHandle[ExecuteLevels, ExecutionReport]:
    return await r.client.start_workflow(
        ExecuteLevels.run, task, id=task.workflow_id, task_queue=r.queue
    )


async def waiting(handle: WorkflowHandle[ExecuteLevels, ExecutionReport]) -> tuple[Decision, ...]:
    async def asked() -> tuple[Decision, ...] | None:
        return await handle.query(ExecuteLevels.pending_decisions) or None

    return await eventually(asked)


async def statuses(r: Rig, manifest_hash: str) -> dict[str, str]:
    return {o.operation_id: o.status for o in await r.deps.execution.operations(manifest_hash)}


async def test_the_plans_teams_are_created_level_by_level_and_the_rest_waits() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        handle = await start(r, task)
        report = await asyncio.wait_for(handle.result(), timeout=120)
        assert report.status == "completed"
        ops = {o.operation_id: o for o in await r.deps.execution.operations(task.manifest_hash)}
        creates = [o for o in ops.values() if o.tool == "github.teams.put"]
        assert creates
        assert {o.status for o in creates} == {"succeeded"}
        assert all(o.ledger_id for o in creates)
        assert {o["slug"] for o in target.created_teams.values()} == {
            str(o.args["slug"]) for o in creates
        }
        # A child team is created under its parent, which ran first in the same level.
        nested = [t for t in target.created_teams.values() if t["parent"] is not None]
        assert nested
        # Grants need repositories, outside this execution: they stay pending, as does all else.
        others = {o.status for o in ops.values() if o.tool != "github.teams.put"}
        assert others == {"pending"}
        by_level = {lv.level: lv for lv in report.levels}
        assert by_level[2].succeeded == len(creates)
        assert by_level[4].left_pending > 0
        story = "\n".join(await handle.query(ExecuteLevels.story))
        assert "wait for code.repo operations not run yet" in story
        # Executing again runs nothing that succeeded.
        writes = len(target.writes())
        again = await asyncio.wait_for((await start(r, task)).result(), timeout=120)
        assert again.status == "completed"
        assert len(target.writes()) == writes


async def test_a_failed_team_waits_for_a_human_who_skips_it_and_its_children() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        ops = await r.deps.execution.operations(task.manifest_hash)
        teams = [o for o in ops if o.tool == "github.teams.put"]
        parents = {str(d) for o in teams for d in o.depends_on}
        parent = next(o for o in teams if o.operation_id in parents)
        target.refuse_teams.add(str(parent.args["slug"]))
        handle = await start(r, task)
        (asked,) = await waiting(handle)
        assert asked.id == f"dec:exec:{parent.operation_id}:1"
        assert "AMBIGUOUS_WRITE" in asked.question
        await handle.execute_update(ExecuteLevels.answer_decision, AnswerDecision(
            decision_id=asked.id, choice="skip", by=APPROVER, reason="named differently",
        ))  # fmt: skip
        report = await asyncio.wait_for(handle.result(), timeout=120)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert found[parent.operation_id] == "skipped"
        children = [o.operation_id for o in teams if parent.operation_id in o.depends_on]
        assert children
        assert {found[c] for c in children} == {"skipped"}
        stored = await r.deps.execution.get(task.manifest_hash, children[0])
        assert stored is not None
        assert stored.error == f"needs {parent.operation_id}, which was skipped"


async def test_an_invitation_waiting_on_a_skipped_team_is_skipped_when_invitations_run() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        ops = {o.operation_id: o for o in await r.deps.execution.operations(task.manifest_hash)}
        invite = next(o for o in ops.values() if o.tool == "github.orgs.invite" and o.depends_on)
        team = ops[str(invite.depends_on[0])]
        target.refuse_teams.add(str(team.args["slug"]))
        handle = await start(r, task)
        (asked,) = await waiting(handle)
        await handle.execute_update(ExecuteLevels.answer_decision, AnswerDecision(
            decision_id=asked.id, choice="skip", by=APPROVER, reason="named differently",
        ))  # fmt: skip
        assert (await asyncio.wait_for(handle.result(), timeout=120)).status == "completed"
        assert (await statuses(r, task.manifest_hash))[invite.operation_id] == "pending"
        later = task.model_copy(update={"workflow_id": f"{task.workflow_id}-invitations",
                                        "entities": ("identity.invitation",)})  # fmt: skip
        invitations = await start(r, later)
        await waiting(invitations)
        await invitations.signal(ExecuteLevels.abort, Abort(reason="checked", by=OPERATOR))
        assert (await asyncio.wait_for(invitations.result(), timeout=120)).status == "aborted"
        stored = await r.deps.execution.get(task.manifest_hash, invite.operation_id)
        assert stored is not None
        assert stored.status == "skipped"
        assert stored.error == f"needs {team.operation_id}, which was skipped"


async def test_a_retried_failure_runs_again_once_the_cause_is_gone() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        ops = await r.deps.execution.operations(task.manifest_hash)
        team = next(o for o in ops if o.tool == "github.teams.put")
        target.refuse_teams.add(str(team.args["slug"]))
        handle = await start(r, task)
        (asked,) = await waiting(handle)
        target.refuse_teams.clear()
        await handle.execute_update(ExecuteLevels.answer_decision, AnswerDecision(
            decision_id=asked.id, choice="retry", by=APPROVER,
        ))  # fmt: skip
        report = await asyncio.wait_for(handle.result(), timeout=120)
        assert report.status == "completed"
        assert (await statuses(r, task.manifest_hash))[team.operation_id] == "succeeded"


async def test_a_plan_that_is_not_approved_cannot_run() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        result = await approved_run(r)
        task = execute_input(r, result, manifest_hash="sha256:" + "9" * 64)
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=60)
        assert report.status == "cannot_run"
        assert report.why is not None
        assert "has no manifest" in report.why
        typo = execute_input(r, result, entities=("identity.teams",), workflow_id="exec-typo")
        report = await asyncio.wait_for((await start(r, typo)).result(), timeout=60)
        assert (report.status, report.why) == (
            "cannot_run", "the plan has no operations of identity.teams",
        )  # fmt: skip


# A sealed plan waiting for its approver is not executed.
async def test_a_sealed_plan_waiting_for_approval_cannot_run() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True), approve_plans=False) as r:
        run = await r.begin(run_input())
        asked: set[str] = set()

        async def sealed() -> str | None:
            for decision in await run.query(DiscoverPlanOrg.pending_decisions):
                if decision.id not in asked:
                    asked.add(decision.id)
                    await answer(run, decision, default(decision), APPROVER)
            plan = await run.query(DiscoverPlanOrg.pending_plan)
            return plan.manifest_hash if plan else None

        manifest_hash = await eventually(sealed)
        fields = seed_input(r).model_dump(exclude={"workflow_id", "run_id", "pack"})
        task = ExecuteInput.model_validate({
            **fields, "run_id": run.id.split(".")[1], "pack": r.deps.pack.ref,
            "manifest_hash": manifest_hash, "workflow_id": f"exec-{manifest_hash[-8:]}",
        })  # fmt: skip
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=60)
        assert (report.status, report.why) == (
            "cannot_run", f"the plan {manifest_hash} is not approved",
        )  # fmt: skip


# A batch goes on past a failure: the rest of its round is written while the failure waits.
async def test_a_failure_does_not_stop_the_rest_of_its_batch() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, batch_size=25)
        ops = await r.deps.execution.operations(task.manifest_hash)
        first_round = sorted(o.operation_id for o in ops
                             if o.tool == "github.teams.put" and not o.depends_on)  # fmt: skip
        assert len(first_round) > 1
        first = next(o for o in ops if o.operation_id == first_round[0])
        target.refuse_teams.add(str(first.args["slug"]))
        handle = await start(r, task)
        await waiting(handle)
        found = await statuses(r, task.manifest_hash)
        assert found[first.operation_id] == "failed"
        assert {found[o] for o in first_round[1:]} == {"succeeded"}


# An activity retried after its success was recorded does not write again.
async def test_a_succeeded_operation_is_not_written_again() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        ops = await r.deps.execution.operations(task.manifest_hash)
        team = next(o for o in ops if o.tool == "github.teams.put" and not o.depends_on)
        ref = RunOperation(tenant=task.tenant, run_id=task.run_id,
                           manifest_hash=task.manifest_hash,
                           operation_id=team.operation_id)  # fmt: skip
        acts = ExecutionActivities(r.deps)
        first = await ActivityEnvironment().run(acts.execute_operation, ref)
        writes = len(target.writes())
        again = await ActivityEnvironment().run(acts.execute_operation, ref)
        assert (first.status, again.status, again.ledger_id) == (
            "succeeded", "succeeded", first.ledger_id,
        )  # fmt: skip
        assert len(target.writes()) == writes


# Doc 10, 12.3 (ADR-069): after a partial execution the next plan finds the teams it created.
# Their pending repository roles make them differ, but they are the platform's own: drift,
# reapplied by default, never a conflict renamed into a second team.
async def test_a_replan_after_a_partial_execution_keeps_the_teams_it_created() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        task = execute_input(r, await approved_run(r))
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=120)
        assert report.status == "completed"
        created = set(target.created_teams)
        again = await approved_run(r)
        assert again.reconcile is not None
        items = await r.deps.runs.find_reconcile_items(TENANT, again.run_id)
        ours = [i for i in items if i.entity == "identity.team"
                and i.label.removeprefix("identity.team:") in created]  # fmt: skip
        assert ours
        assert {i.classification for i in ours} <= {"identical", "drift"}
        assert "drift" in {i.classification for i in ours}
        assert {i.choice for i in ours if i.classification == "drift"} == {"reapply"}
        assert again.org_dag is not None
        renamed = [o for o in await r.deps.runs.find_plan_operations(TENANT, again.run_id)
                   if o.entity == "identity.team" and o.target.endswith("-ado")
                   and o.target.removesuffix("-ado") in created]  # fmt: skip
        assert renamed == []


# Doc 10, 12.3 L3 (ADR-070): each repository is a GEI job the executor starts and reads until
# it ends; the imports run side by side, and a failed one is started anew on a human's retry.
async def test_each_repository_is_imported_by_a_gei_job() -> None:
    target = GitHubTarget(planted=True)
    target.git.lfs("https://dev.azure.com/contoso-source/Payments/_git/payments-api", 3000, 1000)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("code.repo",))
        ops = await r.deps.execution.operations(task.manifest_hash)
        imports = [o for o in ops if o.tool == "bulk.gei.migrate_repo"]
        assert imports
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=120)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert {found[o.operation_id] for o in imports} == {"succeeded"}
        started = sorted(s["repositoryName"] for s in target.gei.starts)
        assert started == sorted(str(o.args["repo"]) for o in imports)
        stored = await r.deps.execution.get(task.manifest_hash, imports[0].operation_id)
        assert stored is not None
        assert stored.output is not None
        assert stored.output["state"] == "succeeded"

        # payments-api keeps two files in LFS: pushed after the import, then its default branch.
        source = "https://dev.azure.com/contoso-source/Payments/_git/payments-api"
        assert (
            target.git.remotes["https://github.com/contoso-target/payments-api.git"]
            == (target.git.remotes[source])
        )
        assert target.repo_settings["payments-api"]["default_branch"] == "develop"
        # The disabled legacy-billing is a placeholder by default: its README names the source.
        (placeholder,) = [o for o in ops if o.tool == "github.repos.create_placeholder"]
        assert found[placeholder.operation_id] == "succeeded"
        readme = base64.b64decode(target.readmes["legacy-billing"]).decode()
        assert "Payments/legacy-billing" in readme
        pushes = [o for o in ops if o.tool == "bulk.lfs.push"]
        assert [str(o.args["repo"]) for o in pushes] == ["payments-api"]
        assert found[pushes[0].operation_id] == "succeeded"


# A first import of one repository: --target leaves every other repository's operations pending.
async def test_targets_narrow_an_execution_to_the_named_objects() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("code.repo",), targets=("payments-api",))
        ops = await r.deps.execution.operations(task.manifest_hash)
        handle = await start(r, task)
        await asyncio.wait_for(handle.result(), timeout=120)
        found = await statuses(r, task.manifest_hash)
        found_manifest = await r.deps.runs.find_manifest(TENANT, task.run_id, task.manifest_hash)
        assert found_manifest is not None
        manifest = {o.operation_id: o for o in found_manifest[0].operations}
        ours = [o for o in ops if manifest[o.operation_id].target == "payments-api"
                and manifest[o.operation_id].entity == "code.repo"]  # fmt: skip
        assert ours
        assert {found[o.operation_id] for o in ours} == {"succeeded"}
        assert [s["repositoryName"] for s in target.gei.starts] == ["payments-api"]
        others = [o for o in ops if o not in ours]
        assert {found[o.operation_id] for o in others} == {"pending"}


async def test_a_failed_import_retried_by_a_human_starts_a_new_migration() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("code.repo",))
        ops = await r.deps.execution.operations(task.manifest_hash)
        failing = next(o for o in ops if o.tool == "bulk.gei.migrate_repo")
        repo = str(failing.args["repo"])
        target.gei.failing.add(repo)
        handle = await start(r, task)
        (asked,) = await waiting(handle)
        assert asked.id == f"dec:exec:{failing.operation_id}:1"
        assert "ended FAILED" in asked.question
        target.gei.failing.clear()
        target.gei.repos.discard(repo)
        await handle.execute_update(ExecuteLevels.answer_decision, AnswerDecision(
            decision_id=asked.id, choice="retry", by=APPROVER,
        ))  # fmt: skip
        report = await asyncio.wait_for(handle.result(), timeout=120)
        assert report.status == "completed"
        assert (await statuses(r, task.manifest_hash))[failing.operation_id] == "succeeded"
        assert [s["repositoryName"] for s in target.gei.starts].count(repo) == 2


# Doc 10, 12.3 L4 (ADR-071): after the repositories, each CODEOWNERS reaches the default branch
# through a pull request the platform merged, and each direct collaborator is set.
async def test_access_at_l4_lands_through_pull_requests_after_the_repositories() -> None:
    # Every recorded person attested to a login that is a member, so the owners have handles.
    logins = {f"user{n}@example.invalid": f"contoso-user-{n}" for n in range(1, 9)}
    members = {login: "member" for login in logins.values()} | {"owner-gh": "admin"}
    target = GitHubTarget(members=members)
    async with rig(PACK, target=target, attested=AttestedMap(logins, available=True)) as r:
        result = await approved_run(r)
        entities = ("code.repo", "code.codeowners", "code.collaborator")
        task = execute_input(r, result, entities=entities)
        ops = await r.deps.execution.operations(task.manifest_hash)
        files = [o for o in ops if o.tool == "github.codeowners.propose"]
        people = [o for o in ops if o.tool == "github.repos.add_collaborator"]
        assert files
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=120)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert {found[o.operation_id] for o in files + people} == {"succeeded"}
        for op in files:
            repo = str(op.args["repo"])
            branch = target.repo_settings.get(repo, {}).get("default_branch", "main")
            lines = op.args["lines"]
            assert isinstance(lines, list)
            assert target.codeowners[repo][branch].splitlines() == lines
            assert any(name == repo for name, _ in target.merged)
            assert "urmp/codeowners" not in target.codeowners[repo]
        for op in people:
            invited = target.repo_invitations[str(op.args["repo"])]
            assert str(op.args["login"]) in invited


# Doc 10, 12.3 L5 (ADR-072): the rulesets after the teams and repositories, without the required
# checks nothing reports before the pipeline rewire, with their bypass teams by id.
async def test_rulesets_at_l5_hold_no_check_and_name_bypass_teams_by_id() -> None:
    target = GitHubTarget()
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("identity.team", "code.repo", "code.ruleset"))
        ops = await r.deps.execution.operations(task.manifest_hash)
        rulesets = [o for o in ops if o.tool == "github.rulesets.put"]
        assert rulesets
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=180)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert {found[o.operation_id] for o in rulesets} == {"succeeded"}
        written = [b for place in target.rulesets.values() for b in place.values()]
        assert len(written) == len(rulesets)
        assert not any(rule["type"] == "required_status_checks"
                       for body in written for rule in body["rules"])  # fmt: skip
        actors = [a for body in written for a in body["bypass_actors"]]
        assert all(isinstance(a["actor_id"], int) for a in actors)


# Doc 10, 12.3 L6 (ADR-074): each person with an account claims the mannequin GEI made for them,
# found by the hash of its source email; a person without one has nothing to claim.
async def test_mannequins_at_l6_are_claimed_for_people_with_an_account() -> None:
    logins = {f"user{n}@example.invalid": f"contoso-user-{n}" for n in range(1, 9)}
    members = {login: "member" for login in logins.values()} | {"owner-gh": "admin"}
    target = GitHubTarget(members=members)
    target.gei.mannequins = [{"id": "M_1", "login": "mona-1", "email": "User2@Example.invalid",
                              "claimant": None}]  # fmt: skip
    async with rig(PACK, target=target, attested=AttestedMap(logins, available=True)) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("identity.mannequin",))
        ops = await r.deps.execution.operations(task.manifest_hash)
        claims = [o for o in ops if o.tool == "bulk.gei.reclaim_mannequin"]
        assert claims
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=180)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert {found[o.operation_id] for o in claims} == {"succeeded"}
        assert [c["sourceId"] for c in target.gei.claims] == ["M_1"]
        assert target.gei.claims[0]["targetId"] == "U_contoso-user-2"


# Doc 10, 12.3 L9 (ADR-076): after the repositories, each web hook subscription's webhook on each
# of its project's repositories, inactive, to the subscription's receiver with a new secret.
async def test_webhooks_at_l9_go_to_the_receivers_inactive_with_new_secrets() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result, entities=("code.repo", "integrations.webhook"))
        ops = await r.deps.execution.operations(task.manifest_hash)
        hooks = [o for o in ops if o.tool == "github.hooks.create"]
        assert hooks
        report = await asyncio.wait_for((await start(r, task)).result(), timeout=180)
        assert report.status == "completed"
        found = await statuses(r, task.manifest_hash)
        assert {found[o.operation_id] for o in hooks} == {"succeeded"}
        made = [h for place in target.webhooks.values() for h in place.values()]
        assert made
        assert {h["active"] for h in made} == {False}
        assert {h["config"]["url"] for h in made} == {"https://webhook.site/receiver"}
        assert all(not h["config"]["secret"].startswith("ref://") for h in made)
        stored = await r.deps.execution.get(task.manifest_hash, hooks[0].operation_id)
        assert stored is not None
        assert stored.output is not None
        assert str(stored.output["secret"]).startswith("secret://file/")


def rollback(task: ExecuteInput, by: str = APPROVER) -> RollbackInput:
    return RollbackInput(
        execution=task.model_copy(update={"workflow_id": f"{task.workflow_id}-rollback"}),
        requested_by=by, reason="the target org was the wrong one",
    )  # fmt: skip


# Doc 10, 12.4 (ADR-078): a rollback deletes the teams the run created, children before their
# parent, and nothing that was there before.
async def test_a_rollback_deletes_what_the_run_created_and_nothing_else() -> None:
    target = GitHubTarget(planted=True)
    async with rig(PACK, target=target) as r:
        result = await approved_run(r)
        task = execute_input(r, result)
        assert (await asyncio.wait_for((await start(r, task)).result(), timeout=120)).status == (
            "completed"
        )
        made = set(target.created_teams)
        assert made
        ask = rollback(task)
        handle = await r.client.start_workflow(
            RollbackExecution.run, ask, id=ask.execution.workflow_id, task_queue=r.queue
        )
        report = await asyncio.wait_for(handle.result(), timeout=120)
        assert report.prepared.undo == len(made)
        assert report.execution is not None
        assert report.execution.status == "completed"
        assert target.created_teams == {}
        deleted = [path for method, path in target.writes() if method == "DELETE"]
        assert sorted(p.rsplit("/", 1)[1] for p in deleted) == sorted(made)
        # A child team goes before its parent.
        order = [p.rsplit("/", 1)[1] for p in deleted]
        ops = await r.deps.execution.operations(task.manifest_hash)
        parents = {str(o.args["slug"]): o.args.get("parent") for o in ops
                   if o.tool == "github.teams.put"}  # fmt: skip
        for child, parent in parents.items():
            if parent in order and child in order:
                assert order.index(child) < order.index(parent)


async def test_only_an_approver_can_roll_back() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        result = await approved_run(r)
        ask = rollback(execute_input(r, result), by=OPERATOR)
        handle = await r.client.start_workflow(
            RollbackExecution.run, ask, id=ask.execution.workflow_id, task_queue=r.queue
        )
        report = await asyncio.wait_for(handle.result(), timeout=60)
        assert report.prepared.cannot_run == f"{OPERATOR} is not an approver of this tenant"
        assert report.execution is None
