from enum import StrEnum
from typing import Annotated, ClassVar, Literal, Self

from pydantic import AfterValidator, Field, model_validator

from urmp_contracts.canonical.entity import (
    CanonicalEntity,
    Domain,
    EntityIds,
    Principal,
    ResourceKind,
    ResourceRef,
    sorted_unique,
)


# Every action of ADO's Git repositories namespace has a permission here (ADR-048), so no entry
# loses a bit; the GitHub mapping decides which have no equivalent.
class Permission(StrEnum):
    READ = "read"
    CONTRIBUTE = "contribute"
    CONTRIBUTE_TO_PULL_REQUESTS = "contribute_to_pull_requests"
    CREATE_BRANCH = "create_branch"
    CREATE_TAG = "create_tag"
    FORCE_PUSH = "force_push"
    # Pushing past branch policies (ADO PolicyExempt).
    BYPASS_POLICIES = "bypass_policies"
    MANAGE_POLICIES = "manage_policies"
    MANAGE_PERMISSIONS = "manage_permissions"
    ADMINISTER = "administer"
    MANAGE_NOTES = "manage_notes"
    CREATE_REPOSITORY = "create_repository"
    DELETE_REPOSITORY = "delete_repository"
    RENAME_REPOSITORY = "rename_repository"
    REMOVE_OTHERS_LOCKS = "remove_others_locks"
    BYPASS_PULL_REQUEST_POLICIES = "bypass_pull_request_policies"
    BYPASS_PULL_REQUEST_REVIEWERS = "bypass_pull_request_reviewers"
    VIEW_SECURITY_ALERTS = "view_security_alerts"
    DISMISS_SECURITY_ALERTS = "dismiss_security_alerts"
    MANAGE_SECURITY_SCANNING = "manage_security_scanning"
    MANAGE_LIVE_MIGRATIONS = "manage_live_migrations"


class RepoRole(StrEnum):
    READ = "read"
    TRIAGE = "triage"
    WRITE = "write"
    MAINTAIN = "maintain"
    ADMIN = "admin"


Permissions = Annotated[tuple[Permission, ...], AfterValidator(sorted_unique)]
# A grant with nothing it came from would be an unexplained permission difference (doc 7,
# domain 3: zero unexplained differences).
DerivedFrom = Annotated[EntityIds, Field(min_length=1)]


class AccessControlEntry(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.ACCESS
    schema_version: ClassVar[str] = "1.1.0"
    entity: Literal["access_control_entry"] = "access_control_entry"
    resource: ResourceRef
    subject: Principal
    allow: Permissions = ()
    deny: Permissions = ()
    inherited: bool = False

    @model_validator(mode="after")
    def _allow_and_deny_are_disjoint(self) -> Self:
        if not self.allow and not self.deny:
            raise ValueError("an access control entry needs allow or deny permissions")
        both = set(self.allow) & set(self.deny)
        if both:
            raise ValueError(f"permissions cannot be both allowed and denied: {sorted(both)}")
        return self


class EffectiveAccess(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.ACCESS
    schema_version: ClassVar[str] = "1.1.0"
    entity: Literal["effective_access"] = "effective_access"
    subject: Principal
    resource: ResourceRef
    granted: Permissions
    sources: EntityIds = ()

    @model_validator(mode="after")
    def _subject_is_an_identity(self) -> Self:
        if self.subject.kind != "identity":
            raise ValueError("effective access is computed per identity, not per group")
        if self.granted and not self.sources:
            raise ValueError("granted permissions need the entries they came from in sources")
        return self


# What a human should look at in a compiled grant (doc 10, 8.4; ADR-054): a grant to one person,
# a guest, a GitHub role wider than the ADO permissions, one a human narrowed, or a right GitHub's
# role cannot carry (tag creation without push).
AccessFlag = Literal["direct_grant", "guest", "widens_to_admin", "downgraded", "loses_tag_creation"]


class AccessGrant(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.ACCESS
    schema_version: ClassVar[str] = "1.2.0"
    entity: Literal["access_grant"] = "access_grant"
    principal: Principal
    resource: ResourceRef
    role: RepoRole
    derived_from: DerivedFrom
    flags: Annotated[tuple[AccessFlag, ...], AfterValidator(sorted_unique)] = ()

    @model_validator(mode="after")
    def _resource_is_grantable(self) -> Self:
        if self.resource.kind not in {ResourceKind.PROJECT, ResourceKind.REPOSITORY}:
            raise ValueError("access grants target a project or a repository")
        return self


class BypassGrant(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.ACCESS
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["bypass_grant"] = "bypass_grant"
    principal: Principal
    resource: ResourceRef
    mode: Literal["always", "pull_request"]
    derived_from: DerivedFrom

    @model_validator(mode="after")
    def _resource_is_repository_or_branch(self) -> Self:
        if self.resource.kind not in {ResourceKind.REPOSITORY, ResourceKind.BRANCH}:
            raise ValueError("bypass grants target a repository or a branch")
        return self
