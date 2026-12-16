from dataclasses import replace
from typing import Any

import pytest
from topology_fixtures import SOURCE_ORG, Ledger, org_reads
from urmp_contracts.tools.ado import (
    GroupMembers,
    Member,
    PipelinesResources,
    ProjectMemberships,
    Submodules,
)
from urmp_contracts.topology import TopologyEvidence, Unread
from urmp_control.engines.topology import (
    EMPTY_REASON,
    UNREADABLE_REASON,
    ProjectReads,
    Read,
    fallback_proposal,
    reads_from_record,
    reads_record,
    summarize,
)

pytestmark = pytest.mark.unit


async def seeded() -> tuple[str, tuple[ProjectReads, ...]]:
    return await org_reads(Ledger())


def summary(listed: str, reads: tuple[ProjectReads, ...]) -> TopologyEvidence:
    return summarize("contoso-poc", "run_0001", listed, reads, source_org=SOURCE_ORG)


def by_name(reads: tuple[ProjectReads, ...], name: str) -> ProjectReads:
    return next(r for r in reads if r.project.name == name)


def swapped(reads: tuple[ProjectReads, ...], new: ProjectReads) -> tuple[ProjectReads, ...]:
    return tuple(new if r.project == new.project else r for r in reads)


def links(evidence: TopologyEvidence, kind: str) -> dict[tuple[str, str], int]:
    return {
        (link.from_project, link.to_project): link.count
        for link in evidence.links
        if link.kind == kind
    }


async def test_each_project_gets_its_counts_from_its_reads() -> None:
    listed, reads = await seeded()
    evidence = summary(listed, reads)
    for project, facts in zip(reads, evidence.projects, strict=True):
        assert facts.project == project.project
        assert project.repositories.value is not None
        assert project.pipelines.value is not None
        assert facts.repositories == len(project.repositories.value.items)
        assert facts.pipelines == len(project.pipelines.value.items)
        assert project.work_items.value is not None
        assert facts.work_items == project.work_items.value.count
        assert facts.unread == ()


async def test_an_empty_project_is_one_with_nothing_in_it() -> None:
    evidence = summary(*await seeded())
    assert [f.project.name for f in evidence.projects if f.empty] == ["test1"]


async def test_pipelines_using_another_projects_templates_link_the_projects() -> None:
    evidence = summary(*await seeded())
    assert links(evidence, "pipeline_template") == {
        ("Checkout", "Platform"): 2,
        ("Payments", "Platform"): 3,
    }
    checkout = next(link for link in evidence.links if link.kind == "pipeline_template")
    assert checkout.examples[0] == "Checkout/cart-service-ci uses Platform/pipeline-templates"


async def test_a_submodule_on_another_project_links_the_projects() -> None:
    evidence = summary(*await seeded())
    assert links(evidence, "submodule") == {("Checkout", "Platform"): 1}


async def test_a_submodule_in_another_org_is_not_a_link() -> None:
    listed, reads = await seeded()
    evidence = summarize("contoso-poc", "run_0001", listed, reads, source_org="another-org")
    assert links(evidence, "submodule") == {}


async def test_people_in_two_projects_link_them_by_count_and_never_by_name() -> None:
    evidence = summary(*await seeded())
    shared = [link for link in evidence.links if link.kind == "shared_people"]
    assert shared
    assert all(link.examples == () for link in shared)
    assert all(link.from_project < link.to_project for link in shared)


def nested(project: ProjectReads, descriptor: str, ledger_id: str) -> ProjectReads:
    assert project.memberships.value is not None
    group = GroupMembers(
        descriptor="vssgp.contoso-own",
        principal_name=f"[{project.project.name}]\\Shared Readers",
        members=(Member(descriptor=descriptor, kind="group"),),
    )
    value = ProjectMemberships(items=(*project.memberships.value.items, group))
    return replace(
        project,
        memberships=Read(tool="ado.graph.list_memberships", ledger_id=ledger_id, value=value),
    )


async def test_a_group_nested_in_another_projects_group_links_them() -> None:
    listed, reads = await seeded()
    platform = by_name(reads, "Platform")
    assert platform.memberships.value is not None
    team = platform.memberships.value.items[0]
    reads = swapped(reads, nested(by_name(reads, "Payments"), team.descriptor, "tc_99"))
    evidence = summary(listed, reads)
    (link,) = [link for link in evidence.links if link.kind == "nested_group"]
    assert (link.from_project, link.to_project, link.count) == ("Payments", "Platform", 1)
    assert link.examples == (f"[Payments]\\Shared Readers contains {team.principal_name}",)
    assert "ledger:tc_99" in link.evidence
    payments = evidence.find("Payments")
    assert payments is not None
    assert payments.outside_groups == 1


async def test_a_failed_read_leaves_its_facts_unknown_and_the_project_not_empty() -> None:
    listed, reads = await seeded()
    test1 = by_name(reads, "test1")
    failed = replace(
        test1,
        work_items=Read(
            tool="ado.wit.count_work_items", ledger_id="tc_98", code="PROVIDER_REJECTED"
        ),
    )
    evidence = summary(listed, swapped(reads, failed))
    facts = evidence.find("test1")
    assert facts is not None
    assert (facts.work_items, facts.empty) == (None, False)
    assert facts.unread == (Unread(tool="ado.wit.count_work_items", code="PROVIDER_REJECTED"),)
    assert "ledger:tc_98" in facts.evidence


