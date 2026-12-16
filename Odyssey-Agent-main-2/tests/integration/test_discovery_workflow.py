import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from discovery_fakes import (
    CASES,
    RESERVED,
    ByScope,
    UnreadableWikis,
    agentic_pack,
    expected_by_domain,
    expected_checklist,
    expected_domains,
    expected_records,
    pack_without_rule,
    tenant_output,
    unmapping_pack,
)
from discovery_rig import (
    APPROVER,
    DENIED,
    DISCOVER_SECONDS,
    OPERATOR,
    RULE_APPROVER,
    SECOND_RULE_APPROVER,
    STARTER,
    WITH_DENIED,
    Rig,
    answer,
    default,
    discovery_answers,
    eventually,
    pending,
    rig,
    run_input,
    seed_input,
    settle,
)
from eval_rig import SkillRecordings
from extraction_rig import PACK, REPO_SKILL, TENANT, target_ref
from github_replay import GitHubTarget
from llm_fakes import Scripted
from rule_fakes import AT, RESERVED_SIGNATURE, approve_rule, judged, library_rule
from temporalio.client import (
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowUpdateFailedError,
)
from temporalio.exceptions import ApplicationError
from temporalio.worker import Replayer
from urmp_contracts.dry_run import OpDryRun
from urmp_contracts.envelopes import WouldAction
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.human import (
    Abort,
    AnswerChecklist,
    ApprovePlan,
    ApproveRule,
    Decision,
    Pause,
    Resume,
    RoleGrants,
)
from urmp_contracts.manifests import Manifest
from urmp_contracts.org_dag import PlannedOp
from urmp_contracts.reconcile import source_decision_id
from urmp_contracts.rule_scenarios import ChosenScenario, load_scenarios
from urmp_contracts.rule_validation import (
    ApproveRuleVersion,
    ApproveScenario,
    PromoteRuleInput,
    RevalidateRuleInput,
    ValidateRuleInput,
    ValidationReport,
    validation_run_id,
    validation_workflow_id,
)
from urmp_contracts.rules import RuleRef, RuleValidation
from urmp_contracts.runs import RunRecord, pinned_pack
from urmp_contracts.settings import PlanSettings
from urmp_contracts.target_snapshot import SnapshotEntry
from urmp_control.agents.entity import ENTITY_AGENT
from urmp_control.agents.prompts import get_prompt
from urmp_control.storage.rules import PostgresRuleStore
from urmp_control.storage.runs import PostgresRunStore
from urmp_control.temporal.rule_workflow import (
    PromoteRule,
    RevalidateRule,
    SeedRules,
    ValidateRule,
)
from urmp_control.temporal.worker import (
    WORKFLOWS,
    discovery_workflow_id,
    start_discovery,
)
from urmp_control.temporal.workflows import DiscoverPlanOrg

# WF1 up to discovery on the local Temporal (doc 10, 5.1; ADR-035), on the rig in
# tests/discovery_rig.py. The topology decision gives each run its projects: the repo skill's
# eval cases, with the project the gateway denies excluded unless a test includes it.
pytestmark = pytest.mark.integration


class Throttled(SkillRecordings):
    def __init__(self, path_part: str) -> None:
        super().__init__(REPO_SKILL)
        self.path_part = path_part
        self.throttled = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.path_part in request.url.path and not self.throttled:
            self.throttled += 1
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"message": "slow"})
        return super().__call__(request)


# The whole pack on the seeded org's recordings (ADR-046, ADR-047): every domain with a skill, in
# the catalog's order, each with the sets and records its skills' eval files say.
async def test_every_source_skill_stores_what_its_extractor_finds() -> None:
    async with rig(PACK) as r:
        handle = await r.begin(run_input())
        # After discovery: the seeded status policy's producer is unknown (ADR-050), and the
        # identities a human decides (ADR-053); each is answered with its default.
        result, asked = await settle(handle)
        kinds = sorted(d.id.split(":")[1] for d in asked if not d.id.startswith("dec:source:"))
        assert kinds == ["access", "identity", "identity", "identity", "unknown"]
        # The disabled legacy-billing is a choice (ADR-070); the rig answers it with its default,
        # so it is read from the run's answers, not from what this helper saw.
        sources = [(a.key, a.choice) for a in result.answers if a.key.startswith("dec:source:")]
        assert sources == [(source_decision_id("code.repo", '["legacy-billing"]'), "metadata_only")]
        fates = sorted((link.kind, link.decision, link.method) for link in result.identities)
        assert fates == [
            ("guest", "pending_invite", "guest"),
            ("member", "pending_invite", "invite"),
            ("member", "pending_invite", "invite"),
            ("member", "pending_invite", "invite"),
            ("no_account_author", "excluded", "no_account"),
            ("unknown", "pending_invite", "unknown"),
            ("unknown", "pending_invite", "unknown"),
        ]
        guest = next(link for link in result.identities if link.kind == "guest")
        assert (guest.target.outside_collaborator, guest.target.repos) == (True, ("cart-service",))
        author = next(link for link in result.identities if link.kind == "no_account_author")
        assert (author.target.mannequin, author.commits) == (True, 23)
        # The settled links are kept for the next run; a rule's email invite is not (ADR-053).
        assert await r.rows("SELECT count(*) FROM control.identity_map") == [(4,)]
        # Effective access (ADR-054): ADO's admin groups hold every admin right and stay admin;
        # only the guest's direct permission management widens, and the default downgrades it.
        assert result.access is not None
        (wide,) = result.access.widening
        assert (wide.principal.id, wide.repositories) == (
            guest.identity_id,
            ("Checkout/cart-service",),
        )
        assert result.access.downgraded == (guest.identity_id,)
        assert result.access.matrix is not None
        assert result.access.matrix.key.endswith("/access/matrix.jsonl.gz")
        assert result.access.rules["block_force_push"] == result.access.repositories
        derived = """SELECT e.entity, count(*) FROM control.entity_sets s JOIN control.entities e
                     USING (tenant, run_id, invocation_id) WHERE s.source = 'derived'
                     GROUP BY e.entity ORDER BY e.entity"""
        stored_by_entity = dict(await r.rows(derived))
        assert set(stored_by_entity) == {
            "access_grant",
            "bypass_grant",
            "effective_access",
            "policy",
        }
        assert stored_by_entity["access_grant"] == result.access.grants
        narrowed = """SELECT record->>'role' FROM control.entities
                      WHERE entity = 'access_grant' AND record->'principal'->>'id' = %s"""
        assert await r.rows(narrowed, guest.identity_id) == [("maintain",)]
        # The target is read before anything is written (ADR-055): the rig's target is empty but
        # for its one member and GitHub's three default issue types (ADR-069), and the full pack
        # needs every target skill.
        snapshot = result.target_snapshot
        assert snapshot is not None
        assert snapshot.skipped == ()
        assert snapshot.counts == {
            "code.codeowners": 0, "code.collaborator": 0,
            "code.repo": 0, "code.ruleset": 0, "governance.custom-property": 0,
            "identity.invitation": 0, "identity.member": 1, "identity.team": 0,
            "integrations.webhook": 0, "work-tracking.issue-type": 3,
        }  # fmt: skip
        fingerprints = "SELECT entity, count(*) FROM control.target_fingerprints GROUP BY entity"
        assert sorted(await r.rows(fingerprints)) == [
            ("identity.member", 1), ("work-tracking.issue-type", 3),
        ]  # fmt: skip
        # On an empty target every desired object is absent, but for the issue types GitHub gives
        # every organization (Bug, Feature, Task): nothing asks a human (ADR-056, ADR-069).
        assert result.reconcile is not None
        assert set(result.reconcile.counts) == {"absent", "identical"}
        assert result.reconcile.counts["identical"] == 3
        absent = "SELECT count(*) FROM control.reconcile_items WHERE classification = 'absent'"
        assert await r.rows(absent) == [(result.reconcile.counts["absent"],)]
        # Every object is created; nothing is dropped (ADR-057).
        assert result.org_dag is not None
        assert {d.why for d in result.org_dag.dropped} <= {
            "needs code.repo Checkout.wiki, which the plan does not hold",
            "needs code.repo Payments.wiki, which the plan does not hold",
        }  # fmt: skip
        (investigated,) = result.unknowns
        assert (investigated.source, investigated.finding.classification) == ("agent", "extension")
        assert investigated.finding.producer == "SonarSource.sonarcloud"
        assert [d.domain for d in result.domains] == expected_domains()
        found = {d.domain: (d.sets, d.records) for d in result.domains}
        assert found == expected_by_domain()
        assert all(d.failures == () for d in result.domains)
        assert all(set(d.by_source) == {"extractor"} for d in result.domains)
        raised = sorted(item.id for d in result.domains for item in d.checklist)
        assert raised == expected_checklist() != []
        # The Org Supervisor proposed the hierarchy (ADR-045) and a domain supervisor picked
        # each domain's modes (ADR-044).
        assert result.plan_source == "agent"
        assert {d.plan_source for d in result.domains} == {"agent"}
        assert r.probe_calls() == ["ok"] * len(CASES)
        assert result.snapshot is None
        # Byte order on both sides: the database's text collation orders mixed case differently.
        extracted = (
            "SELECT record FROM control.entities e JOIN control.entity_sets s "
            "USING (tenant, run_id, invocation_id) WHERE s.source <> 'derived' "
            'ORDER BY entity_id COLLATE "C"'
        )
        stored = await r.rows(extracted)
        got, want = [row[0] for row in stored], expected_records()
        assert [r["id"] for r in got] == [r["id"] for r in want]
        assert got == want
        # The Topology Agent, the supervisors (one per domain), the investigator (a read, then
        # its finding) and the Plan Reviewer are the only model calls of a deterministic run.
        calls = "SELECT agent, count(*) FROM control.llm_calls GROUP BY agent ORDER BY agent"
        assert await r.rows(calls) == [
            ("domain_supervisor", len(expected_domains())),
            ("org_supervisor", 1),
            ("plan_reviewer", 1),
            ("target_supervisor", 1),
            ("topology_agent", 1),
            ("unknown_investigator", 2),
        ]
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        assert "-> extension by SonarSource.sonarcloud [AI]" in story


