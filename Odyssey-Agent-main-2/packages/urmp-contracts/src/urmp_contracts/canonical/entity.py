from collections.abc import Iterable
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AfterValidator, BaseModel, Field, model_validator

from urmp_contracts.base import ContractModel
from urmp_contracts.envelopes import ArtifactRef
from urmp_contracts.ids import EntityId, NonEmpty, SkillRef, Slug

# Agents see at most this many items of a by-reference set; the rest stays in the artifact
# (ADR-004).
MAX_SAMPLE = 20


class Domain(StrEnum):
    IDENTITY = "identity"
    GOVERNANCE = "governance"
    ACCESS = "access"
    PROJECT = "project"
    CODE = "code"
    CICD = "cicd"
    WORK_TRACKING = "work-tracking"
    PACKAGES = "packages"
    KNOWLEDGE = "knowledge"
    QUALITY = "quality"
    INTEGRATIONS = "integrations"
    USER_SETTINGS = "user-settings"


class Lowering(StrEnum):
    NATIVE = "native"
    EMULATED = "emulated"
    KEPT = "kept"
    GAP = "gap"


def sorted_unique[T: str](values: Iterable[T]) -> tuple[T, ...]:
    return tuple(sorted(set(values)))


# Collections that feed hashes (plan hash, operation ids) must serialize the same way every run,
# so sets are stored as sorted tuples, never as Python sets.
EntityIds = Annotated[tuple[EntityId, ...], AfterValidator(sorted_unique)]
RefPattern = Annotated[str, Field(pattern=r"^refs/(heads|tags)/\S+$")]
RefName = Annotated[str, Field(pattern=r"^refs/(heads|tags)/[^*\s]+$")]


class SourceRef(ContractModel):
    provider: Slug
    ref: NonEmpty
    skill: SkillRef


class CanonicalEntity(ContractModel):
    domain: ClassVar[Domain]
    id: EntityId
    source: SourceRef


class EntitySet[T: BaseModel](CanonicalEntity):
    count: Annotated[int, Field(ge=0)]
    artifact: ArtifactRef
    sample: Annotated[tuple[T, ...], Field(max_length=MAX_SAMPLE)] = ()

    @model_validator(mode="after")
    def _sample_and_artifact_match_count(self) -> Self:
        if len(self.sample) > self.count:
            raise ValueError("sample cannot be larger than count")
        if self.artifact.records is not None and self.artifact.records != self.count:
            raise ValueError("artifact.records must equal count")
        return self


class ResourceKind(StrEnum):
    ORG = "org"
    PROJECT = "project"
    REPOSITORY = "repository"
    BRANCH = "branch"


# Which of (project, repository, ref) each resource kind carries.
_RESOURCE_SHAPE: dict[ResourceKind, tuple[bool, bool, bool]] = {
    ResourceKind.ORG: (False, False, False),
    ResourceKind.PROJECT: (True, False, False),
    ResourceKind.REPOSITORY: (True, True, False),
    ResourceKind.BRANCH: (True, True, True),
}


class ResourceRef(ContractModel):
    kind: ResourceKind
    project: NonEmpty | None = None
    repository: NonEmpty | None = None
    ref: RefPattern | None = None

    @model_validator(mode="after")
    def _fields_match_kind(self) -> Self:
        present = (self.project is not None, self.repository is not None, self.ref is not None)
        expected = _RESOURCE_SHAPE[self.kind]
        if present != expected:
            needed = [
                n for n, on in zip(("project", "repository", "ref"), expected, strict=True) if on
            ]
            raise ValueError(
                f"{self.kind} resources carry exactly: {', '.join(needed) or 'nothing'}"
            )
        return self


class Principal(ContractModel):
    kind: Literal["identity", "group"]
    id: EntityId
