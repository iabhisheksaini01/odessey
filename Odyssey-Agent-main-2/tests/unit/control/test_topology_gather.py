import pytest
from topology_fixtures import PROJECTS, SOURCE_ORG, ReplayTools, org_reads, refused
from urmp_contracts.envelopes import Role
from urmp_contracts.errors import GatewayRefusedError
from urmp_control.engines.topology import ProjectReads, summarize
from urmp_control.extraction import ToolRefusedError
from urmp_control.gateway_client import GatewayToolFailedError
from urmp_control.llm.types import JsonObject
from urmp_control.topology import (
    LIST_PROJECTS,
    MEMBERSHIPS,
    NOT_INLINE,
    PIPELINES,
    REPOSITORIES,
    SUBMODULES,
    TOPOLOGY_READER,
    WORK_ITEMS,
    gather_evidence,
    topology_reader,
)

pytestmark = pytest.mark.unit


async def test_every_project_the_org_lists_is_read_the_same_way() -> None:
    tools = ReplayTools()
    listed, reads = await gather_evidence(tools)
    assert listed == "tc_1"
    assert [r.project.name for r in reads] == list(PROJECTS)
    names = [name for name, _ in tools.calls]
    assert names[0] == LIST_PROJECTS
    assert names[1:5] == [MEMBERSHIPS, PIPELINES, REPOSITORIES, SUBMODULES]
    for project in PROJECTS:
        asked = [name for name, args in tools.calls if args.get("project") == project]
        assert asked[:3] == [MEMBERSHIPS, PIPELINES, REPOSITORIES]
        assert asked[-1] == WORK_ITEMS


async def test_the_gathered_reads_give_the_summary_the_fixtures_give() -> None:
    listed, reads = await gather_evidence(ReplayTools())
    expected_listed, expected = await org_reads()
    gathered = summarize("contoso-poc", "run_0001", listed, reads, source_org=SOURCE_ORG)
    recorded = summarize(
        "contoso-poc", "run_0001", expected_listed, expected, source_org=SOURCE_ORG
    )
    assert gathered.links == recorded.links
    assert [p.model_copy(update={"evidence": ()}) for p in gathered.projects] == [
        p.model_copy(update={"evidence": ()}) for p in recorded.projects
    ]


async def test_disabled_and_empty_repositories_are_not_asked_for_submodules() -> None:
    tools = ReplayTools()
    await gather_evidence(tools)
    asked = {
        (args["project"], args["repository"]) for name, args in tools.calls if name == SUBMODULES
    }
    assert ("Payments", "legacy-billing") not in asked
    assert ("test1", "test1") not in asked
    assert ("Checkout", "checkout-web") in asked


async def test_a_refused_evidence_read_is_kept_as_unknown_with_its_code() -> None:
    tools = ReplayTools({(WORK_ITEMS, "test1"): refused("PROVIDER_REJECTED")})
    _, reads = await gather_evidence(tools)
    test1 = next(r for r in reads if r.project.name == "test1")
    assert (test1.work_items.value, test1.work_items.code) == (None, "PROVIDER_REJECTED")


async def test_a_result_returned_as_an_artifact_is_kept_as_unknown() -> None:
    artifact: JsonObject = {"status": "ok", "data": None, "artifact": {}}
    _, reads = await gather_evidence(ReplayTools({(MEMBERSHIPS, "Payments"): artifact}))
    assert reads[0].memberships.code == NOT_INLINE


async def test_a_refused_project_list_ends_the_step_with_the_gateway_error() -> None:
    tools = ReplayTools({(LIST_PROJECTS,): refused("SCOPE_DENIED")})
    with pytest.raises(ToolRefusedError) as caught:
        await gather_evidence(tools)
    assert caught.value.tool_error.code == "SCOPE_DENIED"


async def test_a_retryable_error_is_raised_for_the_activity_retry() -> None:
    tools = ReplayTools({(PIPELINES, "Checkout"): refused("PROVIDER_5XX", retryable=True)})
    with pytest.raises(GatewayToolFailedError):
        await gather_evidence(tools)


async def test_data_that_breaks_its_contract_is_refused() -> None:
    broken: JsonObject = {"status": "ok", "data": {"count": "many"}}
    with pytest.raises(GatewayRefusedError, match=WORK_ITEMS):
        await gather_evidence(ReplayTools({(WORK_ITEMS, "Payments"): broken}))


async def test_a_reply_without_a_ledger_id_is_refused() -> None:
    class NoLedger(ReplayTools):
        async def call(self, name: str, arguments: JsonObject) -> JsonObject:
            body = await super().call(name, arguments)
            return {k: v for k, v in body.items() if k != "ledger_id"}

    with pytest.raises(GatewayRefusedError, match="ledger id"):
        await gather_evidence(NoLedger())


def test_the_reader_is_a_service_with_read_tools_and_no_skill() -> None:
    reader = topology_reader("contoso-poc", "run_0001")
    assert (reader.principal, reader.role, reader.skill) == (TOPOLOGY_READER, Role.READ, None)


async def test_saved_projects_are_not_read_again() -> None:
    first = ReplayTools()
    _, done = await gather_evidence(first)
    saved = {reads.project.id: reads for reads in done[:2]}
    tools = ReplayTools()
    _, reads = await gather_evidence(tools, saved=saved)
    assert reads == (*done[:2], *reads[2:])
    asked = {args.get("project") for _, args in tools.calls}
    assert asked == {None, "Checkout", "Platform"}


async def test_each_project_is_saved_once_its_reads_are_done() -> None:
    saved: list[str] = []

    async def save(reads: ProjectReads) -> None:
        saved.append(reads.project.name)

    tools = ReplayTools({(PIPELINES, "Checkout"): refused("PROVIDER_5XX", retryable=True)})
    with pytest.raises(GatewayToolFailedError):
        await gather_evidence(tools, save=save)
    assert saved == list(PROJECTS[:2])