# Doc 10, 9.1's planted cases, as the target skills recorded them from the POC target (ADR-055).
async def test_the_snapshot_finds_the_planted_target_cases() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        handle = await r.begin(run_input())
        result, asked = await settle(handle)
        story = await handle.query(DiscoverPlanOrg.story)
        snapshot = result.target_snapshot
        assert snapshot is not None
        assert snapshot.artifact is not None
        assert snapshot.counts == {
            "code.codeowners": 0, "code.collaborator": 0,
            "code.repo": 2, "code.ruleset": 1, "governance.custom-property": 3,
            "identity.invitation": 0, "identity.member": 1, "identity.team": 1,
            "integrations.webhook": 0, "work-tracking.issue-type": 3,
        }  # fmt: skip
        rows = await r.deps.artifacts.rows(snapshot.artifact)
        entries = [SnapshotEntry.model_validate(row) for row in rows]
        stored = await r.rows(
            "SELECT line, entity, target_key, fingerprint FROM control.target_fingerprints "
            "ORDER BY entity, target_key"
        )
        planned_rows = [row[0] for row in await r.rows(
            "SELECT operation FROM control.plan_operations ORDER BY position"
        )]  # fmt: skip
        manifests = await r.rows(
            "SELECT manifest_hash, kind, approved_by, manifest FROM control.manifests "
            "WHERE kind = 'plan'"
        )
        approvals = await r.rows(
            "SELECT approver, choice FROM control.manifest_approvals ORDER BY approver"
        )
        assert result.dry_run is not None
        dry_rows = await r.deps.artifacts.rows(result.dry_run.artifact)
        assert result.plan is not None
        assert result.plan.manifest_hash is not None
        executed = await r.deps.execution.operations(result.plan.manifest_hash)
    by_line = sorted(stored)
    assert by_line == [(n, e.entity, e.key, e.fingerprint) for n, e in enumerate(entries)]
    by_entity = {(e.entity, e.key): e.item for e in entries}
    assert by_entity[("code.repo", '["common-lib"]')]["empty"] is False
    assert by_entity[("code.repo", '["urmp-drift-test"]')]["empty"] is True
    team = by_entity[("identity.team", '["payments"]')]
    assert team["members"] == [{"login": "contoso-user-1", "role": "maintainer"}]
    ruleset = by_entity[("code.ruleset", '["urmp-drift-test","branch",["~DEFAULT_BRANCH"],null]')]
    assert ruleset["name"] == "[urmp] main-protection"
    project = by_entity[("governance.custom-property", '["ado_project"]')]
    assert project["allowed_values"] == ["Checkout", "Payments", "Platform", "Data"]
    # Doc 10, 9.2 (ADR-056): the planted cases classified, each conflict answered by its safe
    # default. The recorded urmp_managed was written by another profile, whose description differs.
    reconciled = result.reconcile
    assert reconciled is not None
    classes = {i.label: i.classification for i in (*reconciled.asks, *reconciled.noted)}
    assert classes == {
        "identity.team:payments": "conflict",
        "code.repo:common-lib": "conflict",
        "governance.custom-property:urmp_managed": "conflict",
        "governance.custom-property:ado_project": "equivalent",
        "code.ruleset:urmp-drift-test/branch/~DEFAULT_BRANCH": "orphan",
    }
    assert {i.label: i.choice for i in reconciled.asks} == {
        "identity.team:payments": "rename_ours",
        "code.repo:common-lib": "rename_ours",
        "governance.custom-property:urmp_managed": "extend_values",
    }
    assert sum(1 for d in asked if d.id.startswith("dec:reconcile:")) == 3
    assert reconciled.counts["absent"] > 0
    # Doc 10, 10.1 (ADR-057): the answers shape the plan. The renamed team and repository are
    # created under their new names, the team's children nest under it, and only what a project
    # wiki would need is dropped (a wiki is not a repository).
    dag = result.org_dag
    assert dag is not None
    assert list(dag.levels) == ["L1", "L2", "L3", "L4", "L5", "L6", "L9"]
    assert {d.target.split(" -> ")[-1].split("/")[0] for d in dag.dropped} == {
        "Checkout.wiki", "Payments.wiki",
    }  # fmt: skip
    ops = [PlannedOp.model_validate(row) for row in planned_rows]
    assert [o.order for o in ops] == list(range(sum(dag.levels.values())))
    assert [o.level for o in ops] == sorted(o.level for o in ops)
    created = {(o.entity, o.target): o for o in ops if o.kind == "create"}
    assert ("identity.team", "payments-ado") in created
    assert ("code.repo", "common-lib-ado") in created
    assert created[("identity.team", "payments-leads")].item["parent"] == "payments-ado"
    # Doc 10, 12.3 (ADR-070): the disabled legacy-billing is a choice; its safe default is an
    # archived placeholder, archived at L6 after the rulesets; payments-api pushes its LFS.
    assert [a.key for a in result.answers if a.key.startswith("dec:source:")] == [
        source_decision_id("code.repo", '["legacy-billing"]')
    ]  # fmt: skip
    assert "1 objects need a choice before they are planned (human)" in story
    assert all(len(line) > 1 for line in story)
    legacy = sorted((o.level, o.kind) for o in ops if o.target == "legacy-billing")
    assert legacy == [(3, "create_placeholder"), (3, "set_properties"), (6, "archive")]
    assert [o.target for o in ops if o.kind == "push_lfs"] == ["payments-api"]
    # Doc 10, 12.3 L9 (ADR-076): each project's web hooks on each of its repositories, inactive,
    # waiting for their repository.
    hooks = [o for o in ops if o.entity == "integrations.webhook"]
    assert hooks
    assert {o.level for o in hooks} == {9}
    assert {o.item["active"] for o in hooks} == {False}
    assert all(o.after for o in hooks if o.item["repository"])
    # Doc 10, 10.2 (ADR-058): lanes from the pack's rules, checkout-web a wave after the
    # common-lib it embeds, and the default window for want of pipeline runs.
    waves = result.waves
    assert waves is not None
    lanes = {r.repository: r for r in waves.repositories}
    assert (lanes["Checkout/checkout-web"].wave, lanes["Checkout/checkout-web"].depends_on) == (
        2, ("Platform/common-lib",),
    )  # fmt: skip
    assert lanes["Platform/common-lib"].target == "common-lib-ado"
    assert (lanes["Payments/legacy-billing"].lane, lanes["Payments/payments-worker"].lane) == (
        "expert", "express",
    )  # fmt: skip
    assert (lanes["Checkout/cart-service"].lane, lanes["Checkout/cart-service"].decisions) == (
        "assisted", 2,
    )  # fmt: skip
    assert [w.number for w in waves.waves] == [0, 1, 2]
    assert {w.window.source for w in waves.waves} == {"default"}
    assert {f.kind for f in waves.findings} == {"quiet_window_unknown"}
    stored_waves = {o["wave"] for o in planned_rows}
    assert stored_waves == {0, 1, 2}
    # Doc 10, 10.3 (ADR-059): every write in dry run, sealed in one unapproved plan manifest whose
    # operations are exactly the writes that would send.
    dry = result.dry_run
    assert dry.operations == len(ops)
    # The disabled source is a placeholder now, so nothing is blocked (ADR-070).
    assert set(dry.would) == {"create"}
    assert dry.blocked == ()
    assert dry.conflicts == ()
    results = [OpDryRun.model_validate(row) for row in dry_rows]
    assert [o.operation_id for o in results] == [o.operation_id for o in ops]
    # Doc 10, 10.4 (ADR-060): the would-be writes sealed with what they were planned under, the
    # first plan for this source and target, approved by an approver who did not start the run.
    plan = result.plan
    assert plan is not None
    assert plan.operations == dry.would["create"]
    assert plan.diff.against is None
    assert len(plan.diff.added) == plan.operations
    ((manifest_hash, kind, approved_by, stored),) = manifests
    assert (manifest_hash, kind, approved_by) == (plan.manifest_hash, "plan", APPROVER)
    assert approvals == [(APPROVER, "approve")]
    assert result.plan_approval is not None
    assert result.plan_approval.outcome == "approved"
    sealed_manifest = Manifest.model_validate(stored)
    assert sealed_manifest.manifest_hash() == plan.manifest_hash
    sealed = {(m.operation_id, m.tool, m.args_sha256) for m in sealed_manifest.operations}
    assert sealed == {(o.operation_id, o.tool, o.args_sha256) for o in results
                      if o.would is WouldAction.CREATE}  # fmt: skip
    context = sealed_manifest.plan
    assert context is not None
    assert (context.topology, context.approvals_required) == ("A", 1)
    assert context.excluded == ("project:test1",)
    assert context.skill_pack.startswith(PACK.ref + "#sha256:")
    assert context.rules
    assert [d.id for d in context.decisions] == sorted(
        a.key for a in result.answers if a.kind != "plan"
    )
    assert context.gateway_policy.startswith("sha256:")
    # Doc 10, 10.5 (ADR-061): the review's findings, the rules' and the reviewer's; its digest is
    # sealed, and the approver acknowledged the high one.
    review = result.plan_review
    assert review is not None
    assert context.review_sha256 == review.review_sha256
    by_rule = {f.id.split(".")[0]: f for f in review.findings if f.source == "rule"}
    assert by_rule["rule:source-placeholder"].severity == "medium"
    assert by_rule["rule:widening"].severity == "high"
    assert {"rule:quiet-window", "rule:rule-gap"} <= set(by_rule)
    assert review.source == "agent"
    assert [f.id for f in review.findings if f.source == "agent"] == ["agent:1"]
    assert review.must_acknowledge() == ("rule:widening",)
    (approval,) = result.plan_approval.answers
    assert approval.acknowledged == ("rule:widening",)
    # Doc 10, 10.6 (ADR-062): the plan screen's summary, sealed with the plan.
    summary = plan.summary
    assert summary is not None
    assert (summary.operations, summary.manifest_hash) == (plan.operations, plan.manifest_hash)
    writes = {r.operation_id for r in results if r.would is WouldAction.CREATE}
    assert summary.levels == tuple(sorted({o.level for o in ops if o.operation_id in writes}))
    assert summary.lanes == {"assisted": 5, "expert": 2, "express": 1}
    assert summary.status["ready"] == plan.operations
    assert summary.status["kept"] == 1
    assert summary.human_decisions == sum(1 for a in result.answers if a.kind == "decision")
    # Doc 10, 12.1 (ADR-067): each sealed operation is stored to run, pending, with the very
    # arguments that were approved; a created repository, ruleset or team can be deleted before
    # cutover (ADR-067, ADR-078).
    assert {o.operation_id for o in executed} == {
        m.operation_id for m in sealed_manifest.operations
    }
    assert {o.status for o in executed} == {"pending"}
    by_op = {o.operation_id: o for o in ops}
    undo = {by_op[o.operation_id].entity: o.compensation.tool if o.compensation else None
            for o in executed if by_op[o.operation_id].kind == "create"}  # fmt: skip
    assert undo["code.repo"] == "github.repos.delete"
    assert undo["code.ruleset"] == "github.rulesets.delete"
    assert undo["identity.team"] == "github.teams.delete"
    put = next(o for o in executed if o.tool == "github.rulesets.put")
    assert put.compensation is not None
    assert put.compensation.args["name"] == put.args["name"]


