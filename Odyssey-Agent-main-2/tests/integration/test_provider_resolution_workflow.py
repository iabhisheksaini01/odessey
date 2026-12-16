import pytest
from discovery_rig import (
    APPROVER,
    OPERATOR,
    Rig,
    answer,
    discovery_answers,
    eventually,
    pending,
    rig,
    run_input,
)
from extraction_rig import PACK
from temporalio.client import WorkflowUpdateFailedError
from urmp_contracts.human import Abort, Pause
from urmp_control.providers import (
    RESOLVER,
    SCOPE_CHECK,
    SOURCE_REGION,
    TARGET_META,
    TARGET_ORG,
)
from urmp_control.temporal.worker import discovery_workflow_id, start_discovery
from urmp_control.temporal.workflows import ACCEPT, STOP, DiscoverPlanOrg

# Provider resolution in WF1 (doc 10, 6.1; ADR-040), on the rig in tests/discovery_rig.py: the
# recorded source is in Central India and the target is GHEC on github.com, so residency is a
# hard stop unless the run accepts it up front.
pytestmark = pytest.mark.integration

PROBES = (SOURCE_REGION, TARGET_META, TARGET_ORG, SCOPE_CHECK)
SCOPES = "dec:constraint:source-token-scopes"
RESIDENCY = "dec:constraint:residency-mismatch"


def tools_called(r: Rig) -> list[tuple[str, str]]:
    return [(row.entry.principal, row.entry.tool) for row in r.ledger.rows()]


async def test_providers_are_resolved_before_anything_is_read() -> None:
    async with rig() as r:
        result = await r.discover(run_input())
        assert result.status == "completed"
        assert result.providers is not None
        source, target = result.providers.source, result.providers.target
        assert (source.region, target.flavor) == ("Central India", "ghec")
        called = tools_called(r)
        assert called[:4] == [(RESOLVER, tool) for tool in PROBES]
        assert all(principal != RESOLVER for principal, _ in called[4:])
        stored = await r.rows("SELECT providers FROM control.runs")
        assert stored == [(result.providers.model_dump(mode="json"),)]


async def test_a_hard_stop_not_accepted_waits_for_a_decision() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input(accepted=()))
        (decision,) = await pending(handle)
        assert decision.id == RESIDENCY
        assert (decision.options, decision.default) == ((ACCEPT, STOP), STOP)
        assert "Central India" in decision.question

        # The decision shows in the workflow before the activity recording the status commits.
        async def waiting() -> list[tuple[object, ...]] | None:
            found = await r.rows("SELECT status FROM control.runs")
            return found if found == [("awaiting_decisions",)] else None

        await eventually(waiting)
        assert [tool for _, tool in tools_called(r)] == list(PROBES)


async def test_accepting_the_hard_stop_lets_discovery_run() -> None:
    async with rig() as r:
        run = run_input(accepted=())
        handle = await start_discovery(r.client, r.queue, run)
        (decision,) = await pending(handle)
        await answer(handle, decision, ACCEPT)
        await r.decide_topology(handle, run)
        result = await handle.result()
        assert (result.status, result.domains[0].failures) == ("completed", ())
        assert [(a.key, a.choice, a.by) for a in discovery_answers(result)] == [
            (RESIDENCY, ACCEPT, APPROVER)
        ]


async def test_stopping_ends_the_run_before_any_plan_or_read() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input(accepted=()))
        (decision,) = await pending(handle)
        await answer(handle, decision, STOP)
        result = await handle.result()
        assert result.status == "aborted"
        assert result.abort_reason == f"residency-mismatch stopped by {APPROVER}"
        assert (result.pack, result.plan_source, result.domains) == (None, None, ())
        assert result.providers is not None
        assert [tool for _, tool in tools_called(r)] == list(PROBES)
        assert await r.rows("SELECT status FROM control.runs") == [("aborted",)]
        assert await r.rows("SELECT count(*) FROM control.agent_outputs") == [(0,)]


async def test_an_abort_while_a_hard_stop_waits_ends_the_run_without_a_plan() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input(accepted=()))
        await pending(handle)
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong target", by=OPERATOR))
        result = await handle.result()
        assert (result.status, result.abort_reason, result.pack) == (
            "aborted",
            "wrong target",
            None,
        )


async def test_only_accept_or_stop_answers_a_hard_stop() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input(accepted=()))
        (decision,) = await pending(handle)
        with pytest.raises(WorkflowUpdateFailedError):
            await answer(handle, decision, "retry")


async def test_a_restarted_run_gets_its_stored_providers_back() -> None:
    async with rig() as r:
        run = run_input()
        first = await r.discover(run)
        second = await r.discover(run)
        assert second.providers == first.providers
        assert [tool for _, tool in tools_called(r)].count(SOURCE_REGION) == 1


async def test_an_abort_while_started_paused_ends_the_run_before_any_probe() -> None:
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
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="not today", by=OPERATOR))
        result = await handle.result()
        assert (result.status, result.abort_reason, result.providers) == (
            "aborted",
            "not today",
            None,
        )
        assert tools_called(r) == []


# A token without a scope the skills need stops the run before anything is read, in the words
# of the PAT screen (doc 10, 6.1). Stopping is the default.
async def test_a_token_missing_a_needed_scope_waits_and_stopping_ends_the_run() -> None:
    async with rig(PACK, refused=("/_apis/identities",)) as r:
        handle = await start_discovery(r.client, r.queue, run_input())
        (decision,) = await pending(handle)
        assert decision.id == SCOPES
        assert (decision.options, decision.default) == ((ACCEPT, STOP), STOP)
        assert "Identity (Read)" in decision.question
        assert "code.repo-policy" in decision.question
        await answer(handle, decision, STOP)
        result = await handle.result()
        assert result.status == "aborted"
        assert [tool for _, tool in tools_called(r)] == list(PROBES)
