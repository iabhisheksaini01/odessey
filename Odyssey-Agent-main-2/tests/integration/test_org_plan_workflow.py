import asyncio

import pytest
from discovery_fakes import CASES, DOMAINS
from discovery_rig import (
    DISCOVER_SECONDS,
    OPERATOR,
    decide_domains,
    decide_foundation,
    rig,
    run_input,
    waiting,
)
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.human import Abort
from urmp_control.temporal.human import APPROVE
from urmp_control.temporal.worker import start_discovery
from urmp_control.temporal.workflows import (
    CATALOG,
    DOMAIN_DECISION,
    KEEP,
    SKIP,
    DiscoverPlanOrg,
)

pytestmark = pytest.mark.integration

# The org plan in WF1 (doc 10, 7.2; ADR-045): the Org Supervisor proposes the hierarchy over the
# domain catalog, a human approves it and answers each proposed skip, and the run tells what
# each step decided and why. Only the model is scripted.
SKIP_REPO = "entity:code.repo"
CODE_ORDER = DOMAINS.domains[Domain.CODE].order


async def test_the_approved_hierarchy_runs_and_the_run_tells_its_story() -> None:
    async with rig() as r:
        run = run_input()
        result = await r.discover(run)
        assert result.plan_source == "agent"
        assert [d.domain for d in result.domains] == ["code"]
        handle = r.client.get_workflow_handle(f"{run.tenant}.{run.run_id}.discover")
        story = "\n".join(await handle.query(DiscoverPlanOrg.story))
        for line in (
            "Providers (rule, no AI)",
            "Topology: Topology Agent (AI) recommends A",
            "Org plan: Org Supervisor (AI) says: scripted",
            "Modes for code: domain supervisor (AI)",
            f"Human: user:approver-1 answered {DOMAIN_DECISION} with {APPROVE}.",
            f"Discovered code: {len(CASES)} sets",
        ):
            assert line in story
        decided = await r.rows(
            "SELECT output->'domains'->0->>'domain' FROM control.agent_outputs "
            "WHERE output_key = 'org-decided'"
        )
        assert decided == [("code",)]


async def test_the_hierarchy_question_carries_the_supervisors_reasoning() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        (asked,) = await waiting(handle, [DOMAIN_DECISION])
        assert (asked.options, asked.default) == ((APPROVE, CATALOG), APPROVE)
        assert asked.question.startswith("Org plan: Org Supervisor (AI) says: scripted")
        assert "order 3: code: catalog order" in asked.question
        assert "not planned yet: 11 domains" in asked.question


# The scripted supervisor orders code first; the catalog orders it after project.
@pytest.mark.parametrize(("hierarchy", "order"), [(APPROVE, 1), (CATALOG, CODE_ORDER)])
async def test_the_chosen_hierarchy_is_the_one_that_runs(hierarchy: str, order: int) -> None:
    async with rig(org_order=1) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await decide_domains(handle, hierarchy=hierarchy)
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.domains[0].sets == len(CASES)
        decided = await r.rows(
            "SELECT (output->'domains'->0->>'order')::int FROM control.agent_outputs "
            "WHERE output_key = 'org-decided'"
        )
        assert decided == [(order,)]


async def test_a_proposed_skip_waits_for_a_human_and_kept_it_runs() -> None:
    async with rig(org_skips=(SKIP_REPO,)) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        asked = await decide_domains(handle)
        skip = asked[1]
        assert (skip.id, skip.options, skip.default) == (
            f"{DOMAIN_DECISION}:skip:entity:code.repo",
            (KEEP, SKIP),
            KEEP,
        )
        assert skip.evidence
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.domains[0].sets == len(CASES)


async def test_a_skipped_entity_is_not_discovered_and_says_who_skipped_it() -> None:
    async with rig(org_skips=(SKIP_REPO,)) as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await decide_domains(handle, skips={"code.repo": SKIP})
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert result.domains == ()
        assert r.discovery_calls("ado.git.list_repos") == []
        (row,) = await r.rows(
            "SELECT s->>'decision_id', s->>'reason' FROM control.agent_outputs, "
            "jsonb_array_elements(output->'skipped') s "
            "WHERE output_key = 'org-decided' AND s->>'target' = 'code.repo'"
        )
        assert row == (f"{DOMAIN_DECISION}:skip:entity:code.repo",
                       f"skipped by {DOMAIN_DECISION}:skip:entity:code.repo: scripted")  # fmt: skip


async def test_an_abort_during_the_hierarchy_decision_ends_with_no_domains() -> None:
    async with rig() as r:
        run = run_input()
        handle = await start_discovery(r.client, r.queue, run)
        await r.decide_topology(handle, run, foundation=None)
        await decide_foundation(handle)
        await waiting(handle, [DOMAIN_DECISION])
        await handle.signal(DiscoverPlanOrg.abort, Abort(reason="not now", by=OPERATOR))
        result = await asyncio.wait_for(handle.result(), timeout=DISCOVER_SECONDS)
        assert (result.status, result.abort_reason, result.domains) == ("aborted", "not now", ())
        assert result.pack is not None
        assert r.discovery_calls("ado.git.list_repos") == []