# Deleting an existing repository needs the human's reason (doc 10, 9.2; ADR-056): without one
# the answer is refused; with one it is kept with the item.
async def test_deleting_an_existing_repository_needs_a_reason() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        handle = await r.begin(run_input())
        for _ in range(DISCOVER_SECONDS * 10):
            if (await handle.describe()).status != WorkflowExecutionStatus.RUNNING:
                break
            for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
                if "code.repo:common-lib" not in decision.question:
                    await answer(handle, decision, default(decision))
                    continue
                with pytest.raises(WorkflowUpdateFailedError) as caught:
                    await answer(handle, decision, "delete_existing")
                assert "needs a reason" in str(caught.value.cause)
                await answer(handle, decision, "delete_existing", reason="an old copy, archived")
            await asyncio.sleep(0.1)
        result = await handle.result()
        stored = await r.rows(
            "SELECT item->>'choice', item->>'reason' FROM control.reconcile_items "
            "WHERE entity = 'code.repo' AND target_key = '[\"common-lib\"]'"
        )
        assert result.dry_run is not None
        dry_rows = await r.deps.artifacts.rows(result.dry_run.artifact)
    assert stored == [("delete_existing", "an old copy, archived")]
    assert result.reconcile is not None
    (repo,) = [i for i in result.reconcile.asks if i.label == "code.repo:common-lib"]
    assert (repo.choice, repo.reason) == ("delete_existing", "an old copy, archived")
    # Doc 10, 10.3 (ADR-059): the delete would send; the import it frees the name for is a
    # create once that delete has run, with the freed name a pending precondition.
    assert result.dry_run is not None
    rows = [OpDryRun.model_validate(row) for row in dry_rows]
    common = {o.kind: o for o in rows if o.entity == "code.repo" and o.target == "common-lib"}
    assert common["delete"].would is WouldAction.DELETE
    assert common["create"].would is WouldAction.CREATE
    assert [p.check for p in common["create"].preconditions] == ["target name free"]


