from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.unknowns import (
    InvestigatedUnknown,
    Unknown,
    UnknownFinding,
    UnknownRule,
    unknown_id,
)

pytestmark = pytest.mark.unit

# Doc 10, 7.4 (ADR-050).
RECORD_ID = "ent:contoso-poc:azure-devops:project-a:policy:7"
SKILL = "azure-devops/code.repo-policy@0.1.0"


def unknown(**overrides: Any) -> Unknown:
    base: dict[str, Any] = {
        "id": unknown_id(RECORD_ID, "status-producer"),
        "skill": SKILL,
        "kind": "status-producer",
        "record_id": RECORD_ID,
        "record": {"rule": {"kind": "external_status", "genre": "genre-a", "name": "status-a"}},
        "question": "Which service posts this status?",
    }
    return Unknown.model_validate({**base, **overrides})


def finding(**overrides: Any) -> UnknownFinding:
    base: dict[str, Any] = {
        "classification": "extension",
        "producer": "publisher-a.extension-a",
        "evidence": ["ado.extensions.list_installed: publisher-a.extension-a"],
        "reason": "The genre names the extension.",
    }
    return UnknownFinding.model_validate({**base, **overrides})


def test_an_unknown_id_is_stable_per_record_and_kind() -> None:
    assert unknown_id(RECORD_ID, "a") == unknown_id(RECORD_ID, "a")
    assert unknown_id(RECORD_ID, "a") != unknown_id(RECORD_ID, "b")
    assert unknown_id(RECORD_ID, "a").startswith("unk_")


def test_an_unknown_id_must_match_its_record_and_kind() -> None:
    with pytest.raises(ValidationError, match="unknown_id"):
        unknown(kind="other")


def test_a_rule_needs_a_predicate() -> None:
    with pytest.raises(ValidationError):
        UnknownRule(kind="k", where={}, question="Q?")


@pytest.mark.parametrize("classification", ["extension", "pipeline", "external_service"])
def test_a_producing_classification_names_its_producer(classification: str) -> None:
    with pytest.raises(ValidationError, match="producer"):
        finding(classification=classification, producer=None)


@pytest.mark.parametrize("classification", ["no_producer", "unclear"])
def test_other_classifications_name_no_producer(classification: str) -> None:
    with pytest.raises(ValidationError, match="producer"):
        finding(classification=classification)


def test_a_classification_cites_evidence() -> None:
    with pytest.raises(ValidationError, match="evidence"):
        finding(evidence=[])
    with pytest.raises(ValidationError, match="evidence"):
        finding(classification="no_producer", producer=None, evidence=[])


def test_unclear_needs_no_evidence() -> None:
    assert finding(classification="unclear", producer=None, evidence=[]).evidence == ()


def test_a_fallback_says_why() -> None:
    unclear = finding(classification="unclear", producer=None, evidence=[])
    with pytest.raises(ValidationError, match="reason is set"):
        InvestigatedUnknown(unknown=unknown(), finding=unclear, source="fallback")
    with pytest.raises(ValidationError, match="reason is set"):
        InvestigatedUnknown(unknown=unknown(), finding=finding(), source="agent", reason="x")
