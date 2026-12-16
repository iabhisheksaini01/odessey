from collections import Counter
from typing import Annotated, ClassVar, Self

from pydantic import Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.canonical.entity import Domain
from urmp_contracts.discovery import ExtractionMode, InvocationId
from urmp_contracts.ids import RunId, SkillRef, Slug

# The domain supervisor's task and answer (doc 10, 7.1; ADR-044). The task lists each
# invocation the domain would run, with the modes its skill supports, the probe's count and the
# skill's volume limits; no source names, which the choice does not need. The answer is a mode
# and a reason per invocation. The volume rule then keeps or overrides each pick.
Reason = Annotated[str, Field(min_length=1, max_length=300)]


def _twice(ids: list[str]) -> list[str]:
    return sorted(value for value, n in Counter(ids).items() if n > 1)


class ModeCandidate(ContractModel):
    invocation_id: InvocationId
    skill: SkillRef
    declared: ExtractionMode
    supported: Annotated[tuple[ExtractionMode, ...], Field(min_length=1)]
    volume: Annotated[int, Field(ge=0)] | None = None
    agentic_max: Annotated[int, Field(ge=0)] | None = None
    inline_max: Annotated[int, Field(ge=0)] | None = None
    volume_hint: Annotated[str, Field(max_length=200)] | None = None

    @model_validator(mode="after")
    def _declared_is_supported(self) -> Self:
        if self.declared not in self.supported:
            raise ValueError("the declared mode must be a supported one")
        return self


class ModeEvidence(ContractModel):
    tenant: Slug
    run_id: RunId
    domain: Domain
    candidates: Annotated[tuple[ModeCandidate, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        repeated = _twice([c.invocation_id for c in self.candidates])
        if repeated:
            raise ValueError(f"candidates listed more than once: {', '.join(repeated)}")
        return self

    def find(self, invocation_id: str) -> ModeCandidate | None:
        return next((c for c in self.candidates if c.invocation_id == invocation_id), None)


class ModePick(ContractModel):
    invocation_id: InvocationId
    mode: ExtractionMode
    reason: Reason


class ModeProposal(ContractModel):
    schema_version: ClassVar[str] = "1.0.0"
    picks: tuple[ModePick, ...]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        repeated = _twice([p.invocation_id for p in self.picks])
        if repeated:
            raise ValueError(f"picks listed more than once: {', '.join(repeated)}")
        return self

    def pick(self, invocation_id: str) -> ModePick | None:
        return next((p for p in self.picks if p.invocation_id == invocation_id), None)