# Doc 10, 10.4 (ADR-060): a plan needing two approvers waits after one; the run's starter is
# refused, an approver counts once, and a send-back with its reason ends the run with the plan
# unapproved.
async def test_a_plan_waits_for_its_approvers_and_a_send_back_ends_the_run() -> None:
    second = "user:approver-2"
    roles = RoleGrants(operator=(STARTER, OPERATOR), approver=(STARTER, APPROVER, second))
    async with rig(PACK, target=GitHubTarget(planted=True), running=False,
                   approve_plans=False) as r:  # fmt: skip
        r.deps = replace(r.deps, plan=PlanSettings(approvals_required=2))
        async with r.worker():
            handle = await r.begin(run_input().model_copy(update={"roles": roles}))
            waiting = None
            for _ in range(DISCOVER_SECONDS * 10):
                for decision in await handle.query(DiscoverPlanOrg.pending_decisions):
                    await answer(handle, decision, default(decision))
                waiting = await handle.query(DiscoverPlanOrg.pending_plan)
                if waiting is not None:
                    break
                await asyncio.sleep(0.1)
            assert waiting is not None
            assert waiting.approvals_required == 2
            plan = waiting.manifest_hash

            async def approve(by: str, **more: Any) -> None:
                update = ApprovePlan(manifest_hash=plan, approver=by, **more)
                await handle.execute_update(DiscoverPlanOrg.approve_plan, update)

            with pytest.raises(WorkflowUpdateFailedError) as starter:
                await approve(STARTER)
            assert "FOUR_EYES" in str(starter.value.cause)
            # Doc 10, 10.5 (ADR-061): the review's high findings must be acknowledged.
            assert waiting.acknowledge == ("rule:widening",)
            with pytest.raises(WorkflowUpdateFailedError) as unacknowledged:
                await approve(APPROVER)
            assert "rule:widening" in str(unacknowledged.value.cause)
            await approve(APPROVER, acknowledged=waiting.acknowledge)
            still = await handle.query(DiscoverPlanOrg.pending_plan)
            assert still is not None
            assert still.approved_by == (APPROVER,)
            with pytest.raises(WorkflowUpdateFailedError) as twice:
                await approve(APPROVER, acknowledged=waiting.acknowledge)
            assert "already approved" in str(twice.value.cause)
            await approve(second, choice="send_back", reason="legacy-billing needs a decision")
            result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
            stored = await r.rows(
                "SELECT approved_at FROM control.manifests WHERE manifest_hash = %s", plan
            )
            approvals = await r.rows(
                "SELECT approver, choice FROM control.manifest_approvals ORDER BY approver"
            )
    assert result.status == "aborted"
    assert result.abort_reason == "plan sent back: legacy-billing needs a decision"
    assert result.plan_approval is not None
    assert result.plan_approval.outcome == "sent_back"
    assert stored == [(None,)]
    assert approvals == [(APPROVER, "approve"), (second, "send_back")]


# A re-plan is shown against the last approved plan for the same source and target: with
# nothing changed in between, every operation matches although the ids are new.
async def test_a_replan_is_diffed_against_the_last_approved_plan() -> None:
    async with rig(PACK, target=GitHubTarget(planted=True)) as r:
        first, _ = await settle(await r.begin(run_input()))
        second, _ = await settle(await r.begin(run_input()))
    assert first.plan is not None
    assert second.plan is not None
    assert first.plan.manifest_hash != second.plan.manifest_hash
    diff = second.plan.diff
    assert diff.against == first.plan.manifest_hash
    assert (diff.added, diff.removed, diff.changed) == ((), (), ())
    assert diff.unchanged == second.plan.operations


async def test_deterministic_discovery_of_one_skill_stores_what_the_extractor_finds() -> None:
    async with rig() as r:
        result = await r.discover(run_input())
        (code,) = result.domains
        expected = sum(len(tenant_output(case)["records"]) for case in CASES)
        assert (code.domain, code.sets, code.records, code.failures) == (
            "code",
            len(CASES),
            expected,
            (),
        )
        assert code.by_source == {"extractor": len(CASES)}
        stored = await r.rows("SELECT record FROM control.entities ORDER BY entity_id")
        want = sorted(
            (rec for case in CASES for rec in tenant_output(case)["records"]),
            key=lambda rec: str(rec["id"]),
        )
        assert [row[0] for row in stored] == want


async def test_agentic_discovery_records_prompt_model_and_llm_calls(tmp_path: Path) -> None:
    pack = agentic_pack(tmp_path)
    async with rig(pack, ByScope()) as r:
        result = await r.discover(run_input())
        (code,) = result.domains
        assert code.by_source == {"agent": len(CASES)}
        sets = await r.rows(
            "SELECT DISTINCT source, prompt_version, model_alias FROM control.entity_sets"
        )
        assert sets == [("agent", get_prompt(pack, ENTITY_AGENT).version, "fast")]
        assert await r.rows(
            "SELECT count(*) FROM control.llm_calls WHERE agent = 'entity_agent'"
        ) == [(2 * len(CASES),)]


async def test_blocked_model_falls_back_to_the_extractor_flagged(tmp_path: Path) -> None:
    blocked = Scripted(*(LlmBlockedError("guardrail") for _ in CASES))
    async with rig(agentic_pack(tmp_path), blocked) as r:
        result = await r.discover(run_input())
        (code,) = result.domains
        assert (code.by_source, code.failures) == ({"fallback": len(CASES)}, ())
        reasons = await r.rows("SELECT DISTINCT fallback_reason FROM control.entity_sets")
        assert reasons == [("LLM_BLOCKED: guardrail",)]


# Doc 10, Phase 5 exit: a retried activity resumes from the agent's checkpoint. The model is not
# asked again and no read that returned is repeated. The project scopes run in parallel, so the
# one 429 parks the endpoint (ADR-023) and the reads it refused meanwhile run again too.
async def test_throttled_read_resumes_without_repeating_model_or_tool_calls(
    tmp_path: Path,
) -> None:
    script = ByScope()
    recordings = Throttled("/wiki/wikis")
    async with rig(agentic_pack(tmp_path), script, recordings) as r:
        handle = await r.begin(run_input())
        result = await handle.result()
        assert result.domains[0].by_source == {"agent": len(CASES)}
        # The gateway's error code and Retry-After reach Temporal's retry (ADR-023).
        child = r.client.get_workflow_handle(f"{handle.id}.code")
        retried = [
            event.activity_task_started_event_attributes.last_failure.application_failure_info
            async for event in child.fetch_history_events()
            if event.HasField("activity_task_started_event_attributes")
            and event.activity_task_started_event_attributes.attempt > 1
        ]
        assert retried
        assert {info.type for info in retried} == {"RATE_LIMITED"}
        assert max(info.next_retry_delay.seconds for info in retried) == 1
        assert (recordings.throttled, len(script.calls)) == (1, 2 * len(CASES))
        for tool in ("ado.git.list_repos", "ado.wiki.list_wikis"):
            outcomes = r.discovery_calls(tool)
            assert outcomes.count("ok") == len(CASES)
            assert set(outcomes) <= {"ok", "error:RATE_LIMITED"}
        assert await r.rows(
            "SELECT count(*) FROM control.llm_calls WHERE agent = 'entity_agent'"
        ) == [(2 * len(CASES),)]


