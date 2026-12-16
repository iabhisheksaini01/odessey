from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.modes import ModeCandidate, ModeEvidence, ModePick, ModeProposal

pytestmark = pytest.mark.unit

# The domain supervisor's task and answer (doc 10, 7.1; ADR-044).
A, B = "inv_" + "a" * 24, "inv_" + "b" * 24
SKILL = "azure-devops/code.repo@0.3.0"


def candidate(invocation_id: str = A, **changes: Any) -> ModeCandidate:
    base: dict[str, Any] = {
        "invocation_id": invocation_id,
        "skill": SKILL,
        "declared": "deterministic",
        "supported": ("bulk", "deterministic", "agentic"),
        "volume": 12,
        "agentic_max": 25,
        "inline_max": 80,
    }
    return ModeCandidate.model_validate({**base, **changes})


def test_the_declared_mode_must_be_supported() -> None:
    with pytest.raises(ValidationError, match="declared"):
        candidate(supported=("bulk",))


def test_a_candidate_listed_twice_is_refused() -> None:
    with pytest.raises(ValidationError, match="more than once"):
        ModeEvidence(
            tenant="contoso-poc",
            run_id="run_0007",
            domain=Domain.CODE,
            candidates=(candidate(), candidate()),
        )


def test_evidence_finds_a_candidate_by_invocation() -> None:
    evidence = ModeEvidence(
        tenant="contoso-poc",
        run_id="run_0007",
        domain=Domain.CODE,
        candidates=(candidate(), candidate(B)),
    )
    found = evidence.find(B)
    assert found is not None
    assert found.invocation_id == B
    assert evidence.find("inv_" + "c" * 24) is None


def test_a_proposal_finds_its_pick_and_refuses_two_for_one_invocation() -> None:
    pick = ModePick(invocation_id=A, mode="agentic", reason="12 repositories, under agentic_max 25")
    assert ModeProposal(picks=(pick,)).pick(A) == pick
    assert ModeProposal(picks=(pick,)).pick(B) is None
    with pytest.raises(ValidationError, match="more than once"):
        ModeProposal(picks=(pick, pick))


def test_a_pick_needs_a_short_reason() -> None:
    with pytest.raises(ValidationError):
        ModePick(invocation_id=A, mode="bulk", reason="")
    with pytest.raises(ValidationError):
        ModePick(invocation_id=A, mode="bulk", reason="x" * 301)
