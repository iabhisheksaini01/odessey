from uuid import UUID

import pytest
from pydantic import ValidationError
from urmp_contracts.mapping_run import MappingContext, MappingIssue
from urmp_contracts.providers import TargetProvider
from urmp_contracts.topology import ProjectRef, TopologyDecision

pytestmark = pytest.mark.unit

# Doc 10, 8.1 (ADR-051): the run facts a map rule's `when` reads.
TARGET = TargetProvider(
    endpoint="github:contoso-target", flavor="ghec", org_id=1, plan="enterprise", emu=True,
    geography="United States",
)  # fmt: skip
TEST1 = ProjectRef(id=UUID(int=1), name="test1")
DECISION = TopologyDecision(
    tenant="contoso-poc", run_id="run_0007", topology="A", excluded=(TEST1,)
)


def test_the_context_holds_topology_target_and_answered_decisions() -> None:
    ctx = MappingContext.of(
        "contoso-poc", "run_0007", TARGET, DECISION, {"dec:b": "x", "dec:a": "y"}
    )
    assert ctx.values() == {
        "topology": {"topology": "A", "excluded": ["test1"], "own_org": []},
        "target": {"flavor": "ghec", "plan": "enterprise", "emu": True},
        "decisions": {"dec:a": "y", "dec:b": "x"},
    }


def test_facts_the_run_did_not_get_are_left_out() -> None:
    assert MappingContext.of("contoso-poc", "run_0007", None, None, {}).values() == {
        "decisions": {}
    }


def test_an_issue_key_is_an_item_key() -> None:
    with pytest.raises(ValidationError):
        MappingIssue(item_key="x", kind="unmapped", source_signature="s", item={})