# Doc 10, 5.3 (ADR-037): a failed invocation becomes a decision. The run waits for it, and the
# other scopes are already stored.
async def test_scope_the_gateway_refuses_waits_for_a_decision_and_the_rest_complete() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        assert (decision.options, decision.default) == (("retry", "exclude"), "retry")
        assert "SCOPE_DENIED" in decision.question
        progress = await handle.query(DiscoverPlanOrg.progress)
        assert (progress.status, progress.pending_decisions, progress.failures) == (
            "awaiting_decisions",
            1,
            1,
        )
        assert progress.sets == len(CASES)
        assert await handle.query(DiscoverPlanOrg.current_level) is None
        # The run's record follows its status (doc 10, 5.4; ADR-038).
        assert await r.rows("SELECT status FROM control.runs") == [("awaiting_decisions",)]
        ack = await answer(handle, decision, "exclude")
        assert (ack.kind, ack.key, ack.choice, ack.by) == (
            "decision",
            decision.id,
            "exclude",
            APPROVER,
        )
        result = await handle.result()
        (code,) = result.domains
        assert (result.status, code.sets, code.failures) == ("completed", len(CASES), ())
        assert [s.reason for s in code.skipped if decision.id in s.reason] != []
        assert discovery_answers(result) == (ack,)
        # The plan's quiet windows leave the refused project's runs out, and say so (ADR-058).
        assert result.waves is not None
        refused = [f.detail for f in result.waves.findings if f.kind == "runs_unreadable"]
        assert refused == [f"the pipeline runs of {DENIED['project']} could not be read "
                           "(SCOPE_DENIED); its windows leave them out"]  # fmt: skip
        assert await r.rows("SELECT status, started_by FROM control.runs") == [
            ("completed", STARTER)
        ]
        # The second round plans from the stored plan; each supervisor's output and the topology
        # proposal are saved once.
        assert await r.rows(
            "SELECT agent, output_key FROM control.agent_outputs ORDER BY agent, output_key"
        ) == [
            ("domain_supervisor", "code"),
            ("org_supervisor", "org"),
            ("org_supervisor", "org-decided"),
            ("plan_reviewer", "plan:review"),
            ("target_supervisor", "target:snapshot"),
            ("topology_agent", "org"),
        ]
        # The second round finds the stored sets and reads nothing again.
        outcomes = r.discovery_calls("ado.git.list_repos")
        assert (len(outcomes), outcomes.count("error:SCOPE_DENIED")) == (len(CASES) + 1, 1)


# Doc 10, 7.4 (ADR-049): what cannot be read is a checklist item, not a decision; the run records
# it, tells it and goes on.
# Doc 10, 10.6 (ADR-062): discovery goes on past the item, and the plan gate waits for it.
async def test_an_unreadable_read_becomes_a_checklist_item_and_the_run_goes_on() -> None:
    project = CASES[0].scope["project"]
    async with rig(recordings=UnreadableWikis(project)) as r:
        handle = await r.begin(run_input())
        gate = "Plan gate (rule): waiting for blocking checklist items"
        for _ in range(DISCOVER_SECONDS * 10):
            if gate in "\n".join(await handle.query(DiscoverPlanOrg.story)):
                break
            await asyncio.sleep(0.1)
        assert await handle.query(DiscoverPlanOrg.pending_plan) is None
        (waiting,) = await handle.query(DiscoverPlanOrg.pending_checklist)
        answered = AnswerChecklist(item_id=waiting.id, answer="collected", by=OPERATOR)
        await handle.execute_update(DiscoverPlanOrg.answer_checklist, answered)
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        (code,) = result.domains
        (failure,) = code.failures
        (item,) = code.checklist
        assert (failure.code, item.id, item.blocking) == (
            "UNREADABLE",
            f"check:{failure.invocation_id}:unreadable",
            True,
        )
        assert [a.key for a in discovery_answers(result)] == [item.id]
        assert result.status == "completed"
        assert result.plan is not None
        assert result.plan.summary is not None
        assert result.plan.summary.checklist_blocking == 1
        assert await r.rows("SELECT item_id, blocking FROM control.checklist_items") == [
            (item.id, True)
        ]
        assert await r.rows("SELECT kind, item_key, role FROM control.notifications") == [
            ("checklist", item.id, "operator")
        ]


async def test_an_operator_answers_a_checklist_item_while_the_run_waits() -> None:
    project = CASES[0].scope["project"]
    async with rig(recordings=UnreadableWikis(project)) as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        assert "SCOPE_DENIED" in decision.question
        (item,) = await handle.query(DiscoverPlanOrg.pending_checklist)
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        assert "Checklist for an operator (human): 1 items, 1 blocking" in story
        by_approver = AnswerChecklist(item_id=item.id, answer="collected", by=APPROVER)
        by_operator = by_approver.model_copy(update={"by": OPERATOR})
        assert (
            await rejected(handle.execute_update(DiscoverPlanOrg.answer_checklist, by_approver))
            == "ROLE_MISSING"
        )
        ack = await handle.execute_update(DiscoverPlanOrg.answer_checklist, by_operator)
        assert (ack.kind, ack.key, ack.choice) == ("checklist", item.id, "collected")
        assert await handle.query(DiscoverPlanOrg.pending_checklist) == ()
        await answer(handle, decision, "exclude")
        result = await handle.result()
        assert [(a.kind, a.key) for a in result.answers if a.kind == "checklist"] == [
            ("checklist", item.id)
        ]
        # The domain's second round fails the same read again; the item is raised once.
        assert await r.rows("SELECT count(*) FROM control.checklist_items") == [(1,)]


# Doc 10, 8.1 (ADR-051): an item no rule maps waits in the mapping queue with its source item;
# the skill's other records are stored, each with the rules it came from, and the run goes on.
async def test_an_item_no_rule_maps_is_queued_and_the_run_goes_on(tmp_path: Path) -> None:
    async with rig(unmapping_pack(tmp_path)) as r:
        handle = await r.begin(run_input())
        # The Mapping Agent's form does not fit a repository, so its fallback leaves a gap,
        # which a human rejects by default (ADR-052).
        (asked,) = await pending(handle)
        assert (asked.id.startswith("dec:mapping:"), asked.default) == (True, "reject")
        await answer(handle, asked, "reject")
        result = await asyncio.wait_for(handle.result(), timeout=60)
        (decided,) = result.mappings
        assert (decided.status, decided.proposed.source) == ("rejected", "fallback")
        (code,) = result.domains
        assert (code.unmapped, code.mapping_failed, code.failures) == (1, 0, ())
        assert await r.rows(
            "SELECT kind, source_signature, item->>'is_disabled', status FROM control.mapping_queue"
        ) == [("unmapped", "ado.git.repository", "true", "proposed")]
        expected = sum(len(tenant_output(case)["records"]) for case in CASES)
        assert code.records == expected - 1
        assert await r.rows(
            "SELECT count(*) FROM control.entities WHERE cardinality(rules_applied) = 0"
        ) == [(0,)]
        story = "\n".join(await r.client.get_workflow_handle(
            discovery_workflow_id(TENANT, result.run_id)
        ).query(DiscoverPlanOrg.story))  # fmt: skip
        assert "mapping queue: 1 unmapped (for the Mapping Agent), 0 mapping_failed" in story


