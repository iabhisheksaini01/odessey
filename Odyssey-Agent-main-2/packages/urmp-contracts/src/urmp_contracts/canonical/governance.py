from typing import Annotated, ClassVar, Literal, Self

from pydantic import AfterValidator, model_validator

from urmp_contracts.canonical.entity import CanonicalEntity, Domain, sorted_unique
from urmp_contracts.ids import NonEmpty

# Org-wide settings and installed add-ons (doc 10, 7.2; ADR-047). Each type keeps what decides
# the target's setup and nothing that holds a secret: an audit stream's consumer inputs carry
# the sink's credentials and are never read into a record.

Names = Annotated[tuple[NonEmpty, ...], AfterValidator(sorted_unique)]


class Extension(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.GOVERNANCE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["extension"] = "extension"
    publisher: NonEmpty
    name: NonEmpty
    display_name: NonEmpty
    version: NonEmpty
    # Installed by the platform in every organization, not by the organization.
    built_in: bool = False
    disabled: bool = False
    # OAuth scopes the organization granted the extension.
    scopes: Names = ()


class AdvancedSecurity(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.GOVERNANCE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["advanced_security"] = "advanced_security"
    level: Literal["organization", "project", "repository"]
    project: NonEmpty | None = None
    repository: NonEmpty | None = None
    enabled: bool
    # Organization and project level: new repositories get it when they are created.
    enable_on_create: bool | None = None
    features: Names = ()

    @model_validator(mode="after")
    def _scope_fits_level(self) -> Self:
        if (self.level == "organization") != (self.project is None):
            raise ValueError("only organization-level settings have no project")
        if (self.level == "repository") != (self.repository is not None):
            raise ValueError("only repository-level settings name a repository")
        return self


class AuditStream(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.GOVERNANCE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["audit_stream"] = "audit_stream"
    consumer_type: NonEmpty
    status: NonEmpty


class NotificationSettings(CanonicalEntity):
    domain: ClassVar[Domain] = Domain.GOVERNANCE
    schema_version: ClassVar[str] = "1.0.0"
    entity: Literal["notification_settings"] = "notification_settings"
    default_group_delivery: NonEmpty
