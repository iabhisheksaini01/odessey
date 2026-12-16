from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError
from urmp_contracts.topology import (
    CrossProjectLink,
    ProjectException,
    ProjectFacts,
    ProjectRef,
    TopologyDecision,
    TopologyEvidence,
    TopologyProposal,
    TopologyQuestion,
    ledger_ref,
)

pytestmark = pytest.mark.unit

PAYMENTS = ProjectRef(id=UUID(int=1), name="Payments")
TEST1 = ProjectRef(id=UUID(int=2), name="test1")


def facts(project: ProjectRef = PAYMENTS, **counts: Any) -> ProjectFacts:
    known = {
        "repositories": 1,
        "repositories_with_commits": 0,
        "pipelines": 0,
        "work_items": 0,
        "people": 0,
        "outside_groups": 0,
    }
    return ProjectFacts(project=project, **(known | counts), evidence=(ledger_ref("1"),))


def proposal(*exceptions: ProjectException, recommended: str = "A") -> TopologyProposal:
    return TopologyProposal.model_validate(
        {
            "recommended": recommended,
            "reason": "projects share templates",
            "evidence": ["ledger:7"],
            "exceptions": [e.model_dump() for e in exceptions],
            "status": "needs_human_decision",
        }
    )


def exclude(project: str) -> ProjectException:
    return ProjectException(project=project, suggest="exclude", reason="empty")


def test_a_project_is_empty_only_when_every_count_is_known_and_zero() -> None:
    assert facts().empty
    assert not facts(pipelines=1).empty
    assert not facts(work_items=None).empty


def test_a_project_is_unreadable_only_when_no_count_is_known() -> None:
    nothing = facts().model_copy(
        update=dict.fromkeys(
            ("repositories", "repositories_with_commits", "pipelines", "work_items", "people",
             "outside_groups"),
        )
    )  # fmt: skip
    assert nothing.unreadable
    assert not nothing.model_copy(update={"people": 0}).unreadable
    assert not facts().unreadable


def test_a_ledger_ref_names_a_ledger_row() -> None:
    assert ledger_ref("tc_118") == "ledger:tc_118"
    with pytest.raises(ValidationError):
        CrossProjectLink(
            kind="submodule", from_project="A", to_project="B", count=1, evidence=("tc_118",)
        )


def test_a_link_needs_evidence() -> None:
    with pytest.raises(ValidationError):
        CrossProjectLink(kind="submodule", from_project="A", to_project="B", count=1, evidence=())


def test_evidence_lists_a_project_once_whatever_the_case() -> None:
    upper = facts(ProjectRef(id=UUID(int=3), name="PAYMENTS"))
    with pytest.raises(ValidationError, match="more than once"):
        TopologyEvidence(
            tenant="contoso-poc", run_id="run_0001", projects=(facts(), upper), links=(),
            evidence=(ledger_ref("0"),),
        )  # fmt: skip


def test_evidence_refs_are_every_ledger_row_it_cites() -> None:
    link = CrossProjectLink(
        kind="submodule", from_project="Checkout", to_project="Platform", count=1,
        evidence=(ledger_ref("9"),),
    )  # fmt: skip
    evidence = TopologyEvidence(
        tenant="contoso-poc", run_id="run_0001", projects=(facts(),), links=(link,),
        evidence=(ledger_ref("0"),),
    )  # fmt: skip
    assert evidence.refs() == {"ledger:0", "ledger:1", "ledger:9"}
    assert evidence.find("payments") == facts()
    assert evidence.find("Data") is None


def test_a_proposal_names_each_project_once() -> None:
    with pytest.raises(ValidationError, match="more than once"):
        proposal(exclude("test1"), exclude("TEST1"))


def test_a_proposal_always_waits_for_a_human() -> None:
    raw = proposal().model_dump()
    with pytest.raises(ValidationError):
        TopologyProposal.model_validate({**raw, "status": "proposed"})


def question(*exceptions: ProjectException, **fields: Any) -> TopologyQuestion:
    return TopologyQuestion.model_validate(
        {
            "tenant": "contoso-poc",
            "run_id": "run_0001",
            "proposal": proposal(*exceptions).model_dump(),
            "source": "agent",
            "projects": [PAYMENTS.model_dump(), TEST1.model_dump()],
            **fields,
        }
    )


def test_a_question_finds_the_project_an_exception_names() -> None:
    assert question(exclude("TEST1")).project("TEST1") == TEST1


def test_an_exception_for_a_project_the_org_does_not_have_is_refused() -> None:
    with pytest.raises(ValidationError, match="Data"):
        question(exclude("Data"))


def test_a_fallback_question_says_why() -> None:
    assert question(source="fallback", reason="no model").reason == "no model"
    with pytest.raises(ValidationError, match="reason"):
        question(source="fallback")
    with pytest.raises(ValidationError, match="reason"):
        question(reason="no model")


def decision(**fields: Any) -> TopologyDecision:
    return TopologyDecision.model_validate(
        {"tenant": "contoso-poc", "run_id": "run_0001", "topology": "A", **fields}
    )


def test_the_run_includes_every_project_not_excluded() -> None:
    chosen = decision(excluded=[TEST1.model_dump()])
    assert chosen.included((PAYMENTS, TEST1)) == (PAYMENTS,)


def test_only_topology_c_gives_a_project_its_own_org() -> None:
    assert decision(topology="C", own_org=[TEST1.model_dump()]).own_org == (TEST1,)
    with pytest.raises(ValidationError, match="topology C"):
        decision(own_org=[TEST1.model_dump()])


def test_a_project_is_not_both_excluded_and_given_its_own_org() -> None:
    both = [TEST1.model_dump()]
    with pytest.raises(ValidationError, match="not both"):
        decision(topology="C", excluded=both, own_org=both)
