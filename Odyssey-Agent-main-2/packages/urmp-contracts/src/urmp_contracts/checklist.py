from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.human import MAX_QUESTION, MAX_REASON
from urmp_contracts.ids import NonEmpty, RunId, SkillRef, Slug

# Manual checklist items (doc 10, 7.4; ADR-049): what discovery cannot read and a human answers.
# A skill declares its questions. An "always" question is asked whenever the skill is planned,
# for settings no API exposes. An "unreadable" question is asked when the skill's read fails with
# UNREADABLE, whose escalation is the checklist; a skill without one gets a generic item. The
# run records items and goes on; plan approval enforces the blocking ones. An item's id is unique
# within its run.
ChecklistId = Annotated[str, Field(pattern=r"^check:[A-Za-z0-9._:-]+$", max_length=256)]
Question = Annotated[str, Field(min_length=1, max_length=MAX_QUESTION)]
Choices = Annotated[tuple[NonEmpty, ...], Field(min_length=2)]
GENERIC_KEY = "unreadable"
GENERIC_CHOICES = ("collected", "not_applicable")
NO_API = "no API reads this setting; a human answers it"


def _distinct(choices: tuple[str, ...]) -> None:
    if len(set(choices)) != len(choices):
        raise ValueError("choices must be distinct")


class ChecklistQuestion(ContractModel):
    key: Slug
    when: Literal["always", "unreadable"]
    question: Question
    choices: Choices
    blocking: bool

    @model_validator(mode="after")
    def _choices_distinct(self) -> Self:
        _distinct(self.choices)
        return self


# A question as a domain's plan carries it, with the skill that asks it.
class PlannedQuestion(ContractModel):
    skill: SkillRef
    question: ChecklistQuestion


class ChecklistItem(ContractModel):
    id: ChecklistId
    skill: SkillRef
    key: Slug
    question: Question
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]
    choices: Choices
    blocking: bool
    # Set for an item a failed read raised.
    invocation_id: NonEmpty | None = None

    @model_validator(mode="after")
    def _choices_distinct(self) -> Self:
        _distinct(self.choices)
        return self


def skill_entity(skill: str) -> str:
    return skill.partition("/")[2].partition("@")[0]


def asked_item(skill: str, question: ChecklistQuestion) -> ChecklistItem:
    return ChecklistItem(
        id=f"check:{skill_entity(skill)}:{question.key}",
        skill=skill,
        key=question.key,
        question=question.question,
        reason=NO_API,
        choices=question.choices,
        blocking=question.blocking,
    )


# Records the skill could not read are missing from the plan, so the generic item blocks.
def unreadable_item(
    skill: str,
    invocation_id: str,
    message: str,
    question: ChecklistQuestion | None,
) -> ChecklistItem:
    if question is not None and question.when != "unreadable":
        raise ValueError(f"{question.key} is asked always, not when a read is unreadable")
    key = question.key if question else GENERIC_KEY
    text = (
        question.question
        if question
        else (
            f"{skill_entity(skill)} could not be read, so its records are missing. Collect them by"
            " hand, or answer not_applicable."
        )
    )
    return ChecklistItem(
        id=f"check:{invocation_id}:{key}",
        skill=skill,
        key=key,
        question=text,
        reason=message[:MAX_REASON] or "unreadable",
        choices=question.choices if question else GENERIC_CHOICES,
        blocking=question.blocking if question else True,
        invocation_id=invocation_id,
    )


# The items a run raised in one round, as it records them.
class RaisedChecklist(ContractModel):
    tenant: Slug
    run_id: RunId
    items: Annotated[tuple[ChecklistItem, ...], Field(min_length=1)]
