from typing import Any

import pytest
from pydantic import ValidationError
from urmp_contracts.checklist import (
    GENERIC_CHOICES,
    ChecklistItem,
    ChecklistQuestion,
    asked_item,
    unreadable_item,
)

pytestmark = pytest.mark.unit

# Doc 10, 7.4 (ADR-049).
ORG_POLICIES = "azure-devops/governance.org-policies@0.1.0"
PAT = "azure-devops/integrations.pat@0.1.0"
INVOCATION = "inv_0123456789abcdef01234567"


def question(**overrides: Any) -> ChecklistQuestion:
    base: dict[str, Any] = {
        "key": "public-projects",
        "when": "always",
        "question": "Does the organization allow public projects?",
        "choices": ["on", "off"],
        "blocking": False,
    }
    return ChecklistQuestion.model_validate({**base, **overrides})


def test_a_question_needs_two_distinct_choices() -> None:
    with pytest.raises(ValidationError):
        question(choices=["on"])
    with pytest.raises(ValidationError):
        question(choices=["on", "on"])


def test_an_asked_item_is_keyed_by_entity_and_question() -> None:
    item = asked_item(ORG_POLICIES, question())
    assert item.id == "check:governance.org-policies:public-projects"
    assert item.choices == ("on", "off")
    assert item.blocking is False
    assert item.invocation_id is None


def test_an_asked_item_says_no_api_reads_it() -> None:
    assert "no API" in asked_item(ORG_POLICIES, question()).reason


def test_an_unreadable_item_uses_the_skills_own_question() -> None:
    own = question(key="inventory", when="unreadable", choices=["exported", "none"], blocking=True)
    item = unreadable_item(PAT, INVOCATION, "token admin refused the caller (403)", own)
    assert item.id == f"check:{INVOCATION}:inventory"
    assert item.question == own.question
    assert item.reason == "token admin refused the caller (403)"
    assert item.blocking is True
    assert item.invocation_id == INVOCATION


def test_an_unreadable_item_without_a_question_is_generic_and_blocking() -> None:
    item = unreadable_item(PAT, INVOCATION, "refused", None)
    assert item.id == f"check:{INVOCATION}:unreadable"
    assert "integrations.pat" in item.question
    assert item.choices == GENERIC_CHOICES
    assert item.blocking is True


def test_a_long_reason_is_cut_to_fit() -> None:
    item = unreadable_item(PAT, INVOCATION, "x" * 5000, None)
    assert 0 < len(item.reason) <= 500


def test_an_always_question_cannot_answer_a_failure() -> None:
    with pytest.raises(ValueError, match="unreadable"):
        unreadable_item(PAT, INVOCATION, "refused", question())


def test_item_ids_must_be_checklist_ids() -> None:
    item = asked_item(ORG_POLICIES, question())
    with pytest.raises(ValidationError):
        ChecklistItem.model_validate({**item.model_dump(), "id": "dec:x"})
