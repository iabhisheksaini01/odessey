import pytest
from discovery_fakes import CASES, NO_COMMITS
from discovery_rig import (
    APPROVER,
    DENIED,
    OPERATOR,
    answer,
    pending,
    rig,
    run_input,
    waiting,
)
from temporalio.client import WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from topology_fixtures import PROJECTS
from urmp_contracts.errors import LlmBlockedError
from urmp_contracts.human import Abort
from urmp_control.temporal.worker import start_discovery
from urmp_control.temporal.workflows import (
    EXCLUDE,
    INCLUDE,
    OWN_ORG,
    TOPOLOGY_DECISION,
    DiscoverPlanOrg,
)
from urmp_control.topology import LIST_PROJECTS, MEMBERSHIPS, TOPOLOGY_READER, WORK_ITEMS

# The topology decision in WF1 (doc 10, 6.2; ADR-041), on the rig in tests/discovery_rig.py: the
# seeded org's four projects are read as service:topology, the scripted Topology Agent proposes
# A with the denied project suggested for exclusion, and a human's answers give the run its
# scopes.
pytestmark = pytest.mark.integration

TEST1 = DENIED["project"]


async def test_the_topology_is_asked_before_any_plan_or_discovery_read() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        (asked,) = await waiting(handle, [TOPOLOGY_DECISION])
        assert (asked.options, asked.default) == (("A", "B", "C"), "A")
        assert asked.question.startswith("Topology: the Topology Agent recommends A.")
        assert asked.evidence
        assert {row.entry.principal for row in r.ledger.rows()} == {
            "service:resolver",
            TOPOLOGY_READER,
        }
        assert await r.rows("SELECT agent FROM control.agent_outputs") == [("topology_agent",)]
        assert await r.rows("SELECT status FROM control.runs") == [("awaiting_decisions",)]
        ((evidence,),) = await r.rows("SELECT topology_evidence FROM control.runs")
        assert [p["project"]["name"] for p in evidence["projects"]] == [
            "Payments",
            TEST1,
            "Checkout",
            "Platform",
        ]


async def test_the_topology_reads_are_reads_only() -> None:
    async with rig() as r:
        await r.discover(run_input())
        reads = [row.entry for row in r.ledger.rows() if row.entry.principal == TOPOLOGY_READER]
        assert reads
        assert {(e.role, e.skill, e.dry_run) for e in reads} == {("read", None, False)}
        assert {e.tool.split(".")[0] for e in reads} == {"ado"}


async def test_the_decision_gives_the_run_every_project_but_the_excluded() -> None:
    async with rig() as r:
        run = run_input()
        handle = await r.begin(run)
        question = await r.question(run)
        result = await handle.result()
        assert result.topology is not None
        assert (result.topology.topology, result.topology.own_org) == ("A", ())
        assert [p.name for p in result.topology.excluded] == [TEST1]
        (exception,) = question.proposal.exceptions
        assert (exception.project, exception.suggest, exception.reason) == (
            TEST1,
            EXCLUDE,
            NO_COMMITS,
        )
        (code,) = result.domains
        assert (code.sets, code.failures) == (len(CASES), ())
        assert r.discovery_calls("ado.git.list_repos").count("ok") == len(CASES)
        assert await r.rows("SELECT topology, topology_decision FROM control.runs") == [
            ("A", result.topology.model_dump(mode="json"))
        ]


async def test_an_included_project_is_discovered_like_the_rest() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), {TEST1: INCLUDE})
        (failure,) = await pending(handle)
        assert "SCOPE_DENIED" in failure.question
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="done", by=OPERATOR))
        result = await handle.result()
        assert result.topology is not None
        assert result.topology.excluded == ()


async def test_own_org_is_offered_only_under_hybrid() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        (asked,) = await waiting(handle, [TOPOLOGY_DECISION])
        await answer(handle, asked, "A")
        question = await r.question(run)
        project_id = question.project(TEST1).id
        (decision,) = await waiting(handle, [f"{TOPOLOGY_DECISION}:project:{project_id}"])
        assert (decision.options, decision.default) == ((INCLUDE, EXCLUDE), EXCLUDE)
        with pytest.raises(WorkflowUpdateFailedError) as caught:
            await answer(handle, decision, OWN_ORG)
        cause = caught.value.cause
        assert isinstance(cause, ApplicationError)
        assert cause.type == "CHOICE_INVALID"


