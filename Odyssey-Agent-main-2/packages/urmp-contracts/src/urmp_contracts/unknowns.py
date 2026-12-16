from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.digest import sha256_hex
from urmp_contracts.human import MAX_QUESTION, MAX_REASON
from urmp_contracts.ids import EntityId, NonEmpty, RunId, SkillRef, Slug

# Unknowns (doc 10, 7.4; ADR-050): a discovered record whose meaning for the migration no rule
# decides, such as a required status check whose producer nobody recorded. A skill declares
# what makes one of its records unknown; the Unknown Investigator reads evidence with the
# skill's read tools and classifies it, and a human confirms. The investigator never writes and
# never maps.
UnknownId = Annotated[str, Field(pattern=r"^unk_[0-9a-f]{24}$")]
Question = Annotated[str, Field(min_length=1, max_length=MAX_QUESTION)]
Classification = Literal["extension", "pipeline", "external_service", "no_producer", "unclear"]
# A producer the evidence names.
PRODUCED: frozenset[str] = frozenset({"extension", "pipeline", "external_service"})


# Skill data: match predicates over the skill's canonical records, as in a map rule's match.
class UnknownRule(ContractModel):
    kind: Slug
    where: Annotated[dict[str, JsonValue], Field(min_length=1)]
    question: Question


def unknown_id(record_id: str, kind: str) -> str:
    digest = sha256_hex(f"{record_id}\n{kind}".encode())
    return f"unk_{digest[:24]}"


class Unknown(ContractModel):
    id: UnknownId
    skill: SkillRef
    kind: Slug
    record_id: EntityId
    # The canonical record as stored: ids and source values, never a secret.
    record: dict[str, JsonValue]
    question: Question

    @model_validator(mode="after")
    def _id_matches(self) -> Self:
        if self.id != unknown_id(self.record_id, self.kind):
            raise ValueError("id must be unknown_id(record_id, kind)")
        return self


# What the investigator submits. Each evidence line starts with the read tool it came from.
class UnknownFinding(ContractModel):
    classification: Classification
    producer: NonEmpty | None = None
    evidence: tuple[NonEmpty, ...] = ()
    reason: Annotated[str, Field(min_length=1, max_length=MAX_REASON)]

    @model_validator(mode="after")
    def _producer_fits(self) -> Self:
        if (self.classification in PRODUCED) != (self.producer is not None):
            raise ValueError("a producer is named exactly when the classification has one")
        if self.classification != "unclear" and not self.evidence:
            raise ValueError("a classification other than unclear cites evidence")
        return self


class InvestigatedUnknown(ContractModel):
    unknown: Unknown
    finding: UnknownFinding
    source: Literal["agent", "fallback"]
    # Why the fallback ran, as stored agent outputs name it.
    reason: NonEmpty | None = None

    @model_validator(mode="after")
    def _reason_for_a_fallback(self) -> Self:
        if (self.source == "fallback") != (self.reason is not None):
            raise ValueError("reason is set exactly for a fallback")
        return self


class FindUnknowns(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty


class UnknownsFound(ContractModel):
    tenant: Slug
    run_id: RunId
    unknowns: tuple[Unknown, ...]


class InvestigateUnknown(ContractModel):
    tenant: Slug
    run_id: RunId
    pack: NonEmpty
    unknown: Unknown