# Doc 10, 8.2 (ADR-052): with no reserved-names rule, Platform's push policy waits in the queue;
# the Mapping Agent proposes a path restriction, a human approves it, and since it is emulated
# under 0.85 confidence it becomes a pending rule.
async def test_the_mapping_agent_proposes_for_an_unmapped_item(tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        handle = await r.begin(run_input())
        result, decisions = await settle(handle)
        (asked,) = [d for d in decisions if d.id.startswith("dec:mapping:")]
        assert asked.id.startswith("dec:mapping:unm_")
        assert asked.default == "approve"
        assert "waits for sandbox validation as a pending rule" in asked.question
        (decided,) = result.mappings
        assert decided.status == "pending_rule"
        proposal = decided.proposed.proposal
        assert (proposal.lowering, proposal.confidence) == ("emulated", 0.78)
        assert proposal.proposed_ir is not None
        assert proposal.proposed_ir["blocked_paths"] == RESERVED
        assert decided.proposed.item.entity == "push_policy"
        assert await r.rows("SELECT kind, status FROM control.mapping_queue") == [
            ("unmapped", "proposed")
        ]
        # The agent read the GitHub skill of the item's domain (code), not only its prompt.
        system = r.topology.mapping_calls[0].system
        assert system is not None
        assert f"# Skill {target_ref('code.ruleset')}" in system
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        assert "-> emulated via file_path_restriction" in story
        assert f"{decided.proposed.item.id}: pending rule" in story
        # Doc 10, 10.6 (ADR-062): the pending rule is deferred by its default, and the plan
        # records it as deferred.
        (deferral,) = [d for d in decisions if d.id.startswith("dec:defer:")]
        assert deferral.default == "defer"
        (stored,) = await r.rows("SELECT manifest FROM control.manifests WHERE kind = 'plan'")
        context = Manifest.model_validate(stored[0]).plan
        assert context is not None
        assert context.deferred == (proposal.source_signature,)


# Doc 10, 11.2 (ADR-064): with an approved library rule for the push policy's exact signature,
# the rule proposes instead of the Mapping Agent; the human is still asked, with Approve
# preselected, and the approved mapping needs no sandbox run, so nothing is deferred.
async def test_an_approved_library_rule_answers_before_the_mapping_agent(tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        await approve_rule(r.pool, library_rule("rule:push.reserved-names", RESERVED_SIGNATURE))
        handle = await r.begin(run_input())
        result, decisions = await settle(handle)
        (asked,) = [d for d in decisions if d.id.startswith("dec:mapping:")]
        assert asked.default == "approve"
        assert "rule:push.reserved-names@1 from the rule library matches" in asked.question
        assert "rule:push.reserved-names@1" in asked.evidence
        (decided,) = result.mappings
        assert (decided.status, decided.proposed.source) == ("approved", "rule")
        assert decided.proposed.proposal.proposed_ir is not None
        assert decided.proposed.proposal.proposed_ir["blocked_paths"] == RESERVED
        assert r.topology.mapping_calls == []
        assert not [d for d in decisions if d.id.startswith("dec:defer:")]
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        assert "[rule rule:push.reserved-names@1, exact, 1 validations]" in story
        # Doc 10, 11.4 (ADR-066): the sealed plan pins the rule version it used.
        (stored,) = await r.rows("SELECT manifest FROM control.manifests WHERE kind = 'plan'")
        context = Manifest.model_validate(stored[0]).plan
        assert context is not None
        assert context.library_rules == ("rule:push.reserved-names@1",)


# Doc 10, 11.4 (ADR-066): the pack's seeds are stored global and each gets its validation; one
# whose prerequisites the sandbox lacks says so and waits, nothing faked.
async def test_seeding_starts_a_validation_for_each_seed() -> None:
    async with rig(PACK) as r:
        handle = await r.client.start_workflow(
            SeedRules.run, seed_input(r), id=f"seed-{r.queue}", task_queue=r.queue
        )
        seeded = await asyncio.wait_for(handle.result(), timeout=60)
        assert len(seeded.validations) == len(seeded.waiting) >= 7
        dag = next(w for w, rule in zip(seeded.validations, seeded.waiting, strict=True)
                   if rule.rule_id == "rule:seed.dag-ruleset-after-bypass-teams")  # fmt: skip
        report = await r.client.get_workflow_handle(dag, result_type=ValidationReport).result()
        assert report.status == "pending_validation"
        assert report.why is not None
        assert "the planner checks it" in report.why


async def seed_validation(r: Rig, rule_id: str) -> WorkflowHandle[Any, ValidationReport]:
    handle = await r.client.start_workflow(
        SeedRules.run, seed_input(r), id=f"seed-{r.queue}", task_queue=r.queue
    )
    seeded = await asyncio.wait_for(handle.result(), timeout=60)
    (found,) = [w for w, rule in zip(seeded.validations, seeded.waiting, strict=True)
                if rule.rule_id == rule_id]  # fmt: skip
    validation = r.client.get_workflow_handle(found, result_type=ValidationReport)
    prepared = await eventually(lambda: validation.query(ValidateRule.pending_scenario))
    await validation.execute_update(ValidateRule.approve_scenario, ApproveScenario(
        rule_id=rule_id, version=prepared.rule.version, choice="approve", by=RULE_APPROVER,
    ))  # fmt: skip
    return validation


# Doc 10, 11.4 (ADR-066): the squash-only seed lowers to a pull request rule with every
# parameter GitHub requires; its scenario shows the method it leaves out blocked, and skips the
# review case, since the rule asks for no review.
async def test_a_merge_method_seed_passes_with_the_parameters_github_requires() -> None:
    async with rig(PACK) as r:
        validation = await seed_validation(r, "rule:seed.squash-only")
        waiting = await eventually(lambda: validation.query(ValidateRule.pending_rule))
        assert [(c.case, c.result) for c in waiting.results] == [
            ("disallowed_merge_method_is_blocked", "passed"),
            ("merge_into_open_branch_is_allowed", "passed"),
        ]  # fmt: skip
        story = "\n".join(await validation.query(ValidateRule.story))
        assert "unreviewed_merge_is_blocked" not in story


# A setup step GitHub refuses runs no case: the rule is not rejected, it waits with the reason.
async def test_a_failed_setup_leaves_the_rule_waiting_for_validation() -> None:
    async with rig(PACK) as r:
        r.sandbox.refuse_rulesets = True
        validation = await seed_validation(r, "rule:seed.squash-only")
        report = await asyncio.wait_for(validation.result(), timeout=60)
        assert report.status == "pending_validation"
        assert {c.result for c in report.results} == {"not_run"}
        assert report.why is not None
        assert report.why.startswith("2 of 2 cases did not run")
        stored = await PostgresRuleStore(r.pool).get(report.rule)
        assert stored is not None
        assert stored.status == "pending_validation"
        assert r.sandbox.created == r.sandbox.deleted


# A version its cases rejected under an older pack is stored again as the next version and
# validated on its own (ADR-066); the rejected one stays as it was.
async def test_a_rejected_rule_is_validated_again_under_a_changed_pack() -> None:
    async with rig(PACK) as r:
        rule = library_rule("rule:push.again", "ado.policy.again")
        source = await judged(r.pool, rule, ["failed", "passed"])
        task = RevalidateRuleInput(
            **seed_input(r).model_dump(exclude={"workflow_id"}), workflow_id=f"again-{r.queue}",
            rule=source,
        )  # fmt: skip
        handle = await r.client.start_workflow(
            RevalidateRule.run, task, id=task.workflow_id, task_queue=r.queue
        )
        again = await asyncio.wait_for(handle.result(), timeout=60)
        assert str(again.rule) == "rule:push.again@2"
        assert again.validation is not None
        validation = r.client.get_workflow_handle(again.validation)
        prepared = await eventually(lambda: validation.query(ValidateRule.pending_scenario))
        assert prepared.rule == again.rule
        first = await PostgresRuleStore(r.pool).get(source)
        assert first is not None
        assert first.status == "rejected"


# Promotion needs the rule approved first, and leaves the global version to its own validation.
async def test_a_clean_approved_rule_is_promoted_and_validated_again() -> None:
    async with rig(PACK) as r:
        await approve_rule(r.pool, library_rule("rule:push.clean", "ado.policy.clean"))
        task = seed_input(r)
        promote = PromoteRuleInput(
            **task.model_dump(exclude={"workflow_id"}), workflow_id=f"promote-{r.queue}",
            rule=RuleRef(rule_id="rule:push.clean", version=1),
        )  # fmt: skip
        handle = await r.client.start_workflow(
            PromoteRule.run, promote, id=promote.workflow_id, task_queue=r.queue
        )
        promoted = await asyncio.wait_for(handle.result(), timeout=60)
        assert str(promoted.rule) == "rule:push.clean@2"
        assert promoted.validation is not None
        validation = r.client.get_workflow_handle(promoted.validation)
        prepared = await eventually(lambda: validation.query(ValidateRule.pending_scenario))
        assert prepared.rule == promoted.rule


# Doc 10, 11.3 (ADR-065): the approved pending rule is stored, its validation starts on its own,
# a rule approver approves the pack's scenario, and the steps run in the sandbox org: the
# restricted path is refused, another is accepted, so the rule waits for a rule approver.
async def test_a_learned_rule_is_validated_in_the_sandbox(tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        handle = await r.begin(run_input())
        result, _ = await settle(handle)
        (decided,) = result.mappings
        assert decided.status == "pending_rule"
        rule = RuleRef(rule_id=f"rule:{decided.proposed.proposal.source_signature}", version=1)
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        assert f"{rule}: validation" in story
        validation = r.client.get_workflow_handle(
            validation_workflow_id(TENANT, validation_run_id(result.run_id, rule)),
            result_type=ValidationReport,
        )
        prepared = await eventually(lambda: validation.query(ValidateRule.pending_scenario))
        assert prepared.chosen is not None
        assert (prepared.chosen.origin, prepared.chosen.scenario.id) == (
            "pack", "scenario:file_path_restriction",
        )  # fmt: skip
        stored = await PostgresRuleStore(r.pool).get(rule)
        assert stored is not None
        assert stored.status == "pending_validation"
        assert "blocked_paths" in str(stored.rule.emit)
        assert "scope" not in str(stored.rule.emit)
        await validation.execute_update(
            ValidateRule.approve_scenario,
            ApproveScenario(rule_id=rule.rule_id, version=1, choice="approve", by=RULE_APPROVER),
        )
        # Doc 10, 11.4 (ADR-066): the cases passed; a rule approver who did not approve the
        # scenario approves the rule, with its results in view.
        waiting_rule = await eventually(lambda: validation.query(ValidateRule.pending_rule))
        assert waiting_rule.status == "pending_approval"
        assert [(c.case, c.result) for c in waiting_rule.results] == [
            ("restricted_path_is_refused", "passed"), ("other_path_is_accepted", "passed"),
        ]  # fmt: skip
        same = ApproveRuleVersion(rule_id=rule.rule_id, version=1, choice="approve",
                                  by=RULE_APPROVER)  # fmt: skip
        assert await rejected(validation.execute_update(ValidateRule.approve_rule, same)) == (
            "FOUR_EYES"
        )
        await validation.execute_update(
            ValidateRule.approve_rule, same.model_copy(update={"by": SECOND_RULE_APPROVER})
        )
        report = await asyncio.wait_for(validation.result(), timeout=60)
        assert (report.status, report.decided_by, report.replaced) == (
            "approved", SECOND_RULE_APPROVER, None,
        )  # fmt: skip
        assert len(report.results) == 2
        assert r.sandbox.created == r.sandbox.deleted
        assert len(r.sandbox.created) == 1
        stored = await PostgresRuleStore(r.pool).get(rule)
        assert stored is not None
        assert (stored.status, stored.approved_by, stored.passed_validations) == (
            "approved", SECOND_RULE_APPROVER, 2,
        )  # fmt: skip
        entries = [row.entry for row in r.ledger.rows()]
        sandbox_calls = [e for e in entries if e.principal == "sandbox:rule-validator"]
        assert {e.tool for e in sandbox_calls} >= {
            "github.sandbox.create_repo", "github.rulesets.put", "github.sandbox.put_file",
            "github.sandbox.delete_repo",
        }  # fmt: skip


async def test_a_rule_approver_alone_approves_a_scenario(tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")
    async with rig(pack) as r:
        result, _ = await settle(await r.begin(run_input()))
        (decided,) = result.mappings
        rule = RuleRef(rule_id=f"rule:{decided.proposed.proposal.source_signature}", version=1)
        validation = r.client.get_workflow_handle(
            validation_workflow_id(TENANT, validation_run_id(result.run_id, rule)),
            result_type=ValidationReport,
        )
        await eventually(lambda: validation.query(ValidateRule.pending_scenario))
        by_approver = ApproveScenario(rule_id=rule.rule_id, version=1, choice="approve",
                                      by=APPROVER)  # fmt: skip
        assert await rejected(validation.execute_update(
            ValidateRule.approve_scenario, by_approver)) == "ROLE_MISSING"  # fmt: skip
        await validation.execute_update(
            ValidateRule.approve_scenario,
            by_approver.model_copy(update={"by": RULE_APPROVER, "choice": "reject",
                                           "reason": "check the scenario first"}),
        )  # fmt: skip
        report = await asyncio.wait_for(validation.result(), timeout=60)
        assert report.status == "pending_validation"
        assert report.why is not None
        assert "rejected by user:rule-approver-1" in report.why
        assert r.sandbox.created == []


async def test_holding_the_plan_for_a_pending_rule_stops_the_run(tmp_path: Path) -> None:
    pack = pack_without_rule(tmp_path, "push-policy.map.yaml", "push_policy#reserved_names")

    def hold(decision: Decision) -> str:
        return "hold" if decision.id.startswith("dec:defer:") else default(decision)

    async with rig(pack) as r:
        result, _ = await settle(await r.begin(run_input()), choose=hold)
        sealed = await r.rows("SELECT count(*) FROM control.manifests WHERE kind = 'plan'")
    assert result.status == "aborted"
    assert result.abort_reason is not None
    assert result.abort_reason.startswith("plan held for pending rules:")
    assert (result.plan, sealed) == (None, [(0,)])


# A write the gateway refuses in the dry run is a critical finding: no approval can pass it, so
# the run stops before sealing (ADR-062).
async def test_a_critical_finding_stops_the_run_before_approval() -> None:
    target = GitHubTarget(planted=True, refused=("/orgs/{org}/teams/payments-leads",))
    async with rig(PACK, target=target) as r:
        result, _ = await settle(await r.begin(run_input()))
    assert result.status == "aborted"
    assert result.abort_reason is not None
    assert result.abort_reason.startswith("the plan has critical findings: rule:refused")
    assert result.plan_review is not None
    assert result.plan_review.critical() == ("rule:refused",)
    assert result.plan is None


# The run facts map rules read are saved once, before discovery (ADR-051).
async def test_the_runs_mapping_context_is_saved_before_discovery() -> None:
    async with rig() as r:
        await r.discover(run_input())
        (saved,) = await r.rows("SELECT mapping_context FROM control.runs")
        context = saved[0]
        assert context["topology"]["topology"] == "A"
        assert context["target"]["flavor"]
        assert "dec:topology" in context["decisions"]


async def test_retry_reruns_only_what_failed_and_asks_again() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (first,) = await pending(handle)
        await answer(handle, first, "retry")
        (second,) = await pending(handle, decided=1)
        assert (first.id.endswith(":1"), second.id.endswith(":2")) == (True, True)
        await answer(handle, second, "exclude")
        result = await handle.result()
        assert [(a.key, a.choice) for a in discovery_answers(result)] == [
            (first.id, "retry"),
            (second.id, "exclude"),
        ]
        outcomes = r.discovery_calls("ado.git.list_repos")
        assert (len(outcomes), outcomes.count("error:SCOPE_DENIED")) == (len(CASES) + 2, 2)
        # Each round's domain run is its own child, so earlier rounds keep their history.
        rounds = [f"{handle.id}.code", f"{handle.id}.code.2", f"{handle.id}.code.3"]
        for child in rounds:
            await r.client.get_workflow_handle(child).describe()


async def rejected(call: Any) -> str:
    with pytest.raises(WorkflowUpdateFailedError) as caught:
        await call
    cause = caught.value.cause
    assert isinstance(cause, ApplicationError)
    return str(cause.type)


async def test_updates_are_validated_before_they_are_accepted() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        unknown = Decision(**{**decision.model_dump(), "id": "dec:none:1"})
        plan = ApprovePlan(manifest_hash="sha256:" + "7" * 64, approver=APPROVER)
        rule = ApproveRule(rule_id="rule:team-rename", version="2", by=APPROVER)
        item = AnswerChecklist(item_id="check:ssh_auth", answer="on", by=OPERATOR)
        assert [
            await rejected(answer(handle, decision, "exclude", by=OPERATOR)),
            await rejected(answer(handle, decision, "skip")),
            await rejected(answer(handle, unknown, "exclude")),
            await rejected(handle.execute_update(DiscoverPlanOrg.approve_plan, plan)),
            await rejected(handle.execute_update(DiscoverPlanOrg.approve_rule, rule)),
            await rejected(handle.execute_update(DiscoverPlanOrg.answer_checklist, item)),
        ] == [
            "ROLE_MISSING",
            "CHOICE_INVALID",
            "NOT_PENDING",
            "NOT_PENDING",
            "NOT_PENDING",
            "NOT_PENDING",
        ]
        await answer(handle, decision, "exclude")
        result = await handle.result()
        assert len(discovery_answers(result)) == 1
        # Refused by the validators: only the accepted answers are in the history.
        accepted = [
            e
            async for e in handle.fetch_history_events()
            if e.HasField("workflow_execution_update_accepted_event_attributes")
        ]
        assert len(accepted) == len(result.answers)


# Nothing times out silently: each time the durable timer fires, the open items get a
# reminder in the outbox, until they are answered.
async def test_reminders_repeat_until_the_decision_is_answered() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(reminder_seconds=1), WITH_DENIED)
        (decision,) = await pending(handle)
        sql = "SELECT kind, item_key, role, reminder FROM control.notifications ORDER BY reminder"
        for _ in range(100):
            if len(await r.rows(sql)) >= 2:
                break
            await asyncio.sleep(0.1)
        assert (await r.rows(sql))[:2] == [
            ("decision", decision.id, "approver", 1),
            ("decision", decision.id, "approver", 2),
        ]
        await answer(handle, decision, "exclude")
        assert (await handle.result()).status == "completed"


async def test_abort_ends_the_wait_with_its_reason() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        await pending(handle)
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        result = await handle.result()
        assert (result.status, result.abort_reason, discovery_answers(result)) == (
            "aborted",
            "wrong org",
            (),
        )
        assert await r.rows("SELECT status FROM control.runs") == [("aborted",)]
        assert [f.code for f in result.domains[0].failures] == ["SCOPE_DENIED"]


async def test_paused_run_starts_nothing_until_resumed() -> None:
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
        for _ in range(100):
            progress = await handle.query(DiscoverPlanOrg.progress)
            if progress.domains:
                break
            await asyncio.sleep(0.1)
        assert (progress.paused, progress.domains_done) == (True, 0)
        await asyncio.sleep(1)
        assert ((await handle.query(DiscoverPlanOrg.progress)).domains_done, r.ledger.rows()) == (
            0,
            [],
        )
        await handle.signal(DiscoverPlanOrg.resume, Resume(by=OPERATOR))
        await r.decide_topology(handle, run)
        result = await handle.result()
        assert (result.status, result.domains[0].sets) == ("completed", len(CASES))


# A round after the answers is discovery again, in the query and in the run's record (ADR-038).
async def test_round_after_the_answers_is_discovering_again() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (first,) = await pending(handle)
        await handle.signal(DiscoverPlanOrg.pause, Pause(by=OPERATOR))
        await answer(handle, first, "retry")
        for _ in range(100):
            if await r.rows("SELECT status FROM control.runs") == [("discovering",)]:
                break
            await asyncio.sleep(0.1)
        assert await r.rows("SELECT status FROM control.runs") == [("discovering",)]
        progress = await handle.query(DiscoverPlanOrg.progress)
        assert (progress.status, progress.paused) == ("discovering", True)
        await handle.signal(DiscoverPlanOrg.resume, Resume(by=OPERATOR))
        (second,) = await pending(handle, decided=1)
        await answer(handle, second, "exclude")
        assert (await handle.result()).status == "completed"


# Doc 10, Phase 5 exit, with a decision in place of the plan (Phase 10): an answer sent while
# no worker runs is applied when one returns. The sender keeps the request open until a worker
# accepts it; Temporal 1.37 cannot admit an update without a worker (ADR-037).
async def test_answer_sent_while_workers_are_down_is_applied_when_they_return() -> None:
    async with rig(running=False) as r:
        async with r.worker():
            handle = await r.begin(run_input(), WITH_DENIED)
            (decision,) = await pending(handle)
        sent = asyncio.create_task(answer(handle, decision, "exclude"))
        await asyncio.sleep(1)
        assert not sent.done()
        async with r.worker():
            ack = await sent
            result = await handle.result()
        assert (result.status, discovery_answers(result)) == ("completed", (ack,))


async def test_rerun_of_a_finished_invocation_reads_nothing_again() -> None:
    async with rig() as r:
        run = run_input()
        await r.discover(run)
        reads_before = len(r.source_rows())
        again = await r.discover(run.model_copy())
        assert again.domains[0].sets == len(CASES)
        assert len(r.source_rows()) == reads_before


async def test_run_for_another_tenant_is_refused() -> None:
    async with rig() as r:
        run = run_input().model_copy(update={"tenant": "fabrikam"})
        handle = await start_discovery(r.client, r.queue, run)
        with pytest.raises(WorkflowFailureError) as caught:
            await handle.result()
        cause = caught.value.cause.__cause__
        assert isinstance(cause, ApplicationError)
        assert cause.type == "CONFIG_INVALID"


async def test_run_input_over_the_payload_limit_is_refused_before_it_starts() -> None:
    many = tuple({"project": f"p{n:05d}"} for n in range(5000))
    async with rig() as r:
        with pytest.raises(ApplicationError, match="byte limit") as caught:
            await start_discovery(r.client, r.queue, run_input(scopes=many))
        assert caught.value.type == "PAYLOAD_TOO_LARGE"


async def test_recorded_history_replays_on_the_current_code() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), WITH_DENIED)
        (decision,) = await pending(handle)
        await answer(handle, decision, "exclude")
        await handle.result()
        history = await handle.fetch_history()
        await Replayer(workflows=WORKFLOWS, data_converter=r.client.data_converter).replay_workflow(
            history
        )
        assert DiscoverPlanOrg in WORKFLOWS


# Doc 10, 11.4 (ADR-066): a rule validated before, whose validation ended before a rule
# approver answered, goes straight to its approval on the results recorded; four-eyes holds
# against whoever approved the earlier scenario.
async def test_a_rule_left_waiting_for_approval_is_approved_on_its_own() -> None:
    async with rig(PACK) as r:
        rule = library_rule("rule:push.left", "ado.policy.left")
        ref = RuleRef(rule_id=rule.rule_id, version=1)
        store = PostgresRuleStore(r.pool)
        await store.add(rule)
        await store.set_status(ref, "pending_approval")
        earlier = "run_earlier0001"
        await PostgresRunStore(r.pool).start(RunRecord(
            tenant=TENANT, run_id=earlier, source="rule-library:contoso-poc",
            target="github:contoso-sandbox", skill_pack=pinned_pack(PACK.ref, PACK.digest),
            started_by=RULE_APPROVER, workflow_id="earlier", kind="rule_validation",
        ))  # fmt: skip
        scenario = load_scenarios(PACK.root)["file_path_restriction"]
        chosen = ChosenScenario(rule=ref, scenario=scenario, origin="pack",
                                scenario_sha256="sha256:" + "c" * 64)  # fmt: skip
        await store.save_validation_run(TENANT, earlier, chosen)
        await store.approve_validation_run(TENANT, earlier, RULE_APPROVER, AT)
        await store.record_validation(RuleValidation(
            rule_id=ref.rule_id, version=1, sandbox_run_id=earlier,
            scenario="scenario:file_path_restriction@1#restricted_path_is_refused",
            result="passed", at=AT,
        ))  # fmt: skip
        task = seed_input(r)
        validation = ValidateRuleInput(
            **task.model_dump(exclude={"workflow_id"}), workflow_id=f"resume-{r.queue}",
            rule=ref,
        )  # fmt: skip
        handle = await r.client.start_workflow(
            ValidateRule.run, validation, id=validation.workflow_id, task_queue=r.queue
        )
        waiting = await eventually(lambda: handle.query(ValidateRule.pending_rule))
        assert [(c.case, c.result) for c in waiting.results] == [
            ("restricted_path_is_refused", "passed")
        ]
        answer = ApproveRuleVersion(rule_id=ref.rule_id, version=1, choice="approve",
                                    by=RULE_APPROVER)  # fmt: skip
        assert await rejected(handle.execute_update(ValidateRule.approve_rule, answer)) == (
            "FOUR_EYES"
        )
        await handle.execute_update(
            ValidateRule.approve_rule, answer.model_copy(update={"by": SECOND_RULE_APPROVER})
        )
        report = await asyncio.wait_for(handle.result(), timeout=60)
        assert (report.status, report.decided_by) == ("approved", SECOND_RULE_APPROVER)
        assert r.sandbox.created == []