async def test_under_hybrid_a_project_may_get_an_org_of_its_own() -> None:
    async with rig() as r:
        handle = await r.begin(run_input(), {TEST1: OWN_ORG}, topology="C")
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="checked", by=OPERATOR))
        result = await handle.result()
        assert result.topology is not None
        assert result.topology.topology == "C"
        assert [p.name for p in result.topology.own_org] == [TEST1]
        assert result.topology.excluded == ()


async def test_an_abort_while_the_topology_waits_ends_the_run_without_a_plan() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input())
        await waiting(handle, [TOPOLOGY_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="wrong org", by=OPERATOR))
        result = await handle.result()
        assert (result.status, result.abort_reason, result.pack, result.topology) == (
            "aborted",
            "wrong org",
            None,
            None,
        )
        assert result.providers is not None
        assert await r.rows("SELECT status, topology FROM control.runs") == [("aborted", None)]
        assert r.discovery_calls("ado.git.list_repos") == []


async def test_a_restarted_run_asks_the_stored_proposal_and_reads_nothing_again() -> None:
    async with rig() as r:
        run = run_input()
        first = await r.discover(run)
        reads = len(r.source_rows())
        second = await r.discover(run)
        assert second.topology == first.topology
        assert len(r.source_rows()) == reads
        assert len(r.topology.calls) == 1


# A provider error on a later project fails the activity, and its retry goes on from that
# project: the projects read before it were saved and are not read again (ADR-041).
async def test_a_retried_gather_reads_only_the_projects_it_had_not_saved() -> None:
    async with rig(failing=("/Checkout/_odata/v4.0-preview/WorkItems",)) as r:
        result = await r.discover(run_input())
        reads = [row.entry for row in r.ledger.rows() if row.entry.principal == TOPOLOGY_READER]
        counts = [e.outcome for e in reads if e.tool == WORK_ITEMS]
        assert counts == ["ok", "error:SCOPE_DENIED", "error:PROVIDER_5XX", "ok", "ok"]
        memberships = [e.args_sha256 for e in reads if e.tool == MEMBERSHIPS]
        assert (len(memberships), len(set(memberships))) == (len(PROJECTS) + 1, len(PROJECTS))
        assert memberships[2] == memberships[3]
        assert [e.tool for e in reads].count(LIST_PROJECTS) == 2
        assert await r.rows("SELECT count(*) FROM control.topology_reads") == [(len(PROJECTS),)]
        assert result.status == "completed"


async def test_a_model_that_cannot_be_reached_gets_the_catalog_fallback() -> None:
    async with rig(topology_failure=LlmBlockedError("no model")) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        (asked,) = await waiting(handle, [TOPOLOGY_DECISION])
        assert asked.question.startswith("Topology: the catalog fallback recommends A.")
        question = await r.decide_topology(handle, run)
        assert (question.source, question.reason) == ("fallback", "LLM_BLOCKED: no model")
        # The denied project's reads were all refused, so the fallback flags it too.
        (exception,) = question.proposal.exceptions
        assert (exception.project, exception.suggest) == (TEST1, EXCLUDE)
        assert "SCOPE_DENIED" in exception.reason
        result = await handle.result()
        assert (result.status, result.domains[0].failures) == ("completed", ())


async def test_only_an_approver_answers_the_topology() -> None:
    async with rig() as r:
        handle = await start_discovery(r.client, r.queue, run_input())
        (asked,) = await waiting(handle, [TOPOLOGY_DECISION])
        with pytest.raises(WorkflowUpdateFailedError):
            await answer(handle, asked, "A", by=OPERATOR)
        ack = await answer(handle, asked, "B", by=APPROVER)
        assert (ack.key, ack.choice) == (TOPOLOGY_DECISION, "B")