async def test_a_project_named_in_another_case_is_the_same_project() -> None:
    listed, reads = await seeded()
    checkout = by_name(reads, "Checkout")
    assert checkout.pipelines.value is not None
    pipeline = checkout.pipelines.value.items[0]
    resource = pipeline.repositories[0].model_copy(
        update={"project": "PLATFORM", "name": "PLATFORM/pipeline-templates"}
    )
    own = pipeline.repositories[0].model_copy(update={"project": "checkout"})
    changed = pipeline.model_copy(update={"repositories": (resource, own)})
    value = PipelinesResources(items=(changed,))
    reads = swapped(reads, replace(checkout, pipelines=replace(checkout.pipelines, value=value)))
    evidence = summary(listed, reads)
    assert links(evidence, "pipeline_template")[("Checkout", "Platform")] == 1
    assert ("Checkout", "Checkout") not in links(evidence, "pipeline_template")


async def test_every_fact_and_link_cites_only_reads_that_were_made() -> None:
    ledger = Ledger()
    listed, reads = await org_reads(ledger)
    evidence = summary(listed, reads)
    made = {f"ledger:tc_{n}" for n in range(1, ledger.next + 1)}
    assert evidence.refs() <= made
    assert evidence.evidence == (f"ledger:{listed}",)


def test_a_read_has_a_value_or_an_error_code() -> None:
    with pytest.raises(ValueError, match="not both"):
        Read(tool="ado.git.list_submodules", ledger_id="1", value=Submodules(items=()), code="X")
    with pytest.raises(ValueError, match="not both"):
        Read(tool="ado.git.list_submodules", ledger_id="1")


async def test_the_fallback_is_option_a_with_empty_projects_suggested_for_exclusion() -> None:
    evidence = summary(*await seeded())
    proposal = fallback_proposal(evidence, "LLM_BLOCKED: no model")
    assert (proposal.recommended, proposal.status) == ("A", "needs_human_decision")
    assert [(e.project, e.suggest, e.reason) for e in proposal.exceptions] == [
        ("test1", "exclude", EMPTY_REASON)
    ]
    assert "LLM_BLOCKED: no model" in proposal.reason
    assert "2 project pairs share pipeline templates" in proposal.reason


async def test_the_fallback_cites_the_reads_behind_its_links_and_exceptions() -> None:
    evidence = summary(*await seeded())
    proposal = fallback_proposal(evidence, "no model")
    cited = {ref for link in evidence.links for ref in link.evidence}
    test1 = evidence.find("test1")
    assert test1 is not None
    assert set(proposal.evidence) == cited | set(test1.evidence)


def test_a_fallback_without_links_cites_the_project_listing() -> None:
    evidence = TopologyEvidence(
        tenant="contoso-poc", run_id="run_0001", projects=(), links=(), evidence=("ledger:1",)
    )
    proposal = fallback_proposal(evidence, "no model")
    assert proposal.evidence == ("ledger:1",)
    assert proposal.exceptions == ()


def refused_all(project: ProjectReads, code: str) -> ProjectReads:
    def failed(read: Read[Any], n: int) -> Read[Any]:
        return Read(tool=read.tool, ledger_id=f"tc_9{n}", code=code)

    return replace(
        project,
        memberships=failed(project.memberships, 1),
        pipelines=failed(project.pipelines, 2),
        repositories=failed(project.repositories, 3),
        submodules=(),
        work_items=failed(project.work_items, 4),
    )


# A project the gateway refuses to read cannot be discovered either; a human decides on it.
async def test_the_fallback_suggests_excluding_a_project_no_read_could_see() -> None:
    listed, reads = await seeded()
    reads = swapped(reads, refused_all(by_name(reads, "test1"), "SCOPE_DENIED"))
    evidence = summary(listed, reads)
    test1 = evidence.find("test1")
    assert test1 is not None
    assert (test1.empty, test1.unreadable) == (False, True)
    proposal = fallback_proposal(evidence, "no model")
    assert [(e.project, e.suggest, e.reason) for e in proposal.exceptions] == [
        ("test1", "exclude", f"{UNREADABLE_REASON}: SCOPE_DENIED")
    ]
    assert set(test1.evidence) <= set(proposal.evidence)
    assert "1 unreadable projects" in proposal.reason


async def test_a_project_with_one_read_left_is_not_unreadable() -> None:
    listed, reads = await seeded()
    test1 = refused_all(by_name(reads, "test1"), "SCOPE_DENIED")
    test1 = replace(test1, work_items=by_name(reads, "test1").work_items)
    facts = summary(listed, swapped(reads, test1)).find("test1")
    assert facts is not None
    assert facts.unreadable is False


# A project's reads are saved as they finish (ADR-041), so a retried step resumes after them.
async def test_saved_reads_come_back_as_they_were_read() -> None:
    _, reads = await seeded()
    test1 = refused_all(by_name(reads, "test1"), "SCOPE_DENIED")
    for project in swapped(reads, test1):
        assert reads_from_record(reads_record(project)) == project


def test_a_saved_record_that_breaks_its_contract_is_refused() -> None:
    project: dict[str, Any] = {"id": "fd7d5726-42ad-55a0-9ca0-aee8f578d1bf", "name": "test1"}
    with pytest.raises(ValueError, match="memberships"):
        reads_from_record({"project": project, "memberships": {}, "submodules": []})
