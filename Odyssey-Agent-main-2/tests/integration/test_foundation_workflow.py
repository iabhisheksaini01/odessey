import asyncio

import pytest
from discovery_rig import (
    APPROVER,
    DISCOVER_SECONDS,
    OPERATOR,
    Rig,
    answer,
    decide_domains,
    rig,
    run_input,
    waiting,
)
from github_replay import ORG, GitHubTarget
from temporalio.client import WorkflowUpdateFailedError
from urmp_contracts.human import Abort
from urmp_control.foundation import FOUNDATION_WORKER
from urmp_control.temporal.worker import start_discovery
from urmp_control.temporal.workflows import APPLY, FOUNDATION_DECISION, SKIP, DiscoverPlanOrg

# The target foundation in WF1 (doc 10, 6.3; ADR-043), on the rig in tests/discovery_rig.py: after
# the topology decision the check plans the org baseline and the custom properties in dry run, an
# approver applies or skips the manifest, and discovery runs either way. The target fake keeps
# what is written to it; the gateway reads approved manifests from the run store.
pytestmark = pytest.mark.integration

# The scripted topology keeps every project but the denied one.
KEPT = ["Checkout", "Payments", "Platform"]


def foundation_rows(r: Rig) -> list[tuple[str, bool, str]]:
    return [
        (row.entry.tool, row.entry.dry_run, row.entry.outcome)
        for row in r.ledger.rows()
        if row.entry.principal == FOUNDATION_WORKER
    ]


async def test_the_manifest_is_one_decision_with_skip_as_its_default() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        (asked,) = await waiting(handle, [FOUNDATION_DECISION])
        assert (asked.options, asked.default) == ((SKIP, APPLY), SKIP)
        assert asked.question.startswith(f"Target foundation for {ORG}: 3 writes (sha256:")
        assert "default_repository_permission: read -> none" in asked.question
        assert "sandbox_org (missing)" in asked.question
        assert "gei_user (missing)" in asked.question
        assert len(asked.affects_operations) == 3
        assert asked.evidence
        assert r.target.writes() == []
        assert await r.rows(
            "SELECT approved_by FROM control.manifests WHERE kind = 'foundation'"
        ) == [(None,)]
        assert await r.rows("SELECT count(*) FROM control.agent_outputs") == [(1,)]


async def test_a_skipped_manifest_writes_nothing_and_discovery_runs() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), foundation=SKIP)
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.status == "completed"
        assert result.foundation is not None
        assert (result.foundation.decision, result.foundation.decided_by) == (SKIP, APPROVER)
        assert result.foundation.after is None
        assert r.target.writes() == []
        assert {dry for _, dry, _ in foundation_rows(r)} == {True}
        assert await r.rows(
            "SELECT approved_by FROM control.manifests WHERE kind = 'foundation'"
        ) == [(None,)]


async def test_an_applied_manifest_writes_the_target_and_the_check_after_finds_it_done() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), foundation=APPLY)
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.status == "completed"
        foundation = result.foundation
        assert foundation is not None
        assert foundation.after is not None
        assert (foundation.after.operations, foundation.after.manifest_hash) == ((), None)
        assert r.target.writes() == [
            ("PATCH", f"/orgs/{ORG}"),
            ("PUT", f"/orgs/{ORG}/properties/schema/ado_project"),
            ("PUT", f"/orgs/{ORG}/properties/schema/urmp_managed"),
        ]
        assert r.target.settings["default_repository_permission"] == "none"
        assert r.target.properties["ado_project"]["allowed_values"] == KEPT
        assert await r.rows(
            "SELECT manifest_hash, approved_by FROM control.manifests WHERE kind = 'foundation'"
        ) == [(foundation.report.manifest_hash, APPROVER)]
        writes = [(tool, out) for tool, dry, out in foundation_rows(r) if not dry]
        assert [tool for tool, _ in writes if _ == "ok"] == [
            "github.orgs.update_baseline",
            "github.custom_properties.put",
            "github.custom_properties.put",
        ]
        assert result.domains[0].failures == ()


async def test_a_target_already_set_up_asks_nothing() -> None:
    done = GitHubTarget(
        default_repository_permission="none",
        members_can_create_repositories=False,
        properties={
            "ado_project": {
                "property_name": "ado_project",
                "value_type": "single_select",
                "required": False,
                "default_value": None,
                "description": "Azure DevOps project the repository came from",
                "allowed_values": [*KEPT, "Data"],
                "values_editable_by": "org_actors",
            },
            "urmp_managed": {
                "property_name": "urmp_managed",
                "value_type": "true_false",
                "required": False,
                "default_value": None,
                "description": "Managed by the platform",
                "allowed_values": None,
                "values_editable_by": "org_actors",
            },
        },
    )
    async with rig(target=done) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_domains(handle)
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.foundation is not None
        assert (result.foundation.decision, result.foundation.report.manifest_hash) == (None, None)
        assert {c.id for c in result.foundation.report.open_items()} == {"sandbox_org", "gei_user"}
        assert FOUNDATION_DECISION not in {a.key for a in result.answers}
        assert await r.rows("SELECT count(*) FROM control.manifests WHERE kind = 'foundation'") == [
            (0,)
        ]


async def test_only_an_approver_answers_the_manifest() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        (asked,) = await waiting(handle, [FOUNDATION_DECISION])
        with pytest.raises(WorkflowUpdateFailedError):
            await answer(handle, asked, APPLY, by=OPERATOR)
        assert r.target.writes() == []


async def test_an_abort_while_the_manifest_waits_ends_before_any_plan() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await waiting(handle, [FOUNDATION_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert (result.status, result.pack, result.domains) == ("aborted", None, ())
        assert result.topology is not None
        assert r.target.writes() == []
        assert await r.rows("SELECT status FROM control.runs") == [("aborted",)]
