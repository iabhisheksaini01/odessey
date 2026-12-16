from datetime import date
from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, model_validator

from urmp_contracts.canonical.entity import CanonicalEntity, Domain
from urmp_contracts.ids import EntityId, NonEmpty

EmailAddress = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+$")]


class IdentityKind(StrEnum):
    MEMBER = "member"
    GUEST = "guest"
    SERVICE_ACCOUNT = "service_account"
    INACTIVE = "inactive"
    NO_ACCOUNT_AUTHOR = "no_account_author"
    # The source does not say whether the account is a member or a guest (ADR-046); a human
    # decides before the GitHub plan, nothing guesses it.
    UNKNOWN = "unknown"


class AccessLevel(StrEnum):
    STAKEHOLDER = "stakeholder"
    BASIC = "basic"
    BASIC_TEST_PLANS = "basic_test_plans"
    VISUAL_STUDIO_SUBSCRIBER = "visual_studio_subscriber"


class WellKnownGroup(StrEnum):
    COLLECTION_ADMINISTRATORS = "collection_administrators"
    COLLECTION_BUILD_ADMINISTRATORS = "collection_build_administrators"
    COLLECTION_VALID_USERS = "collection_valid_users"
    PROJECT_ADMINISTRATORS = "project_administrators"
    BUILD_ADMINISTRATORS = "build_administrators"
    CONTRIBUTORS = "contributors"
    READERS = "readers"
    PROJECT_VALID_USERS = "project_valid_users"


ORG_LEVEL_GROUPS = frozenset(
    {
        WellKnownGroup.COLLECTION_ADMINISTRATORS,
        WellKnownGroup.COLLECTION_BUILD_ADMINISTRATORS,
        WellKnownGroup.COLLECTION_VALID_USERS,
    }
)


class Identity(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.IDENTITY
    schema_version: ClassVar[str] = "1.2.0"
    entity: Literal["identity"] = "identity"
    kind: IdentityKind
    display_name: NonEmpty
    email: EmailAddress | None = None
    principal_name: NonEmpty | None = None
    directory_id: NonEmpty | None = None
    # Commits an author made on default branches; a mannequin keeps them (ADR-053).
    commit_count: Annotated[int, Field(gt=0)] | None = None

    # A no-account author exists only as a name and email on commits, PRs or work items; it
    # becomes a mannequin on import (ADR-005).
    @model_validator(mode="after")
    def _account_fields_match_kind(self) -> Self:
        if self.kind is IdentityKind.NO_ACCOUNT_AUTHOR:
            if self.email is None:
                raise ValueError("no_account_author identities need an email")
            if self.principal_name is not None or self.directory_id is not None:
                raise ValueError("no_account_author identities have no account fields")
        elif self.principal_name is None:
            raise ValueError(f"{self.kind} identities need a principal_name")
        return self


class Group(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.IDENTITY
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["group"] = "group"
    name: NonEmpty
    project: NonEmpty | None = None
    origin: Literal["platform", "directory"]
    well_known: WellKnownGroup | None = None

    @model_validator(mode="after")
    def _scope_matches_well_known(self) -> Self:
        if self.well_known is None:
            return self
        if self.well_known in ORG_LEVEL_GROUPS and self.project is not None:
            raise ValueError(f"{self.well_known} is an org-level group and has no project")
        if self.well_known not in ORG_LEVEL_GROUPS and self.project is None:
            raise ValueError(f"{self.well_known} is a project-level group and needs a project")
        return self


class Membership(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.IDENTITY
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["membership"] = "membership"
    group: EntityId
    member: EntityId
    member_kind: Literal["identity", "group"]

    @model_validator(mode="after")
    def _not_self(self) -> Self:
        if self.group == self.member:
            raise ValueError("a group cannot be a member of itself")
        return self


class Entitlement(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.IDENTITY
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["entitlement"] = "entitlement"
    identity: EntityId
    access_level: AccessLevel
    via_subscription: bool = False
    last_accessed: date | None = None
